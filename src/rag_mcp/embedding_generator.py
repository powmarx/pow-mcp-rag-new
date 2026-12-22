"""
Embedding generation wrapper for SentenceTransformer models.

Provides a simple interface for loading a local embedding model and encoding
text into vector embeddings for both indexing and querying.

Note: sentence_transformers/torch are imported lazily (inside load()) to avoid
blocking the entire package if PyTorch DLLs are locked or unavailable.
"""

import sys
import time

from rag_mcp import observability
from rag_mcp.model_prompts import document_prompt, prompt_warning, resolve_query_instruction


class EmbeddingGenerator:
    """Generates embeddings using a local SentenceTransformer model."""

    def __init__(self, model_name: str, query_instruction: str | None = None):
        self.model_name = model_name
        # ``query_instruction`` is the configured value: None when
        # embedding.query_instruction is absent or null. The effective prefix,
        # prepended to queries only, comes from the prompt table in that case
        # (spec docker-deploy-hardening Requirement 13). The collection stamp
        # reads the effective value.
        self.configured_query_instruction = query_instruction
        self.query_instruction = resolve_query_instruction(model_name, query_instruction)
        self.document_prompt = document_prompt(model_name)
        self.model = None  # SentenceTransformer instance, loaded lazily
        self.load_time_ms: float = 0

    def load(self) -> None:
        """Load the model. Imports sentence_transformers here (lazy). Logs time to stderr."""
        from sentence_transformers import SentenceTransformer

        start = time.time()
        self.model = SentenceTransformer(self.model_name)
        self.load_time_ms = (time.time() - start) * 1000
        print(
            f"[startup] Embedding model loaded in {self.load_time_ms:.0f}ms: {self.model_name} "
            f"(query instruction {self.query_instruction!r}, document prompt {self.document_prompt!r})",
            file=sys.stderr,
        )
        warning = prompt_warning(self.model_name, self.configured_query_instruction)
        if warning:
            print(f"[warning] {warning}", file=sys.stderr)

    def embedding_dimension(self) -> int:
        """Number of values in one vector this model produces (spec
        docker-deploy-hardening R1.2). Uses ``get_embedding_dimension()``
        (sentence-transformers 5.x, honours ``truncate_dim``) and, when that
        returns None, the length of one encoded probe vector. The deprecated
        ``get_sentence_embedding_dimension()`` is not used. Raises
        ``RuntimeError`` when no model is loaded."""
        if self.model is None:
            raise RuntimeError("the embedding model must be loaded before its dimension is read")
        dim = None
        get_dim = getattr(self.model, "get_embedding_dimension", None)
        if callable(get_dim):
            try:
                dim = get_dim()
            except Exception:
                dim = None
        if not isinstance(dim, int) or isinstance(dim, bool):
            dim = len(self.encode(["probe"])[0])
        return int(dim)

    def encode(self, texts: list[str], batch_size: int = 256) -> list[list[float]]:
        """Encode a batch of texts into embeddings.

        Args:
            texts: List of text strings to encode.
            batch_size: Number of texts to process per internal batch.
                Larger values use more memory but are significantly faster.
                Default 256 balances speed and memory for typical workloads.
        """
        if self.document_prompt:
            texts = [f"{self.document_prompt}{text}" for text in texts]
        return self._encode(texts, batch_size=batch_size, kind="documents")

    def encode_query(self, query: str) -> list[float]:
        """Encode a single query string. Applies the query instruction prefix
        (if configured) — this must NOT be applied to indexed documents."""
        text = f"{self.query_instruction}{query}" if self.query_instruction else query
        return self._encode([text], batch_size=256, kind="query")[0]

    def _encode(self, texts: list[str], batch_size: int, kind: str) -> list[list[float]]:
        """Single choke point for all embedding work (indexing, log indexing,
        query encoding). Any failure is recorded as a structured
        ``embed_failure`` event and then re-raised unchanged, so callers'
        existing error handling is unaffected."""
        try:
            if not self.model:
                raise RuntimeError("Model not loaded. Call load() first.")
            # prompt="" applies no model-declared prompt (sentence-transformers
            # 5.6.1 uses default_prompt_name only when prompt is None). The
            # query instruction and the document prompt are already in the text.
            return self.model.encode(
                texts,
                batch_size=batch_size,
                show_progress_bar=False,
                normalize_embeddings=True,
                prompt="",
            ).tolist()
        except Exception as e:
            observability.log_embed_failure_event(
                error=e, kind=kind, batch_size=len(texts), model=self.model_name
            )
            raise
