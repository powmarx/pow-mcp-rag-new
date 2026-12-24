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

    The dimension comes from ``EmbeddingGenerator.embedding_dimension()``,
    which raises ``RuntimeError`` when the model is not loaded.
    """
    return CollectionStamp(
        embedding_model=embedding_gen.model_name,
        embedding_dim=embedding_gen.embedding_dimension(),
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


# ---------------------------------------------------------------------------
# Messages (task 3.1). One formatter per message family, so the values a
# criterion requires a message to name cannot drift between callers.
# ---------------------------------------------------------------------------

NOTHING_WRITTEN = "Nothing was written to it."
LEFT_OUT = "It was left out of this search."


def _describe_failure(exc: BaseException) -> str:
    return f"{type(exc).__name__}: {str(exc).strip().rstrip('.')}"


def format_reset_command(project_name: str) -> str:
    """The reset reindex command for one project (R2.1, R2.2, R4.4, R8.8), in
    the form of this installation (rag_mcp.commands)."""
    from rag_mcp.commands import index_command

    return index_command("--reset", "--project", project_name)


def format_rebuild_hint(project_name: str) -> str:
    return f"To rebuild it with the configured model, run: {format_reset_command(project_name)}"


def describe_mismatch(
    collection: str,
    configured: CollectionStamp,
    *,
    stamped_model: str | None = None,
    stamped_dim: int | None = None,
    stored_dim: int | None = None,
    full: bool = False,
) -> str:
    """One sentence naming the collection and the differing values.

    ``stored_dim`` set: an unstamped collection whose stored vectors differ
    (row W4). Otherwise the stamped values of rows W5-W7 / R2-R4. ``full``
    names both model ids and both dimensions whatever differs, as the search
    mismatch report requires (R3.1). Callers add what happened (nothing
    written, left out of a search) and the reset command.
    """
    cfg = f"the configured model {configured.embedding_model!r} produces dimension {configured.embedding_dim}"
    if stored_dim is not None:
        return (
            f"Collection '{collection}' has no embedding stamp and its stored vectors "
            f"have dimension {stored_dim}, but {cfg}."
        )
    model_differs = stamped_model is not None and stamped_model != configured.embedding_model
    dim_differs = stamped_dim is not None and stamped_dim != configured.embedding_dim
    if (model_differs and dim_differs) or full:
        return (
            f"Collection '{collection}' was indexed with embedding model {stamped_model!r} "
            f"(dimension {stamped_dim}), but the configured model is "
            f"{configured.embedding_model!r} (dimension {configured.embedding_dim})."
        )
    if model_differs:
        return (
            f"Collection '{collection}' was indexed with embedding model {stamped_model!r}, "
            f"but the configured model is {configured.embedding_model!r}."
        )
    return (
        f"Collection '{collection}' was indexed with embedding dimension {stamped_dim}, "
        f"but {cfg}."
    )


def describe_dimension_rejection(
    collection: str, stored_dim: int, configured: CollectionStamp, operation: str = "write"
) -> str:
    """ChromaDB refused a vector of the wrong length (R2.14, R4.9). N, the
    stored dimension, comes from the error message."""
    return (
        f"ChromaDB rejected a {operation} to collection '{collection}': its stored vectors "
        f"have dimension {stored_dim}, but the configured model "
        f"{configured.embedding_model!r} produces dimension {configured.embedding_dim}."
    )


def describe_unreadable_dim(collection: str, stored_dim: int) -> str:
    """Rows W2a and R1a (R4.10). Names the collection and the out-of-range
    value and deliberately no reset command: a reset does not repair an
    unreadable store."""
    return (
        f"Collection '{collection}' has no embedding stamp and its stored vectors have "
        f"dimension {stored_dim}, outside the valid range {MIN_DIM} to {MAX_DIM}, so they "
        f"cannot be compared with the configured model."
    )


def format_query_instruction_warning(collection: str, stamped: str, configured: str) -> str:
    """Rows W8 and R5 with a differing instruction (R2.5, R3.9). No reset
    command: the instruction is applied to queries only."""
    return (
        f"Collection '{collection}' was indexed with query instruction {stamped!r}, but the "
        f"configured query instruction is {configured!r}. Searches use the configured one. "
        f"No reindex is needed."
    )


def format_unstamped_warning(collection: str, project_name: str, writing: bool) -> str:
    """The one warning per unstamped collection per process (R4.2)."""
    from rag_mcp.commands import index_command

    head = (
        f"Collection '{collection}' has no embedding stamp, so the model that produced its "
        f"vectors is not recorded."
    )
    if writing:
        return f"{head} This index run records it now."
    return (
        f"{head} An index run of project '{project_name}' records it: "
        f"{index_command('--project', project_name)}"
    )


# ---------------------------------------------------------------------------
# Exceptions (task 3.1)
# ---------------------------------------------------------------------------


class StampGuardError(Exception):
    """Base of every stamp guard failure. Per-file handlers of a
    Collection_Writer re-raise it instead of skipping the file (R2.11)."""

    def __init__(self, collection: str, message: str) -> None:
        super().__init__(message)
        self.collection = collection
        self.message = message


class StampMismatchError(StampGuardError):
    """A write rejected because the collection's vectors do not come from the
    configured model (rows W4-W7, R2.1, R2.2, R4.4), or ChromaDB rejected a
    vector of the wrong length (R2.14)."""

    def __init__(
        self,
        collection: str,
        project_name: str,
        configured: CollectionStamp,
        reasons: frozenset[Reason],
        *,
        stamped_model: str | None = None,
        stamped_dim: int | None = None,
        stored_dim: int | None = None,
        chroma_rejection: bool = False,
        on_read: bool = False,
    ) -> None:
        self.project_name = project_name
        self.configured = configured
        self.reasons = reasons
        self.stamped_model = stamped_model
        self.stamped_dim = stamped_dim
        self.stored_dim = stored_dim
        self.reset_command = format_reset_command(project_name)
        if chroma_rejection:
            first = describe_dimension_rejection(collection, stored_dim, configured)
            message = f"{first} {format_rebuild_hint(project_name)}"
        else:
            first = describe_mismatch(
                collection,
                configured,
                stamped_model=stamped_model,
                stamped_dim=stamped_dim,
                stored_dim=stored_dim,
                full=on_read,
            )
            consequence = LEFT_OUT if on_read else NOTHING_WRITTEN
            message = f"{first} {consequence} {format_rebuild_hint(project_name)}"
        super().__init__(collection, message)

    @classmethod
    def from_dimension_rejection(
        cls, collection: str, project_name: str, configured: CollectionStamp, stored_dim: int
    ) -> "StampMismatchError":
        return cls(
            collection,
            project_name,
            configured,
            frozenset({Reason.DIMENSION_MISMATCH}),
            stored_dim=stored_dim,
            chroma_rejection=True,
        )


class StoredDimUnreadableError(StampGuardError):
    """Rows W2a and R1a (R4.10). Carries no reset command."""

    def __init__(self, collection: str, stored_dim: int, on_read: bool = False) -> None:
        self.stored_dim = stored_dim
        consequence = LEFT_OUT if on_read else NOTHING_WRITTEN
        super().__init__(collection, f"{describe_unreadable_dim(collection, stored_dim)} {consequence}")


class StampWriteError(StampGuardError):
    """The stamp could not be written or did not read back (R1.6, R4.6).
    Treated as a rejection: nothing is deleted or written."""

    def __init__(
        self,
        collection: str,
        key: str | None = None,
        *,
        failure: BaseException | None = None,
        restore_failure: BaseException | None = None,
        space_before: str | None = None,
        space_after: str | None = None,
    ) -> None:
        self.key = key
        self.failure = failure
        head = f"Could not write the embedding stamp of collection '{collection}': "
        if failure is not None:
            detail = f"{_describe_failure(failure)}."
        elif key == "hnsw:space":
            detail = (
                f"the distance function (hnsw:space) changed from {space_before!r} to "
                f"{space_after!r} after the write."
            )
        else:
            detail = f"the metadata key {key!r} did not read back as written."
            if restore_failure is None:
                detail += " The previous metadata entries were restored."
            else:
                detail += (
                    " The previous metadata entries could not be restored: "
                    f"{_describe_failure(restore_failure)}."
                )
        super().__init__(collection, f"{head}{detail} {NOTHING_WRITTEN}")


class CollectionDeleteError(StampGuardError):
    """The reset deletion failed or the collection was still there after it
    (R2.3, R2.8). No chunk is written for that project."""

    def __init__(self, collection: str, failure: BaseException | None = None) -> None:
        self.failure = failure
        if failure is not None:
            detail = f"{_describe_failure(failure)}."
        else:
            detail = "it still exists after the delete."
        super().__init__(
            collection,
            f"Could not reset collection '{collection}': {detail} No chunk was written to it.",
        )
