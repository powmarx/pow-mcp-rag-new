"""Shared harness for the search error tests (spec docker-deploy-hardening,
task 6): a real ChromaDB store in a temporary folder, the search tool modules
wired to it, and an embedder double with a fixed dimension, so no model is
loaded or downloaded."""

import json
import sys
from pathlib import Path

import chromadb
import numpy as np
import pytest

_SRC_DIR = Path(__file__).parent.parent.parent / "src"
sys.path.insert(0, str(_SRC_DIR))

from rag_mcp import observability
from rag_mcp.chroma_store import ChromaStore
from rag_mcp.collection_stamp import CollectionStamp, identity_of, stamp_metadata
from rag_mcp.config_loader import ConfigLoader
from rag_mcp.embedding_generator import EmbeddingGenerator
from rag_mcp.tools import ToolContext, documents, logs, management, search

DIM = 4
MODEL = "fake-model"
CONFIGURED = CollectionStamp(MODEL, DIM, "")
OTHER_MODEL = CollectionStamp("BAAI/bge-small-en-v1.5", DIM, "")


class FakeModel:
    def __init__(self, dim: int = DIM):
        self.dim = dim

    def get_embedding_dimension(self):
        return self.dim

    def encode(self, texts, **kwargs):
        return np.full((len(texts), self.dim), 0.1)


class SearchEnv:
    def __init__(self, tmp_path: Path, monkeypatch):
        self.tmp_path = tmp_path
        self.data = tmp_path / "data"
        self.events = tmp_path / "events.jsonl"
        config_path = tmp_path / "config.yaml"
        config_path.write_text(
            "\n".join([
                "embedding:",
                f'  model: "{MODEL}"',
                '  query_instruction: ""',
                "reranker:",
                "  enabled: false",
                "storage:",
                f'  path: "{self.data.as_posix()}"',
                '  collection_prefix: "rag"',
                "projects: []",
            ]) + "\n",
            encoding="utf-8",
        )
        self.loader = ConfigLoader(config_path)
        self.config = self.loader.load()
        monkeypatch.setattr(EmbeddingGenerator, "load", lambda gen: setattr(gen, "model", FakeModel()))
        self.embedder = EmbeddingGenerator(MODEL)
        self.embedder.load()
        self.reset_store()
        self.monkeypatch = monkeypatch

    def reset_store(self):
        """A new store, as a new Server process would build it."""
        embedder = self.embedder
        self.store = ChromaStore(self.config.storage, identity_provider=lambda: identity_of(embedder))
        self.store.connect()
        self.ctx = ToolContext(
            config=self.config,
            loader=self.loader,
            store=self.store,
            embedding_gen=self.embedder,
            ensure_model_loaded=lambda: None,
            reindex_in_progress=lambda: False,
            indexing_cancelled=lambda: False,
            set_indexing_cancelled=lambda v: None,
            reranker=None,
            ensure_reranker_loaded=lambda: None,
        )
        for module in (search, documents, logs, management):
            setattr(module, "_ctx", self.ctx)

    def client(self):
        return chromadb.PersistentClient(path=str(self.data))

    def add(
        self,
        project: str,
        stamp: CollectionStamp | None = CONFIGURED,
        dim: int = DIM,
        docs: list[tuple[str, str]] | None = None,
        file_type: str = "documentation",
    ):
        """A collection ``rag_<project>`` with one chunk per ``(file_path, text)``.
        ``stamp=None`` builds an unstamped (1.2.1) collection. The project is
        added to config.yaml, so the tools search it (config_loader.project_state)."""
        from rag_mcp.config_loader import ProjectConfig

        if all(p.name != project for p in self.config.projects):
            self.config.projects.append(
                ProjectConfig(name=project, description=project, base_path=str(self.tmp_path))
            )
            # The tools change config.yaml from the file (ConfigLoader.update).
            self.loader.save(self.config)
        metadata = {"description": project, "hnsw:space": "cosine"}
        if stamp is not None:
            metadata.update(stamp_metadata(stamp))
        col = self.client().get_or_create_collection(f"rag_{project}", metadata=metadata)
        docs = docs if docs is not None else [(f"{project}.md", f"text of {project}")]
        if docs:
            col.add(
                ids=[f"{fp}::chunk_0" for fp, _ in docs],
                embeddings=[[0.5] * dim for _ in docs],
                documents=[text for _, text in docs],
                metadatas=[
                    {"file_path": fp, "file_type": file_type, "project": project, "chunk_index": 0, "total_chunks": 1}
                    for fp, _ in docs
                ],
            )
        return col

    def event_list(self, event: str) -> list[dict]:
        if not self.events.exists():
            return []
        return [e for e in map(json.loads, self.events.read_text(encoding="utf-8").splitlines()) if e["event"] == event]


@pytest.fixture
def env(tmp_path, monkeypatch):
    for name in ("RAG_CONFIG_PATH", "HF_HUB_OFFLINE", observability.ENV_LOG_PATH):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv(observability.ENV_STDERR, "0")
    saved = {m: getattr(m, "_ctx", None) for m in (search, documents, logs, management)}
    environment = SearchEnv(tmp_path, monkeypatch)
    observability.configure(environment.events)
    observability.reset_counters()
    yield environment
    observability.configure(None)
    observability.reset_counters()
    for module, ctx in saved.items():
        setattr(module, "_ctx", ctx)


@pytest.fixture
def queried(monkeypatch):
    """The names of the collections that received a vector query."""
    from chromadb.api.models.Collection import Collection

    names: list[str] = []
    original = Collection.query

    def spy(self, *args, **kwargs):
        names.append(self.name)
        return original(self, *args, **kwargs)

    monkeypatch.setattr(Collection, "query", spy)
    return names
