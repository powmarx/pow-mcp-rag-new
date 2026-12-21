"""Collection stamp: which embedding model produced a collection's vectors.

Spec ``docker-deploy-hardening``, Requirements 1-4 (tasks 2.1 and 2.2). Pure
data and decision logic: no ChromaDB import, no I/O. ``ChromaStore`` (task 3)
reads and writes the stamp and acts on the decisions.

The stamp lives in the collection metadata under ``rag:`` keys. chromadb 1.5.9
``collection.modify(metadata=...)`` replaces the whole mapping and raises on
``hnsw:space``, so ``merge_stamp`` returns every existing key that does not
start with ``hnsw:`` plus the stamp keys (R1.3).
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import Enum
from typing import Any, Mapping

STAMP_MODEL_KEY = "rag:embedding_model"      # str, 1..256, verbatim
STAMP_DIM_KEY = "rag:embedding_dim"          # int, 1..8192
STAMP_QI_KEY = "rag:query_instruction"       # str, 0..512, verbatim
STAMP_VERSION_KEY = "rag:stamp_version"      # int, == 1
STAMP_VERSION = 1

MIN_DIM, MAX_DIM = 1, 8192

# chromadb 1.5.9: "Collection expecting embedding with dimension of N, got M"
_DIMENSION_RE = re.compile(r"expecting embedding with dimension of (\d+), got (\d+)")


@dataclass(frozen=True)
class CollectionStamp:
    embedding_model: str
    embedding_dim: int
    query_instruction: str


# ---------------------------------------------------------------------------
# Data layer (task 2.1)
# ---------------------------------------------------------------------------


def read_stamp(metadata: Mapping[str, Any] | None) -> CollectionStamp | None:
    """The stamp in ``metadata``, or None when the collection is unstamped.

    An absent ``rag:embedding_model`` is the definition of unstamped (no
    defaulting). Values are returned exactly as stored (R1.8). A stored
    dimension that is not an integer in 1..8192 is returned as 0, which never
    equals a configured dimension, so the collection is rejected rather than
    trusted. A missing query instruction reads as "".
    """
    if not metadata or STAMP_MODEL_KEY not in metadata:
        return None
    model = metadata[STAMP_MODEL_KEY]
    dim = metadata.get(STAMP_DIM_KEY)
    if isinstance(dim, bool) or not isinstance(dim, int) or not MIN_DIM <= dim <= MAX_DIM:
        dim = 0
    qi = metadata.get(STAMP_QI_KEY, "")
    return CollectionStamp(
        embedding_model=model if isinstance(model, str) else str(model),
        embedding_dim=dim,
        query_instruction=qi if isinstance(qi, str) else str(qi),
    )


def stamp_metadata(stamp: CollectionStamp) -> dict[str, Any]:
    """The stamp keys alone. Values are ``str`` / ``int`` only."""
    return {
        STAMP_MODEL_KEY: stamp.embedding_model,
        STAMP_DIM_KEY: int(stamp.embedding_dim),
        STAMP_QI_KEY: stamp.query_instruction,
        STAMP_VERSION_KEY: STAMP_VERSION,
    }


def merge_stamp(metadata: Mapping[str, Any] | None, stamp: CollectionStamp) -> dict[str, Any]:
    """Every key of ``metadata`` not starting with ``hnsw:``, plus the stamp
    keys (R1.3). This is the complete mapping to pass to ``modify()``."""
    kept = {k: v for k, v in (metadata or {}).items() if not str(k).startswith("hnsw:")}
    kept.update(stamp_metadata(stamp))
    return kept


def identity_of(embedding_gen: Any) -> CollectionStamp:
    """The configured identity of a loaded ``EmbeddingGenerator`` (R1.9):
    model id, dimension of one produced vector, effective query instruction.

    The dimension comes from ``get_embedding_dimension()`` of the loaded model
    (sentence-transformers 5.x), and from one probe encoding when that returns
    None. Raises ``RuntimeError`` when the model is not loaded.
    """
    model = getattr(embedding_gen, "model", None)
    if model is None:
        raise RuntimeError("the embedding model must be loaded before its identity is read")
    dim = None
    get_dim = getattr(model, "get_embedding_dimension", None)
    if callable(get_dim):
        try:
            dim = get_dim()
        except Exception:
            dim = None
    if not isinstance(dim, int) or isinstance(dim, bool):
        dim = len(embedding_gen.encode(["probe"])[0])
    return CollectionStamp(
        embedding_model=embedding_gen.model_name,
        embedding_dim=dim,
        query_instruction=embedding_gen.query_instruction or "",
    )


def dimension_rejection(exc: BaseException) -> int | None:
    """N, the stored dimension, when ``exc`` is chromadb's dimension
    rejection ``Collection expecting embedding with dimension of N, got M``
    (R2.14, R4.9, R4.11). None for any other exception. Matches the message,
    not the type: a bad ``where`` clause raises the same type."""
    try:
        match = _DIMENSION_RE.search(str(exc))
    except Exception:
        return None
    return int(match.group(1)) if match else None


def dimension_readable(dim: int | None) -> bool:
    return isinstance(dim, int) and not isinstance(dim, bool) and MIN_DIM <= dim <= MAX_DIM


# ---------------------------------------------------------------------------
# Decision tables (task 2.2)
# ---------------------------------------------------------------------------


class Verdict(Enum):
    ACCEPT = "accept"
    ACCEPT_WITH_WARNING = "accept_with_warning"
    STAMP_THEN_ACCEPT = "stamp_then_accept"
    REJECT = "reject"


class Reason(Enum):
    MATCH = "match"
    RESET_RUN = "reset_run"
    UNSTAMPED_EMPTY = "unstamped_empty"
    UNSTAMPED_DIM_MATCH = "unstamped_dim_match"
    UNSTAMPED_DIM_MISMATCH = "unstamped_dim_mismatch"
    STORED_DIM_UNREADABLE = "stored_dim_unreadable"
    MODEL_ID_MISMATCH = "model_id_mismatch"
    DIMENSION_MISMATCH = "dimension_mismatch"
    QUERY_INSTRUCTION_MISMATCH = "query_instruction_mismatch"


@dataclass(frozen=True)
class Decision:
    verdict: Verdict
    reasons: frozenset[Reason]
    row: str  # the table row that matched, e.g. "W4" (diagnostics and tests)


def _decision(row: str, verdict: Verdict, *reasons: Reason) -> Decision:
    return Decision(verdict=verdict, reasons=frozenset(reasons), row=row)


def _stamped_rows(stamp: CollectionStamp, configured: CollectionStamp, prefix: str) -> Decision:
    """Rows W5-W9 / R2-R5: a stamped collection. Only the query instruction
    may differ without a rejection, and it never rejects."""
    id_differs = stamp.embedding_model != configured.embedding_model
    dim_differs = stamp.embedding_dim != configured.embedding_dim
    if prefix == "W":
        if id_differs and dim_differs:
            return _decision("W7", Verdict.REJECT, Reason.MODEL_ID_MISMATCH, Reason.DIMENSION_MISMATCH)
        if id_differs:
            return _decision("W5", Verdict.REJECT, Reason.MODEL_ID_MISMATCH)
        if dim_differs:
            return _decision("W6", Verdict.REJECT, Reason.DIMENSION_MISMATCH)
        if stamp.query_instruction != configured.query_instruction:
            return _decision("W8", Verdict.ACCEPT_WITH_WARNING, Reason.QUERY_INSTRUCTION_MISMATCH)
        return _decision("W9", Verdict.ACCEPT, Reason.MATCH)
    if id_differs and dim_differs:
        return _decision("R4", Verdict.REJECT, Reason.MODEL_ID_MISMATCH, Reason.DIMENSION_MISMATCH)
    if id_differs:
        return _decision("R2", Verdict.REJECT, Reason.MODEL_ID_MISMATCH)
    if dim_differs:
        return _decision("R3", Verdict.REJECT, Reason.DIMENSION_MISMATCH)
    if stamp.query_instruction != configured.query_instruction:
        return _decision("R5", Verdict.ACCEPT, Reason.QUERY_INSTRUCTION_MISMATCH)
    return _decision("R5", Verdict.ACCEPT, Reason.MATCH)


def decide_write(
    stamp: CollectionStamp | None,
    stored_dim: int | None,
    configured: CollectionStamp,
    is_reset_run: bool,
) -> Decision:
    """Write-path table, rows W1, W2, W2a, W3-W9, first match wins.

    ``stored_dim`` is the length of one stored vector (None when the
    collection holds no record). It is consulted only for unstamped
    collections.
    """
    if is_reset_run:
        return _decision("W1", Verdict.ACCEPT, Reason.RESET_RUN)
    if stamp is None:
        if stored_dim is None:
            return _decision("W2", Verdict.STAMP_THEN_ACCEPT, Reason.UNSTAMPED_EMPTY)
        if not dimension_readable(stored_dim):
            return _decision("W2a", Verdict.REJECT, Reason.STORED_DIM_UNREADABLE)
        if stored_dim == configured.embedding_dim:
            return _decision("W3", Verdict.STAMP_THEN_ACCEPT, Reason.UNSTAMPED_DIM_MATCH)
        return _decision("W4", Verdict.REJECT, Reason.UNSTAMPED_DIM_MISMATCH)
    return _stamped_rows(stamp, configured, "W")


def decide_read(
    stamp: CollectionStamp | None,
    configured: CollectionStamp,
    stored_dim: int | None = None,
) -> Decision:
    """Read-path table, rows R1a, R1-R5, first match wins.

    ``stored_dim`` is non-None only where the search path already determined
    it (the N of a dimension rejection, R4.11). Unstamped collections are
    otherwise treated as matching (R3.6): a real dimension mismatch surfaces
    as a query error. A query instruction difference never rejects (R3.9).
    """
    if stamp is None:
        if stored_dim is not None and not dimension_readable(stored_dim):
            return _decision("R1a", Verdict.REJECT, Reason.STORED_DIM_UNREADABLE)
        return _decision("R1", Verdict.ACCEPT, Reason.MATCH)
    return _stamped_rows(stamp, configured, "R")
