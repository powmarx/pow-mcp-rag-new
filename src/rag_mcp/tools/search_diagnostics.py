"""Failures that a search tool swallows, recorded instead of lost (plan item P0-3(a)).

A search over several collections keeps going when one collection fails: the
tool skips it and answers with the others. Before, those failures left no
trace, so a broken collection looked like "no results". ``SearchDiagnostics``
is the one collector of a tool invocation:

* the outermost tool body creates it and passes it to every nested
  ``_search_docs_sync`` call, so nested calls share it
* ``record(stage, collection, exc)`` emits one ``search_degraded`` event per
  ``(stage, collection)`` and marks the running ``ToolCall`` (and the calls
  around it) as degraded, so its ``tool_call`` event carries ``degraded: true``
* ``succeeded(collection)`` notes a collection that answered, for the
  all-failed decision of P0-3(b)

Nothing here changes the text a tool returns.
"""

from __future__ import annotations

import re
from typing import Any

from chromadb.errors import InvalidArgumentError, NotFoundError

from rag_mcp import observability
from rag_mcp.collection_stamp import (
    Reason,
    StampMismatchError,
    StoredDimUnreadableError,
    Verdict,
    dimension_readable,
    dimension_rejection,
    format_reset_command,
)
from rag_mcp.tools import helpers

# Where a search failed. "stamp": the collection stamp names another model, so
# the collection was not queried (spec docker-deploy-hardening R3.5, R4.10).
STAGES = ("get_collection", "collection_query", "get", "rerank", "stamp")

# chromadb 1.5.9 raises InvalidArgumentError with this message when the query
# vector length differs from the stored one. A bad ``where`` clause raises the
# same type, so the message decides, not the type.
_DIMENSION_RE = re.compile(r"expecting embedding with dimension of (\d+), got (\d+)")

# First line of the block appended to a successful answer that skipped some
# collections (plan item P0-3(b)4).
PARTIAL_HEADER = "Collections skipped because the search failed:"


def classify(exc: BaseException, project: str | None = None) -> tuple[str, str]:
    """``(reason, wording)`` for a swallowed exception. Wording only: every
    failure is recorded whatever its reason."""
    message = observability._safe_str(exc)
    if isinstance(exc, StoredDimUnreadableError):
        return "stored_dim_unreadable", exc.message
    if isinstance(exc, StampMismatchError):
        reason = "model_id_mismatch" if Reason.MODEL_ID_MISMATCH in exc.reasons else "dimension_mismatch"
        return reason, exc.message
    if isinstance(exc, InvalidArgumentError):
        match = _DIMENSION_RE.search(message)
        if match:
            stored, configured = match.groups()
            target = project or "<project>"
            return (
                "dimension_mismatch",
                f"the collection stores {stored}-dimension vectors but the configured embedding "
                f"model produces {configured}-dimension vectors. Re-index it with "
                f"`{format_reset_command(target)}`",
            )
    if isinstance(exc, NotFoundError):
        return "collection_removed", "collection removed during the query"
    return "other", f"{type(exc).__name__}: {message}"


def _mark_degraded() -> None:
    """Mark the running ToolCall and every call around it as degraded: the
    answer of each enclosing implementation includes the degraded part."""
    call = helpers._current_call.get()
    while call is not None:
        call.degraded = True
        call = call.parent


class SearchDiagnostics:
    """One collector per tool invocation. Not thread-safe: a tool body and its
    nested calls run in one thread."""

    def __init__(self) -> None:
        self._records: dict[tuple[str, str], dict[str, Any]] = {}
        self._succeeded: set[str] = set()
        # The ToolCall of every _search_docs_sync run that used this collector,
        # in order: nested callers read their structured result (P0-3(b)3).
        self.calls: list[Any] = []

    def record(self, stage: str, collection: Any, exc: BaseException, project: str | None = None) -> None:
        """Record a swallowed failure. The first record of ``(stage, collection)``
        emits one ``search_degraded`` event, later ones only mark the call
        degraded. Never raises."""
        try:
            _mark_degraded()
            name = observability._safe_str(collection) if collection is not None else ""
            key = (stage, name)
            if key in self._records:
                return
            reason, wording = classify(exc, project)
            current = helpers._current_call.get()
            tool = current.tool if current is not None else "?"
            # The line a client sees (P0-3(b)): the classifier wording for a
            # dimension mismatch or a removed collection, else "<Type>: <message>".
            line_text = wording if reason != "other" else f"{type(exc).__name__}: {observability._safe_str(exc)}"
            self._records[key] = {
                "stage": stage, "collection": name, "reason": reason,
                "line": observability._truncate(line_text, observability.MAX_ERROR_CHARS),
            }
            observability.log_search_degraded_event(
                tool=tool,
                stage=stage,
                collection=name,
                error_type=type(exc).__name__,
                error=f"{type(exc).__name__}: {observability._safe_str(exc)}",
                reason=reason,
                wording=wording,
            )
        except Exception:
            # Diagnostics must never break the search they observe.
            pass

    def succeeded(self, collection: Any) -> None:
        self._succeeded.add(observability._safe_str(collection))

    @property
    def records(self) -> list[dict[str, Any]]:
        return list(self._records.values())

    # -- What the client sees (plan item P0-3(b)) ---------------------------

    def lines(self, collections: list[str] | None = None) -> list[str]:
        """One ``<collection>: <text>`` line per collection that has a record,
        from its first record, in record order. Rerank records have no
        collection and never produce a line. ``collections`` limits the lines
        to those names."""
        wanted = None if collections is None else set(collections)
        out: list[str] = []
        seen: set[str] = set()
        for rec in self._records.values():
            name = rec["collection"]
            if not name or name in seen or (wanted is not None and name not in wanted):
                continue
            seen.add(name)
            out.append(f"{name}: {rec['line']}")
        return out

    def has_failures(self) -> bool:
        return bool(self.lines())

    def all_failed_text(self, tool: str, collections: list[str] | None = None) -> str:
        """The error answer when every targeted collection failed."""
        return f"Error: {tool} failed for all collections.\n" + "\n".join(self.lines(collections))

    def partial_block(self, collections: list[str] | None = None) -> str:
        """Appended to a successful answer when some collections failed, else ""."""
        lines = self.lines(collections)
        if not lines:
            return ""
        return "\n\n" + PARTIAL_HEADER + "\n" + "\n".join(lines)

    @property
    def succeeded_collections(self) -> set[str]:
        return set(self._succeeded)


def collection_name(collection: Any) -> str:
    """The ChromaDB name of a collection handle, or "" when it has none."""
    name = getattr(collection, "name", "")
    return name if isinstance(name, str) else observability._safe_str(name)


# ---------------------------------------------------------------------------
# Read-path collection stamp (spec docker-deploy-hardening Requirements 3, 4)
# ---------------------------------------------------------------------------


def stamp_rejected(diag: SearchDiagnostics, store: Any, collection: Any, project: str) -> bool:
    """True when the collection stamp names another embedding model or
    dimension (rows R2-R4): the caller sends no query embedding to it (R3.5).
    The rejection is recorded with stage ``stamp`` and the mismatch report of
    R3.1 as its line. Unstamped collections are queried (R3.6). Call it only
    before an embedding query, never before a text match (R3.8)."""
    name = collection_name(collection)
    try:
        decision = store.stamp_verdict(collection)
        if decision.verdict is not Verdict.REJECT:
            return False
        stamp = store.read_stamp_of(collection)
        exc = StampMismatchError(
            name,
            project,
            store.embedding_identity(),
            decision.reasons,
            stamped_model=stamp.embedding_model if stamp else None,
            stamped_dim=stamp.embedding_dim if stamp else None,
            on_read=True,
        )
    except Exception as e:
        # The verdict could not be determined: do not query it either.
        diag.record("stamp", name, e, project=project)
        return True
    diag.record("stamp", name, exc, project=project)
    return True


def record_query_failure(
    diag: SearchDiagnostics, store: Any, stage: str, collection: Any, exc: BaseException, project: str
) -> None:
    """Record a failed embedding query. A dimension rejection on an unstamped
    collection whose stored dimension N is outside 1 to 8192 is row R1a: its
    line is the unreadable-dimension diagnostic, with no reset command
    (R4.10). Every other failure is recorded as it is."""
    name = collection_name(collection)
    stored = dimension_rejection(exc)
    if stored is not None and not dimension_readable(stored):
        try:
            if store.read_stamp_of(collection) is None:
                decision = store.stamp_verdict(collection, stored_dim=stored)
                if decision.verdict is Verdict.REJECT:
                    diag.record("stamp", name, StoredDimUnreadableError(name, stored, on_read=True), project=project)
                    return
        except Exception:
            pass
    diag.record(stage, name, exc, project=project)

