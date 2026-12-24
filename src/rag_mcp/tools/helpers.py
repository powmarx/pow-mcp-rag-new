"""Shared helper functions used across tool modules."""

import contextvars
import functools
import sys
import time
from typing import Any, Callable

from rag_mcp import observability

# The ToolCall of the tool body that is running in this context (plan item
# P0-2). ``ToolCall.__init__`` sets it, ``ok()`` / ``error()`` / ``unhandled()``
# restore the previous value, and ``guard_tool`` uses it to report an exception
# that escapes the body. Tool bodies run synchronously (directly or in an anyio
# worker thread), so a body and its nested calls share one context.
_current_call: contextvars.ContextVar["ToolCall | None"] = contextvars.ContextVar(
    "rag_mcp_current_tool_call", default=None
)


def log_tool_call(
    tool_name: str,
    params: dict,
    start_time: float,
    result_count: int,
    outcome: str = "ok",
    error: str | None = None,
    *,
    duration_ms: float | None = None,
    error_type: str | None = None,
    degraded: bool = False,
):
    """Log a tool invocation as one structured ``tool_call`` JSON line.

    Written to stderr and appended to the JSONL events file (see
    ``rag_mcp.observability``). ``outcome`` is ``"ok"`` (default) or
    ``"error"``; on error pass the text returned to the client as ``error``.
    ``duration_ms`` (monotonic, see ``ToolCall``) wins over ``start_time``
    (legacy ``time.time()`` value). Positional signature unchanged so
    existing call sites are untouched.
    """
    observability.log_tool_call_event(
        tool_name, params, start_time, result_count, outcome, error,
        duration_ms=duration_ms, error_type=error_type, degraded=degraded,
    )


class ToolCall:
    """One tool invocation: captures name, params and start time at entry.

    Every return path of a tool body goes through exactly one of::

        return call.ok(result_count, text)   # emits outcome="ok"
        return call.error(text)              # emits outcome="error", result_count=0

    Both return ``text`` unchanged, so the client sees exactly the same
    string as before and each invocation emits exactly one ``tool_call``.

    The event's ``duration_ms`` is measured with ``time.perf_counter()``
    (monotonic), so a wall-clock step cannot make it negative.
    ``start_time`` stays a ``time.time()`` value for callers that read it
    (``index_log_file`` prints its own total time from it).
    """

    __slots__ = (
        "tool", "params", "start_time", "start_perf", "emitted", "degraded", "parent",
        "outcome", "result_count", "text", "all_failed", "failed_collections", "_token",
    )

    def __init__(self, tool: str, params: dict[str, Any]):
        self.tool = tool
        self.params = params
        self.start_time = time.time()
        self.start_perf = time.perf_counter()
        self.emitted = False
        # Set when the answer is incomplete: a swallowed failure was recorded
        # (SearchDiagnostics) or a nested call returned an error (plan P0-3(a)).
        self.degraded = False
        # The call this one runs inside (find_function -> search_docs), if any.
        self.parent: "ToolCall | None" = _current_call.get()
        # The structured result a nested caller reads instead of parsing the
        # text (plan item P0-3(b)3): set by ok() / error().
        self.outcome: str | None = None
        self.result_count = 0
        self.text = ""
        # Set by a search body when every collection it targeted failed, with
        # the ChromaDB names of the collections that failed.
        self.all_failed = False
        self.failed_collections: list[str] = []
        self._token: contextvars.Token | None = _current_call.set(self)

    def elapsed_ms(self) -> float:
        """Milliseconds since construction, monotonic clock."""
        return (time.perf_counter() - self.start_perf) * 1000

    def _finish(self) -> None:
        """Mark the call as reported and make the enclosing call current again."""
        self.emitted = True
        token, self._token = self._token, None
        if token is not None:
            try:
                _current_call.reset(token)
            except ValueError:
                # Created in another context (a test calling ok() from a
                # different thread): nothing to restore here.
                pass

    def ok(self, result_count: int, text: str) -> str:
        log_tool_call(
            self.tool, self.params, self.start_time, result_count,
            duration_ms=self.elapsed_ms(), degraded=self.degraded,
        )
        self.outcome, self.result_count, self.text = "ok", result_count, text
        self._finish()
        return text

    def error(self, text: str) -> str:
        log_tool_call(
            self.tool, self.params, self.start_time, 0,
            outcome="error", error=text, duration_ms=self.elapsed_ms(),
        )
        # A nested implementation that answers with an error leaves the
        # enclosing answers incomplete (find_function, compare_projects).
        outer = self.parent
        while outer is not None:
            outer.degraded = True
            outer = outer.parent
        self.outcome, self.result_count, self.text = "error", 0, text
        self._finish()
        return text

    def unhandled(self, exc: BaseException) -> None:
        """Report an exception that escaped the tool body: one ``tool_call``
        with ``outcome="error"``, ``error_type`` and level ``ERROR``, plus the
        traceback on stderr. The caller re-raises the exception unchanged."""
        error_type = type(exc).__name__
        log_tool_call(
            self.tool, self.params, self.start_time, 0,
            outcome="error", error=f"{error_type}: {observability._safe_str(exc)}",
            duration_ms=self.elapsed_ms(), error_type=error_type,
        )
        observability.write_traceback(self.tool, exc)
        self._finish()


# Runs before the outermost tool body: ToolContext.refresh_config of the
# context that register_all_tools registered, so each tool sees the project
# list of the current config.yaml. None in the indexer.
_before_tool: Callable[[], None] | None = None


# How many guard_tool wrappers are running in this context. The hook runs at
# depth 0 only. A counter of its own, because a ToolCall that never finished
# (one created outside guard_tool) leaves _current_call set.
_tool_depth: contextvars.ContextVar[int] = contextvars.ContextVar("rag_mcp_tool_depth", default=0)


def set_before_tool(hook: Callable[[], None] | None) -> None:
    global _before_tool
    _before_tool = hook


def _run_before_tool() -> None:
    hook = _before_tool
    if hook is None:
        return
    try:
        hook()
    except Exception as exc:
        print(f"[config] Could not check config.yaml for changes: {exc}", file=sys.stderr)


def guard_tool(fn):
    """Decorator for every function whose body creates a ``ToolCall``.

    When an exception escapes the body, the ``ToolCall`` the body created is
    reported with ``ToolCall.unhandled()`` (unless it already returned through
    ``ok()`` / ``error()``) and the exception is re-raised unchanged. A nested
    guarded call reports its own ``ToolCall`` first, so each implementation on
    the way out emits one event, as on the success path. Only ``Exception`` is
    reported: ``KeyboardInterrupt`` and ``SystemExit`` pass through, but the
    current call is still restored. ``functools.wraps`` keeps the name,
    docstring and signature, which FastMCP reads to build the tool schema.
    An outermost call first runs the hook of ``set_before_tool``.
    """

    @functools.wraps(fn)
    def wrapper(*args: Any, **kwargs: Any):
        before = _current_call.get()
        depth = _tool_depth.get()
        if depth == 0:
            _run_before_tool()
        depth_token = _tool_depth.set(depth + 1)
        try:
            return fn(*args, **kwargs)
        except Exception as exc:
            call = _current_call.get()
            if call is not None and call is not before and not call.emitted:
                call.unhandled(exc)
            raise
        finally:
            _current_call.set(before)
            _tool_depth.reset(depth_token)

    return wrapper


def validate_path(file_path: str) -> str | None:
    """Validate file_path is relative and has no traversal. Returns error message or None."""
    if not file_path:
        return "file_path is required"
    if ".." in file_path:
        return "file_path must not contain '..'"
    if file_path.startswith("/") or file_path.startswith("\\"):
        return "file_path must be relative (not absolute)"
    if len(file_path) >= 2 and file_path[1] == ":":
        return "file_path must be relative (not absolute)"
    return None


def extract_snippet(text: str, search_term: str, context_chars: int = 200) -> str:
    """Extract a snippet around the first occurrence of search_term in text."""
    lower_text = text.lower()
    lower_term = search_term.lower()
    pos = lower_text.find(lower_term)

    if pos == -1:
        pos = text.find(search_term)
        if pos == -1:
            return text[:400] if len(text) > 400 else text

    start = max(0, pos - context_chars)
    end = min(len(text), pos + len(search_term) + context_chars)

    snippet = text[start:end].strip()
    if start > 0:
        snippet = "..." + snippet
    if end < len(text):
        snippet = snippet + "..."

    return snippet


# Extension-to-type mapping (shared by add_file and add_folder)
FILE_TYPE_MAP = {
    ".h": "header", ".hpp": "header",
    ".c": "source", ".cpp": "source", ".cc": "source",
    ".py": "source", ".go": "source", ".cs": "source",
    ".ts": "source", ".js": "source",
    ".md": "documentation", ".txt": "documentation", ".pdf": "documentation",
    ".ini": "config", ".json": "config", ".yaml": "config", ".yml": "config",
}


# ---------------------------------------------------------------------------
# Collection stamp guard for the MCP indexing tools (spec
# docker-deploy-hardening R2.12): a rejection is the tool's error result and
# the Server keeps running.
# ---------------------------------------------------------------------------


def stamp_rejection(store, collection) -> str | None:
    """Run the write-path stamp comparison. Returns the error text when the
    collection is rejected, None when it may be written."""
    from rag_mcp.collection_stamp import StampGuardError

    try:
        store.ensure_writable(collection)
    except StampGuardError as e:
        return f"Error: {e}"
    return None


def write_rejection(store, collection, exc: BaseException) -> str | None:
    """The error text for chromadb's dimension rejection on a write (R2.14),
    or None when ``exc`` is something else."""
    from rag_mcp.collection_stamp import dimension_rejection

    if dimension_rejection(exc) is None:
        return None
    return f"Error: {store.as_stamp_error(collection, exc)}"


# ---------------------------------------------------------------------------
# Project access (config_loader.project_state)
# ---------------------------------------------------------------------------


def removed_project_text(name: str) -> str:
    return (
        f"Error: Project '{name}' is removed (removed: true in config.yaml) and is not searchable. "
        f"Re-activate it with add_project or by deleting the removed line."
    )


def not_configured_project_text(name: str) -> str:
    return (
        f"Error: Project '{name}' has an index but is not in config.yaml, so it is not searchable. "
        f"Add it with add_project, or delete its index with clear_project_index."
    )


def open_project_collection(ctx, project: str, not_found: str):
    """``(collection, None)`` for an active project, else ``(None, error text)``.

    A removed project is refused before the store is asked. Store errors
    propagate, so callers keep their own handling of a failing store.
    """
    from rag_mcp.config_loader import PROJECT_NOT_CONFIGURED, PROJECT_REMOVED, project_state

    state = project_state(ctx.config, project)
    if state == PROJECT_REMOVED:
        return None, removed_project_text(project)
    collection = ctx.store.get_collection(project)
    if collection is None:
        return None, not_found
    if state == PROJECT_NOT_CONFIGURED:
        return None, not_configured_project_text(project)
    return collection, None


def split_accessible(config, collections_meta):
    """``(accessible, hidden)``: the collections of active projects, and
    ``(project, state)`` for the others, in store order."""
    from rag_mcp.config_loader import PROJECT_ACTIVE, project_state

    prefix = f"{config.storage.collection_prefix}_"
    accessible, hidden = [], []
    for meta in collections_meta:
        project = meta.name[len(prefix):] if meta.name.startswith(prefix) else meta.name
        state = project_state(config, project)
        if state == PROJECT_ACTIVE:
            accessible.append(meta)
        else:
            hidden.append((project, state))
    return accessible, hidden


def accessible_collections(ctx):
    """The collection metadata of the active projects only."""
    return split_accessible(ctx.config, ctx.store.list_collections())[0]
