"""
Structured (JSON) event logging for the RAG MCP server.

Every event is one JSON object, emitted as a single line to two sinks:

  1. stderr  — on by default. MCP clients (Kiro, VS Code) capture the server's
     stderr, so this replaces the old free-text ``[tool] ...`` lines.
     ``RAG_OBSERVABILITY_STDERR=0`` (or ``false``, ``no``, ``off``) turns it
     off, together with the ``[observability] WARNING`` lines.
  2. A JSONL file — only when a path is known. Resolved, highest priority first:
       a. ``RAG_OBSERVABILITY_LOG_PATH`` env var (explicit override)
       b. the path passed to ``configure()`` by the server at startup
          (``<storage.path>/observability/events.jsonl``)
       c. nothing -> file sink disabled, stderr only (e.g. unit tests that
          never boot the server must not write into the developer's home).

Design constraints:
  * stdlib only (no Prometheus, no daemon, no extra dependencies).
  * Emitting an event must never break the caller. Each step of ``emit()``
    (counter update, serialisation, stderr write, file append) is guarded on
    its own, so one failing step neither raises nor stops the others. The
    first failure of each kind is reported once on stderr
    (``[observability] WARNING: ...``) and then ignored; ``configure()``
    re-arms the warnings. Only ``Exception`` is swallowed, so
    ``KeyboardInterrupt`` / ``SystemExit`` still propagate.
  * The file is opened in append mode per write (no long-lived handle), so a
    line is one ``write()`` call; a process-wide lock serialises writers
    inside this process.

Event envelope (common to all event types):

    ts        ISO 8601 UTC with millisecond precision, e.g. 2026-04-28T05:10:00.123Z
    level     INFO (tool_call, log_epoch_backfill) | WARNING (search_degraded)
              | ERROR (embed_failure, tool_call with error_type)
    event     event type discriminator, e.g. "tool_call"
    pid       OS process id (server and indexer are separate processes)
    message   human-readable one-line summary (kept so stderr stays greppable)

``tool_call`` adds:

    tool          tool name, e.g. "search_docs"
    params        the parameters the tool reported (query truncated to 100 chars)
    duration_ms   elapsed time, monotonic clock, one decimal, never negative
    result_count  number of results/chunks the tool reported (always 0 on error)
    outcome       "ok" | "error" — whether the tool returned a result or an error text
    error         only when outcome == "error": the text returned to the client,
                  truncated to 500 chars

``tool_call`` may also carry ``error_type`` (an exception escaped the tool
body, level ERROR, plan P0-2) or ``degraded: true`` (an ``ok`` answer that
skipped a failure, plan P0-3(a)).

``search_degraded`` (level WARNING) adds ``tool``, ``stage``, ``collection``,
``error_type``, ``error`` and ``reason``: one failure a search tool skipped
(see ``rag_mcp.tools.search_diagnostics``).

``embed_failure`` (level ERROR) adds — deliberately no file/project context,
it is emitted from inside ``EmbeddingGenerator`` which knows nothing about
what is being indexed:

    kind          "documents" (indexing / log indexing) | "query" (search time)
    batch_size    number of texts in the failed batch
    model         embedding model name
    error_type    exception class name, e.g. "RuntimeError"
    error         exception message, truncated to 500 chars

``log_epoch_backfill`` adds (emitted by ``ChromaStore.backfill_log_epochs``
only when at least one record was updated; a no-op check emits nothing):

    collection       ChromaDB collection name, e.g. "rag_logs"
    records_checked  log chunks in the collection
    records_missing  chunks that had no numeric epoch fields
    records_updated  chunks that received them (missing minus unparseable)
    duration_ms      elapsed time of the whole backfill, monotonic clock,
                     one decimal, never negative

Counters
--------
Per tool: ``count`` and duration stats cover every call; ``error_calls``
(``outcome == "error"``) and ``zero_result_calls`` (``outcome == "ok"`` and
``result_count == 0``) are disjoint subsets of ``count``.

Every emitted event is also folded into in-process counters (``_Counters``),
exposed by ``get_metrics_snapshot()`` (live, this process only, reset on
restart — what the ``get_metrics`` MCP tool returns). The same counter class
replays the JSONL file via ``aggregate_events_from_log()`` (what the
``rag-mcp get_metrics`` CLI prints), so live and replayed snapshots have an
identical shape by construction; only ``source`` and the ``process`` /
``file`` blocks differ.
"""

from __future__ import annotations

import atexit
import functools
import json
import math
import os
import secrets
import queue
import sys
import threading
import time
import traceback
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ENV_LOG_PATH = "RAG_OBSERVABILITY_LOG_PATH"
DEFAULT_LOG_RELATIVE_PATH = Path("observability") / "events.jsonl"
# Turns the stderr sink off (events and ``[observability]`` warnings). A client
# that never reads the server's stderr fills the pipe, and a blocked write
# would stall every tool call (plan item P0-4).
ENV_STDERR = "RAG_OBSERVABILITY_STDERR"
_STDERR_OFF_VALUES = frozenset({"0", "false", "no", "off"})

# Queries are user-supplied free text; cap what we persist (same limit the old
# free-text line used).
MAX_QUERY_CHARS = 100
# Every other text parameter of a tool call (paths, patterns, names), plan
# item P1-3. A caller can paste anything into them.
MAX_PARAM_CHARS = 500
# Exception messages can embed whole inputs (e.g. tokenizer errors); cap them.
MAX_ERROR_CHARS = 500
# Traceback of an exception that escaped a tool body (``write_traceback``).
# The tail is kept: the innermost frames and the message are at the end.
MAX_TRACEBACK_CHARS = 4000

_configured_path: Path | None = None
# Which entry point configured this process: "server" or "indexer" (plan
# item P1-4). None until configure_from_config() runs.
_component: str | None = None
COMPONENTS = ("server", "indexer")
_file_lock = threading.Lock()
# Failure kinds already reported by ``_warn_once`` ("file", "stderr",
# "counters", "counters-rejected", "serialise", "traceback", "event:<helper>").
_warned: set[str] = set()
_warned_lock = threading.Lock()


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------


def configure(log_path: str | Path | None) -> None:
    """Set (or clear, with ``None``) the JSONL file sink for this process.

    Idempotent. ``RAG_OBSERVABILITY_LOG_PATH`` still wins if set.
    """
    global _configured_path
    _configured_path = Path(log_path) if log_path else None
    with _warned_lock:
        _warned.clear()


def configure_from_config(config: Any, component: str) -> Path | None:
    """Configure the file sink of an entry point from its loaded ``AppConfig``
    and return the effective path (plan item P3-4).

    The one call that ``_server.py`` and ``_indexer.py`` make (server.py and
    indexer.py of a checkout run them), so a setting added later is read in one place.
    ``config.storage.path`` must already be resolved by the caller.
    ``component`` (``server`` or ``indexer``) goes into every event (P1-4).
    """
    global _component
    if component not in COMPONENTS:
        raise ValueError(f"component must be one of {COMPONENTS}, got {component!r}")
    _component = component
    configure(default_log_path(config.storage.path))
    return resolve_log_path()


# One id per process run (plan item P1-4). In Docker every process is PID 1,
# and PIDs are reused over time, so the pid alone cannot tell two runs apart.
# Regenerated after a fork, where the child gets a new pid.
_run: tuple[int, str] | None = None


def run_id() -> str:
    """Random 8-hex id of this process run."""
    global _run
    pid = os.getpid()
    if _run is None or _run[0] != pid:
        _run = (pid, secrets.token_hex(4))
    return _run[1]


def _package_version() -> str | None:
    try:
        from importlib.metadata import version

        return version("pow-rag-mcp")
    except Exception:
        return None


_VERSION = _package_version()


def default_log_path(storage_path: str | Path) -> Path:
    """Conventional file location: next to the ChromaDB data."""
    return Path(storage_path) / DEFAULT_LOG_RELATIVE_PATH


def resolve_log_path() -> Path | None:
    """Effective JSONL path, or None when the file sink is disabled."""
    env = os.environ.get(ENV_LOG_PATH, "").strip()
    if env:
        return Path(env)
    return _configured_path


def stderr_enabled() -> bool:
    """False when ``RAG_OBSERVABILITY_STDERR`` is ``0``, ``false``, ``no`` or
    ``off`` (any case, surrounding spaces ignored). Unset or any other value
    keeps the stderr sink on. Read on every call, like the log path."""
    return os.environ.get(ENV_STDERR, "").strip().lower() not in _STDERR_OFF_VALUES


# ---------------------------------------------------------------------------
# Emission
# ---------------------------------------------------------------------------


def _safe_str(value: Any) -> str:
    """``str(value)`` that cannot raise (used as ``json.dumps`` default too)."""
    try:
        return str(value)
    except Exception:
        return f"<unprintable {type(value).__name__}>"


def _safe_repr(value: Any) -> str:
    try:
        return repr(value)
    except Exception:
        return f"<unprintable {type(value).__name__}>"


def _describe(exc: BaseException) -> str:
    return f"{type(exc).__name__}: {_safe_str(exc)}"


def _warn_once(kind: str, text: str) -> None:
    """Report the first failure of ``kind`` on stderr; later ones are silent.

    Best effort: if stderr itself is the broken sink, the warning is usually
    lost too. Never raises.
    """
    # The warnings use the same pipe as the events, so the switch covers them.
    # Checked before marking the kind, so a warning suppressed while stderr is
    # off is still reported once stderr is back on.
    if not stderr_enabled():
        return
    with _warned_lock:
        if kind in _warned:
            return
        _warned.add(kind)
    # Through the same writer as the events: a blocked pipe must not stall
    # the caller here either. A failure to write a warning is not reported.
    _send_to_stderr(f"[observability] WARNING: {text}\n", failure_kind=None)


def _never_raises(fn):
    """Last-resort guard for the public ``log_*_event`` helpers: a failure
    while *building* an event (bad arguments) is reported once and the helper
    returns ``{}`` instead of raising into the caller."""

    @functools.wraps(fn)
    def wrapper(*args: Any, **kwargs: Any) -> dict[str, Any]:
        try:
            return fn(*args, **kwargs)
        except Exception as e:
            _warn_once(
                f"event:{fn.__name__}",
                f"{fn.__name__} failed ({_describe(e)}); event dropped",
            )
            return {}

    return wrapper


def _utc_now_iso() -> str:
    now = datetime.now(timezone.utc)
    return now.strftime("%Y-%m-%dT%H:%M:%S.") + f"{now.microsecond // 1000:03d}Z"


def _dumps(value: Any) -> str:
    # default=_safe_str: never let an odd param type (Path, Enum, an object
    # whose __str__ raises, ...) break a tool call.
    return json.dumps(value, ensure_ascii=False, default=_safe_str, separators=(",", ":"))


# Nesting limit for the serialisation fallback (``_json_safe``, recursive in
# Python, so well below the default 1000-frame recursion limit). Tool params
# are flat in practice; json.dumps itself handles a few thousand levels, so
# only values nested deeper than this are cut in the fallback.
_MAX_JSON_DEPTH = 200
_JSON_SCALARS = (str, int, float, bool, type(None))


def _json_safe(value: Any, _depth: int = 0, _path: set[int] | None = None) -> Any:
    """Copy of ``value`` that ``json.dumps`` can always serialise, with the
    same structure: dicts stay objects, lists/tuples stay arrays, and only the
    parts the normal path cannot handle become text.

    * a key that is not a str/int/float/bool/None -> ``str(key)``
      (str/int/float/bool/None keys are left for ``json.dumps`` to convert,
      exactly as on the normal path)
    * a circular reference -> ``"<circular>"`` (a value shared by two
      branches is not circular and is kept)
    * nesting deeper than ``_MAX_JSON_DEPTH`` -> ``"<too deep>"``
    * any other object -> ``str(value)``, as ``default=_safe_str`` does

    Two keys that become the same text keep the last value.
    """
    if isinstance(value, _JSON_SCALARS):
        return value
    if not isinstance(value, (dict, list, tuple)):
        return _safe_str(value)
    if _path is None:
        _path = set()
    if id(value) in _path:
        return "<circular>"
    if _depth >= _MAX_JSON_DEPTH:
        return "<too deep>"
    _path.add(id(value))
    try:
        if isinstance(value, dict):
            out: dict[Any, Any] = {}
            for key, item in value.items():
                safe_key = key if isinstance(key, _JSON_SCALARS) else _safe_str(key)
                out[safe_key] = _json_safe(item, _depth + 1, _path)
            return out
        return [_json_safe(item, _depth + 1, _path) for item in value]
    finally:
        _path.discard(id(value))


def _serialize(record: dict[str, Any]) -> str | None:
    """One JSON line for ``record``; never raises.

    If the record cannot be serialised as is (circular reference, non-string
    dict key, nesting too deep, ...), it is serialised through ``_json_safe``:
    every field keeps its type (``params`` stays an object) and only the
    offending keys/values inside become text. Returns None only if even that
    fails.
    """
    try:
        return _dumps(record)
    except Exception as e:
        _warn_once(
            "serialise",
            f"cannot serialise an event ({_describe(e)}); "
            "the keys/values that cannot be serialised are written as text",
        )
    try:
        return _dumps(_json_safe(record))
    except Exception:
        return None


# ---------------------------------------------------------------------------
# stderr writer (plan item P0-4, part 2)
# ---------------------------------------------------------------------------
#
# A write to a pipe that nobody reads blocks once the pipe is full, and
# try/except cannot help because nothing is raised. So the events, the
# ``[observability] WARNING`` lines and the tracebacks are handed to one
# writer thread through a bounded queue. When the queue is full (the writer
# is stuck on a full pipe), the text is dropped for stderr only and counted
# in ``stderr_dropped_events``. The file sink and the counters are written
# synchronously by the caller and never drop.

STDERR_QUEUE_SIZE = 1000
# Seconds the interpreter waits at exit for queued stderr text.
STDERR_EXIT_FLUSH_SECONDS = 2.0

_stderr_queue: queue.Queue[tuple[str, str | None]] = queue.Queue(maxsize=STDERR_QUEUE_SIZE)
_stderr_thread: threading.Thread | None = None
_stderr_thread_lock = threading.Lock()
# False writes in the caller's thread (tests that read stderr right after an
# event use it, see ``_set_stderr_async``).
_stderr_async = True
_stderr_dropped = 0
_stderr_dropped_lock = threading.Lock()


def _stderr_fd(stream: Any) -> int | None:
    try:
        return stream.fileno()
    except Exception:
        # capsys, StringIO and other in-memory streams have no descriptor.
        return None


def _write_stderr_now(text: str, failure_kind: str | None, raw: bool = False) -> None:
    """Write ``text`` to stderr. ``raw`` (the writer thread) writes the bytes
    with ``os.write`` on the descriptor, so a write blocked on a full pipe
    holds no Python stream lock: the interpreter can still flush
    ``sys.stderr`` and exit. Streams without a descriptor use ``write``."""
    # ``print(file=None)`` would fall back to stdout, which is the MCP
    # JSON-RPC channel in stdio mode: write nothing when there is no stderr.
    stream = sys.stderr
    if stream is None:
        return
    try:
        fd = _stderr_fd(stream) if raw else None
        if fd is None:
            stream.write(text)
            stream.flush()
        else:
            encoding = getattr(stream, "encoding", None) or "utf-8"
            data = text.replace("\n", os.linesep).encode(encoding, errors="backslashreplace")
            while data:
                data = data[os.write(fd, data):]
    except Exception as e:
        if failure_kind:
            _warn_once(
                failure_kind,
                f"cannot write to stderr ({_describe(e)}); "
                "events still go to the counters and the file sink",
            )


def _stderr_writer() -> None:
    while True:
        text, failure_kind = _stderr_queue.get()
        try:
            _write_stderr_now(text, failure_kind, raw=True)
        except Exception:
            pass
        finally:
            _stderr_queue.task_done()


def _ensure_stderr_writer() -> None:
    global _stderr_thread
    if _stderr_thread is not None and _stderr_thread.is_alive():
        return
    with _stderr_thread_lock:
        if _stderr_thread is None or not _stderr_thread.is_alive():
            _stderr_thread = threading.Thread(
                target=_stderr_writer, name="rag-mcp-stderr-writer", daemon=True
            )
            _stderr_thread.start()


def _send_to_stderr(text: str, failure_kind: str | None) -> None:
    """Queue ``text`` for stderr; drop and count it when the queue is full.
    Never blocks and never raises."""
    if not stderr_enabled():
        return
    if not _stderr_async:
        _write_stderr_now(text, failure_kind)
        return
    global _stderr_dropped
    try:
        _ensure_stderr_writer()
        _stderr_queue.put_nowait((text, failure_kind))
    except queue.Full:
        with _stderr_dropped_lock:
            _stderr_dropped += 1
    except Exception:
        pass


def flush_stderr(timeout: float | None = None) -> bool:
    """Wait until the queued stderr text is written. Returns False when
    ``timeout`` (seconds) runs out first, for example on a blocked pipe."""
    deadline = None if timeout is None else time.monotonic() + timeout
    while _stderr_queue.unfinished_tasks:
        if deadline is not None and time.monotonic() >= deadline:
            return False
        time.sleep(0.005)
    return True


def stderr_dropped_events() -> int:
    """stderr texts dropped because the writer could not keep up (this process)."""
    with _stderr_dropped_lock:
        return _stderr_dropped


def _set_stderr_async(enabled: bool) -> None:
    """Tests: ``False`` writes stderr text in the caller's thread, so it can be
    read right after the event. Waits for queued text before switching."""
    global _stderr_async
    flush_stderr(timeout=STDERR_EXIT_FLUSH_SECONDS)
    _stderr_async = enabled


atexit.register(flush_stderr, STDERR_EXIT_FLUSH_SECONDS)


def _write_stderr_line(line: str) -> None:
    _send_to_stderr(line + "\n", failure_kind="stderr")


def write_traceback(tool: str, exc: BaseException) -> None:
    """Print the traceback of an exception that escaped ``tool`` to stderr.

    Nothing else logs it: the MCP SDK turns the exception into an error result
    for the client. Free text (several lines), stderr only, never the file
    sink. At most ``MAX_TRACEBACK_CHARS``, keeping the tail. Honours
    ``RAG_OBSERVABILITY_STDERR``. Never raises.
    """
    if not stderr_enabled():
        return
    try:
        text = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__)).rstrip("\n")
        if len(text) > MAX_TRACEBACK_CHARS:
            text = "...\n" + text[-MAX_TRACEBACK_CHARS:]
        _send_to_stderr(
            f"[observability] traceback of the unhandled exception in {_safe_str(tool)}:\n{text}\n",
            failure_kind="traceback",
        )
    except Exception as e:
        _warn_once("traceback", f"cannot write a traceback to stderr ({_describe(e)})")


def _write_file_line(line: str) -> None:
    path: Path | None = None
    try:
        path = resolve_log_path()
        if path is None:
            return
        with _file_lock:
            path.parent.mkdir(parents=True, exist_ok=True)
            # errors="backslashreplace", like Python's own stderr: a lone
            # surrogate (valid in a JSON string escape, e.g. from a client)
            # is written as "\udXXXX", which is again a valid JSON escape,
            # instead of failing the whole line.
            with open(path, "a", encoding="utf-8", errors="backslashreplace") as fh:
                fh.write(line + "\n")
    except Exception as e:
        _warn_once(
            "file",
            f"cannot append to {path} ({_safe_str(e)}); "
            "file sink disabled for this process, stderr only",
        )


def emit(event: str, message: str, level: str = "INFO", **fields: Any) -> dict[str, Any]:
    """Build the envelope, write one JSON line to stderr and (if enabled) to
    the JSONL file. Returns the record (handy for tests). Never raises
    ``Exception``: each step is guarded on its own (see module docstring)."""
    record: dict[str, Any] = {
        "ts": _utc_now_iso(),
        "level": level,
        "event": event,
        "pid": os.getpid(),
        "run_id": run_id(),
    }
    if _component is not None:
        record["component"] = _component
    if _VERSION is not None:
        record["version"] = _VERSION
    record["message"] = message
    record.update(fields)
    try:
        if not _counters.ingest(record) and event in _COUNTED_EVENTS:
            _warn_once(
                "counters-rejected",
                f"counters skipped a {event} event ({_invalid_reason(record)}); "
                "get_metrics may undercount, events are still written",
            )
    except Exception as e:
        _warn_once(
            "counters",
            f"cannot update the in-process counters ({_describe(e)}); "
            "get_metrics may undercount, events are still written",
        )
    line = _serialize(record)
    if line is not None:
        _write_stderr_line(line)
        _write_file_line(line)
    return record


# ---------------------------------------------------------------------------
# Event: tool_call
# ---------------------------------------------------------------------------


def _truncate(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:limit] + "..."


def _sanitize_params(params: dict[str, Any]) -> dict[str, Any]:
    """Cut text values: ``query`` to 100 characters, every other text value
    (``str`` or a path) to 500, with "..." appended (plan item P1-3). Other
    values are kept as received. ``message`` is built from the result."""
    out: dict[str, Any] = {}
    for key, value in params.items():
        if isinstance(value, os.PathLike):
            value = os.fspath(value)
        if isinstance(value, str):
            limit = MAX_QUERY_CHARS if key == "query" else MAX_PARAM_CHARS
            if len(value) > limit:
                value = value[:limit] + "..."
        out[key] = value
    return out


def _elapsed_ms(start_time: float | None, duration_ms: float | None) -> float:
    """Event duration in ms, one decimal, finite, never negative (and never
    -0.0).

    ``duration_ms`` is the preferred input: measured by the caller with
    ``time.perf_counter()`` (monotonic). ``start_time`` is the legacy
    ``time.time()`` start, kept for compatibility; a wall-clock step during
    the call could make it negative, hence the clamp. NaN and +/-infinity
    also become 0.0, so the line stays standard JSON and the counters accept
    it.
    """
    if duration_ms is None:
        if start_time is None:
            raise TypeError("either start_time or duration_ms is required")
        duration_ms = (time.time() - start_time) * 1000
    value = round(float(duration_ms), 1)
    if not math.isfinite(value):
        return 0.0
    # max(0.0, x) returns 0.0 for -0.0 (first argument wins ties).
    return max(0.0, value)


def _format_params(params: dict[str, Any]) -> str:
    """Same rendering as the old free-text line: query first, then the rest."""
    rest = ", ".join(f"{_safe_str(k)}={_safe_repr(v)}" for k, v in params.items() if k != "query")
    query = params.get("query")
    if query:
        return f"query={_safe_repr(query)}" + (f", {rest}" if rest else "")
    return rest


TOOL_CALL_OUTCOMES = ("ok", "error")


@_never_raises
def log_tool_call_event(
    tool: str,
    params: dict[str, Any],
    start_time: float,
    result_count: int,
    outcome: str = "ok",
    error: str | None = None,
    *,
    duration_ms: float | None = None,
    error_type: str | None = None,
    degraded: bool = False,
) -> dict[str, Any]:
    """Emit one ``tool_call`` event.

    ``degraded`` marks a successful answer that is incomplete: a search
    swallowed a failure (``search_degraded`` event) or a nested call returned
    an error (plan item P0-3(a)). It adds ``degraded: true`` to an ``ok``
    record and is ignored on an ``error`` record.

    ``error_type`` marks an exception that escaped the tool body (plan item
    P0-2, see ``ToolCall.unhandled``): the record gets ``error_type`` and
    level ``ERROR``. A returned error text has no ``error_type`` and stays
    ``INFO``. ``error_type`` is ignored unless ``outcome`` is ``"error"``.

    Pass ``duration_ms`` measured with ``time.perf_counter()`` (what
    ``ToolCall`` does); it wins over ``start_time``. Without it, the duration
    is derived from ``start_time`` (a ``time.time()`` value, legacy). Either
    way it is clamped to >= 0.

    ``outcome`` is ``"ok"`` or ``"error"``; anything else falls back to ``"ok"``
    (emitting must never raise). On ``"error"`` the record carries
    ``result_count=0`` and ``error`` (the text returned to the client,
    truncated to ``MAX_ERROR_CHARS``); ``message`` keeps its first line only.
    """
    duration_ms = _elapsed_ms(start_time, duration_ms)
    safe_params = _sanitize_params(params or {})
    if outcome not in TOOL_CALL_OUTCOMES:
        outcome = "ok"
    head = f"{tool}({_format_params(safe_params)})"
    if outcome == "error":
        error_text = _truncate(_safe_str(error or ""), MAX_ERROR_CHARS)
        first_line = error_text.splitlines()[0] if error_text else ""
        fields: dict[str, Any] = {
            "tool": tool,
            "params": safe_params,
            "duration_ms": duration_ms,
            "result_count": 0,
            "outcome": "error",
            "error": error_text,
        }
        if error_type:
            fields["error_type"] = _safe_str(error_type)
            message = f"{head} -> unhandled exception in {duration_ms:.0f}ms: {first_line}"
            return emit("tool_call", message, level="ERROR", **fields)
        message = f"{head} -> error in {duration_ms:.0f}ms: {first_line}"
        return emit("tool_call", message, **fields)
    message = f"{head} -> {result_count} results in {duration_ms:.0f}ms"
    fields = {
        "tool": tool,
        "params": safe_params,
        "duration_ms": duration_ms,
        "result_count": result_count,
        "outcome": "ok",
    }
    if degraded:
        fields["degraded"] = True
        message += " (degraded)"
    return emit("tool_call", message, **fields)


# ---------------------------------------------------------------------------
# Event: search_degraded
# ---------------------------------------------------------------------------


@_never_raises
def log_search_degraded_event(
    tool: str,
    stage: str,
    collection: str,
    error_type: str,
    error: str,
    reason: str,
    wording: str,
) -> dict[str, Any]:
    """Emit one ``search_degraded`` event (level ``WARNING``): a search tool
    swallowed a failure and answered with the other collections (plan item
    P0-3(a)). ``reason`` is ``dimension_mismatch``, ``collection_removed`` or
    ``other``, and at stage ``stamp`` ``model_id_mismatch``,
    ``dimension_mismatch`` or ``stored_dim_unreadable``. ``wording`` is the
    human-readable explanation, kept in
    ``message``. ``collection`` is empty for the ``rerank`` stage."""
    error_text = _truncate(_safe_str(error), MAX_ERROR_CHARS)
    where = f" on {collection}" if collection else ""
    message = _truncate(f"{tool}: {stage} failed{where}: {_safe_str(wording)}", MAX_ERROR_CHARS)
    return emit(
        "search_degraded",
        message,
        level="WARNING",
        tool=tool,
        stage=stage,
        collection=collection,
        error_type=error_type,
        error=error_text,
        reason=reason,
    )


# ---------------------------------------------------------------------------
# Event: embed_failure
# ---------------------------------------------------------------------------


@_never_raises
def log_embed_failure_event(
    error: BaseException,
    kind: str,
    batch_size: int,
    model: str,
) -> dict[str, Any]:
    """Emit one ``embed_failure`` event (level ERROR). Never raises."""
    error_type = type(error).__name__
    error_text = _truncate(_safe_str(error), MAX_ERROR_CHARS)
    message = (
        f"embedding failed (kind={kind}, batch_size={batch_size}, model={model}): "
        f"{error_type}: {error_text}"
    )
    return emit(
        "embed_failure",
        message,
        level="ERROR",
        kind=kind,
        batch_size=batch_size,
        model=model,
        error_type=error_type,
        error=error_text,
    )


# ---------------------------------------------------------------------------
# Event: log_epoch_backfill
# ---------------------------------------------------------------------------


@_never_raises
def log_log_epoch_backfill_event(
    collection: str,
    records_checked: int,
    records_missing: int,
    records_updated: int,
    start_time: float | None = None,
    *,
    duration_ms: float | None = None,
) -> dict[str, Any]:
    """Emit one ``log_epoch_backfill`` event.

    Same timing rules as ``log_tool_call_event``: ``duration_ms`` (from
    ``time.perf_counter()``) wins over the legacy ``start_time``
    (``time.time()``); the result is clamped to >= 0. One of the two is
    required (without either, the event is dropped and reported once).
    """
    duration_ms = _elapsed_ms(start_time, duration_ms)
    message = (
        f"backfilled epoch timestamps on {records_updated}/{records_missing} legacy log chunks "
        f"in {collection} ({records_checked} checked) in {duration_ms:.0f}ms"
    )
    return emit(
        "log_epoch_backfill",
        message,
        collection=collection,
        records_checked=records_checked,
        records_missing=records_missing,
        records_updated=records_updated,
        duration_ms=duration_ms,
    )


# ---------------------------------------------------------------------------
# Events: index_run, index_file_failure, index_prune (plan item P2-2)
# ---------------------------------------------------------------------------

INDEX_RUN_OUTCOMES = ("ok", "cancelled", "rejected", "error")
INDEX_FILE_STAGES = ("index", "offset")
INDEX_PRUNE_OUTCOMES = ("ok", "rejected")


def _error_fields(error: Any, error_type: str | None) -> dict[str, Any]:
    fields: dict[str, Any] = {}
    if error_type:
        fields["error_type"] = error_type
    if error is not None:
        fields["error"] = _truncate(_safe_str(error), MAX_ERROR_CHARS)
    return fields


@_never_raises
def log_index_run_event(
    project: str,
    collection: str,
    reset: bool,
    outcome: str,
    files_matched: int,
    files_processed: int,
    files_skipped: int,
    files_failed: int,
    chunks: int,
    *,
    duration_ms: float,
    error: Any = None,
    error_type: str | None = None,
) -> dict[str, Any]:
    """Emit one ``index_run`` event at the end of ``index_project``.

    ``outcome``: ``ok``, ``cancelled``, ``rejected`` (a stamp guard error) or
    ``error`` (another exception, or a missing base path). ``error`` is the
    message only, ``error_type`` the exception class when one ended the run.
    """
    duration_ms = _elapsed_ms(None, duration_ms)
    if outcome in ("rejected", "error"):
        level = "ERROR"
        verb = "rejected" if outcome == "rejected" else "failed"
        detail = _safe_str(error)
        if outcome == "error" and error_type:
            detail = f"{error_type}: {detail}"
        message = f"index run of {project} {verb}: {detail}"
    else:
        level = "WARNING" if files_failed else "INFO"
        message = (
            f"index run of {project}: {files_matched} files matched, {files_processed} processed, "
            f"{files_skipped} skipped, {files_failed} failed, {chunks} chunks in {duration_ms:.0f}ms"
        )
        if outcome == "cancelled":
            message += " (cancelled)"
    return emit(
        "index_run",
        _truncate(message, MAX_ERROR_CHARS),
        level=level,
        project=project,
        collection=collection,
        reset=bool(reset),
        outcome=outcome,
        files_matched=files_matched,
        files_processed=files_processed,
        files_skipped=files_skipped,
        files_failed=files_failed,
        chunks=chunks,
        duration_ms=duration_ms,
        **_error_fields(error, error_type),
    )


@_never_raises
def log_index_file_failure_event(project: str, file: str, stage: str, error: BaseException) -> dict[str, Any]:
    """Emit one ``index_file_failure`` event (level WARNING): one file could
    not be indexed and the run went on. ``stage`` is ``index`` or ``offset``
    (the log offset could not be stored after the chunks were written)."""
    error_type = type(error).__name__
    error_text = _truncate(_safe_str(error), MAX_ERROR_CHARS)
    if stage == "offset":
        head = f"failed to store the log offset of {file} in {project}"
    else:
        head = f"failed to index {file} in {project}"
    return emit(
        "index_file_failure",
        _truncate(f"{head}: {error_type}: {error_text}", MAX_ERROR_CHARS),
        level="WARNING",
        project=project,
        file=file,
        stage=stage,
        error_type=error_type,
        error=error_text,
    )


@_never_raises
def log_index_prune_event(
    project: str,
    collection: str,
    files_checked: int,
    files_pruned: int,
    *,
    duration_ms: float,
    outcome: str = "ok",
    error: Any = None,
    error_type: str | None = None,
) -> dict[str, Any]:
    """Emit one ``index_prune`` event at the end of ``prune_project``.
    ``outcome`` is ``ok`` or ``rejected`` (a stamp guard error)."""
    duration_ms = _elapsed_ms(None, duration_ms)
    if outcome == "rejected":
        level, message = "ERROR", f"prune of {project} rejected: {_safe_str(error)}"
    else:
        level = "INFO"
        message = f"pruned {files_pruned} of {files_checked} indexed files from {project} in {duration_ms:.0f}ms"
    return emit(
        "index_prune",
        _truncate(message, MAX_ERROR_CHARS),
        level=level,
        project=project,
        collection=collection,
        outcome=outcome,
        files_checked=files_checked,
        files_pruned=files_pruned,
        duration_ms=duration_ms,
        **_error_fields(error, error_type),
    )


# ---------------------------------------------------------------------------
# Counters
# ---------------------------------------------------------------------------

# Wall clock for the ``started_at`` timestamp, monotonic clock for uptime.
_PROCESS_STARTED_AT = time.time()
_PROCESS_STARTED_PERF = time.perf_counter()


_COUNTED_EVENTS = (
    "tool_call", "embed_failure", "log_epoch_backfill", "search_degraded",
    "index_run", "index_file_failure", "index_prune",
)


class _InvalidField(ValueError):
    """A counted field has the wrong type or value (the record is skipped)."""

    def __init__(self, field: str, expected: str, value: Any):
        super().__init__(f"{field}: expected {expected}, got {type(value).__name__}")


def _name_field(record: dict[str, Any], field: str) -> str:
    """A string; missing or null -> "?"."""
    value = record.get(field)
    if value is None:
        return "?"
    if isinstance(value, str):
        return value
    raise _InvalidField(field, "a string", value)


def _duration_field(record: dict[str, Any], field: str) -> float:
    """A finite number (not bool); missing or null -> 0.0. A negative value
    is counted as 0.0, not rejected: files written before durations used a
    monotonic clock can contain them (wall-clock step)."""
    value = record.get(field)
    if value is None:
        return 0.0
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise _InvalidField(field, "a number", value)
    try:
        number = float(value)
    except OverflowError:  # an int too large for a float
        raise _InvalidField(field, "a finite number", value) from None
    if not math.isfinite(number):
        raise _InvalidField(field, "a finite number", value)
    return max(0.0, number)


def _count_field(record: dict[str, Any], field: str, default: int | None) -> int | None:
    """A non-negative integer (not bool); missing or null -> ``default``."""
    value = record.get(field)
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise _InvalidField(field, "a non-negative integer", value)
    return value


def _optional_bool_field(record: dict[str, Any], field: str) -> bool | None:
    value = record.get(field)
    if value is None or isinstance(value, bool):
        return value
    raise _InvalidField(field, "a boolean", value)


def _optional_str_field(record: dict[str, Any], field: str) -> str | None:
    value = record.get(field)
    if value is None or isinstance(value, str):
        return value
    raise _InvalidField(field, "a string", value)


def _parse_counted(record: dict[str, Any]) -> tuple[str, tuple] | None:
    """Read and check every field the counters use, before anything is
    counted (so a bad record can never be half-counted). Returns None for an
    event type the counters do not know; raises ``_InvalidField``."""
    event = record.get("event")
    if event == "tool_call":
        return event, (
            _name_field(record, "tool"),
            _duration_field(record, "duration_ms"),
            _count_field(record, "result_count", None),
            # Records written before ``outcome`` existed (and unknown values
            # from newer writers) replay as "ok".
            _optional_str_field(record, "outcome") == "error",
            # Present only when an exception escaped the tool body (P0-2).
            # Records written before it existed replay as handled errors.
            _optional_str_field(record, "error_type") is not None,
            # Present (true) only on an incomplete successful answer (P0-3(a)).
            _optional_bool_field(record, "degraded") is True,
        )
    if event == "search_degraded":
        return event, (_name_field(record, "stage"), _name_field(record, "reason"))
    if event == "embed_failure":
        return event, (_name_field(record, "kind"), _name_field(record, "error_type"))
    if event == "log_epoch_backfill":
        return event, (_name_field(record, "collection"), _count_field(record, "records_updated", 0))
    if event == "index_run":
        return event, (_name_field(record, "outcome"), _count_field(record, "chunks", 0))
    if event == "index_file_failure":
        return event, (_name_field(record, "stage"), _name_field(record, "error_type"))
    if event == "index_prune":
        return event, (_count_field(record, "files_pruned", 0),)
    return None


def _invalid_reason(record: dict[str, Any]) -> str:
    try:
        _parse_counted(record)
    except _InvalidField as e:
        return str(e)
    return "unknown event type"


class _Counters:
    """Thread-safe aggregate counters over events. Fed by ``emit()`` (live)
    and by ``aggregate_events_from_log()`` (replay) through the same
    ``ingest()`` method, so both paths produce the same numbers for the same
    events."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.reset()

    def reset(self) -> None:
        with self._lock:
            self._tool_calls: dict[str, dict[str, Any]] = {}
            self._embed_failures_by_kind: dict[str, int] = {}
            self._embed_failures_by_error_type: dict[str, int] = {}
            self._backfills_by_collection: dict[str, dict[str, int]] = {}
            self._degraded_by_stage: dict[str, int] = {}
            self._degraded_by_reason: dict[str, int] = {}
            self._index_runs_by_outcome: dict[str, int] = {}
            self._index_chunks = 0
            self._file_failures_by_stage: dict[str, int] = {}
            self._file_failures_by_error_type: dict[str, int] = {}
            self._prunes = 0
            self._files_pruned = 0

    def ingest(self, record: dict[str, Any]) -> bool:
        """Fold one event record into the counters. Returns False, counting
        nothing, for unknown event types (so old/new log files can be
        replayed safely) and for records whose counted fields have the wrong
        type (see ``_parse_counted``)."""
        try:
            parsed = _parse_counted(record)
        except _InvalidField:
            return False
        if parsed is None:
            return False
        event, values = parsed
        with self._lock:
            if event == "tool_call":
                tool, duration, result_count, is_error, has_error_type, degraded = values
                t = self._tool_calls.setdefault(
                    tool,
                    {
                        "count": 0,
                        "total_duration_ms": 0.0,
                        "max_duration_ms": 0.0,
                        "error_calls": 0,
                        "unhandled_calls": 0,
                        "zero_result_calls": 0,
                        "degraded_calls": 0,
                    },
                )
                t["count"] += 1
                t["total_duration_ms"] += duration
                t["max_duration_ms"] = max(t["max_duration_ms"], duration)
                if is_error:
                    t["error_calls"] += 1
                    # A subset of error_calls: the exception escaped the body.
                    if has_error_type:
                        t["unhandled_calls"] += 1
                else:
                    if result_count == 0:
                        # Only successful calls count as "zero result": an
                        # error is not an empty answer.
                        t["zero_result_calls"] += 1
                    if degraded:
                        # Successful but incomplete. Can overlap zero_result_calls.
                        t["degraded_calls"] += 1
            elif event == "search_degraded":
                stage, reason = values
                self._degraded_by_stage[stage] = self._degraded_by_stage.get(stage, 0) + 1
                self._degraded_by_reason[reason] = self._degraded_by_reason.get(reason, 0) + 1
            elif event == "embed_failure":
                kind, error_type = values
                self._embed_failures_by_kind[kind] = self._embed_failures_by_kind.get(kind, 0) + 1
                self._embed_failures_by_error_type[error_type] = (
                    self._embed_failures_by_error_type.get(error_type, 0) + 1
                )
            elif event == "index_run":
                outcome, chunks = values
                self._index_runs_by_outcome[outcome] = self._index_runs_by_outcome.get(outcome, 0) + 1
                self._index_chunks += chunks
            elif event == "index_file_failure":
                stage, error_type = values
                self._file_failures_by_stage[stage] = self._file_failures_by_stage.get(stage, 0) + 1
                self._file_failures_by_error_type[error_type] = (
                    self._file_failures_by_error_type.get(error_type, 0) + 1
                )
            elif event == "index_prune":
                (files_pruned,) = values
                self._prunes += 1
                self._files_pruned += files_pruned
            else:  # log_epoch_backfill
                collection, records_updated = values
                c = self._backfills_by_collection.setdefault(collection, {"events": 0, "records_updated": 0})
                c["events"] += 1
                c["records_updated"] += records_updated
        return True

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            by_tool = {}
            for tool in sorted(self._tool_calls):
                t = self._tool_calls[tool]
                by_tool[tool] = {
                    "count": t["count"],
                    "total_duration_ms": round(t["total_duration_ms"], 1),
                    "avg_duration_ms": round(t["total_duration_ms"] / t["count"], 1),
                    "max_duration_ms": round(t["max_duration_ms"], 1),
                    "error_calls": t["error_calls"],
                    "unhandled_calls": t["unhandled_calls"],
                    "zero_result_calls": t["zero_result_calls"],
                    "degraded_calls": t["degraded_calls"],
                }
            by_collection = {c: dict(v) for c, v in sorted(self._backfills_by_collection.items())}
            return {
                "tool_calls": {
                    "total": sum(t["count"] for t in by_tool.values()),
                    "errors": sum(t["error_calls"] for t in by_tool.values()),
                    "unhandled": sum(t["unhandled_calls"] for t in by_tool.values()),
                    "degraded": sum(t["degraded_calls"] for t in by_tool.values()),
                    "by_tool": by_tool,
                },
                "search_degraded": {
                    "total": sum(self._degraded_by_stage.values()),
                    "by_stage": dict(sorted(self._degraded_by_stage.items())),
                    "by_reason": dict(sorted(self._degraded_by_reason.items())),
                },
                "embed_failures": {
                    "total": sum(self._embed_failures_by_kind.values()),
                    "by_kind": dict(sorted(self._embed_failures_by_kind.items())),
                    "by_error_type": dict(sorted(self._embed_failures_by_error_type.items())),
                },
                "indexing": {
                    "runs": sum(self._index_runs_by_outcome.values()),
                    "by_outcome": dict(sorted(self._index_runs_by_outcome.items())),
                    "chunks_total": self._index_chunks,
                    "file_failures": {
                        "total": sum(self._file_failures_by_stage.values()),
                        "by_stage": dict(sorted(self._file_failures_by_stage.items())),
                        "by_error_type": dict(sorted(self._file_failures_by_error_type.items())),
                    },
                    "prunes": self._prunes,
                    "files_pruned_total": self._files_pruned,
                },
                "log_epoch_backfills": {
                    # Only backfills that updated something emit an event, so
                    # this is "backfills with updates", not "checks".
                    "events": sum(c["events"] for c in by_collection.values()),
                    "records_updated_total": sum(c["records_updated"] for c in by_collection.values()),
                    "by_collection": by_collection,
                },
            }


_counters = _Counters()


def reset_counters() -> None:
    """Zero the live counters, including ``stderr_dropped_events`` (tests)."""
    global _stderr_dropped
    _counters.reset()
    with _stderr_dropped_lock:
        _stderr_dropped = 0


def get_metrics_snapshot() -> dict[str, Any]:
    """Live counters of THIS process (what the ``get_metrics`` MCP tool returns)."""
    return {
        "source": "live",
        "process": {
            "pid": os.getpid(),
            "run_id": run_id(),
            "started_at": datetime.fromtimestamp(_PROCESS_STARTED_AT, timezone.utc)
            .strftime("%Y-%m-%dT%H:%M:%SZ"),
            "uptime_seconds": round(time.perf_counter() - _PROCESS_STARTED_PERF, 1),
            # Events dropped for stderr only (pipe not read). P0-4(2).
            "stderr_dropped_events": stderr_dropped_events(),
        },
        **_counters.snapshot(),
    }


# ---------------------------------------------------------------------------
# JSONL replay (CLI)
# ---------------------------------------------------------------------------


def aggregate_events_from_log(path: str | Path) -> dict[str, Any]:
    """Replay a JSONL events file into the same snapshot shape as
    ``get_metrics_snapshot()``. Malformed or truncated lines (e.g. a crash
    mid-write), unknown event types and records whose counted fields have the
    wrong type are skipped and counted, never fatal.
    A missing file yields an all-zero snapshot with ``file.exists == False``."""
    path = Path(path)
    counters = _Counters()
    lines_total = lines_parsed = lines_skipped = 0
    first_ts: str | None = None
    last_ts: str | None = None
    # A run is its run_id. Records written before run_id existed count by pid.
    runs: set[tuple[str, Any]] = set()

    if path.exists():
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            for raw in fh:
                line = raw.strip()
                if not line:
                    continue
                lines_total += 1
                try:
                    record = json.loads(line)
                except json.JSONDecodeError:
                    lines_skipped += 1
                    continue
                try:
                    counted = isinstance(record, dict) and counters.ingest(record)
                except Exception:
                    # Safety net: whatever a future field does, one line never
                    # stops the replay.
                    counted = False
                if not counted:
                    lines_skipped += 1
                    continue
                lines_parsed += 1
                ts = record.get("ts")
                if isinstance(ts, str):
                    first_ts = first_ts or ts
                    last_ts = ts
                rid = record.get("run_id")
                if isinstance(rid, str) and rid:
                    runs.add(("run", rid))
                elif isinstance(record.get("pid"), int):
                    runs.add(("pid", record["pid"]))

    return {
        "source": "jsonl_replay",
        "file": {
            "path": str(path),
            "exists": path.exists(),
            "lines_total": lines_total,
            "lines_parsed": lines_parsed,
            "lines_skipped": lines_skipped,
            "first_ts": first_ts,
            "last_ts": last_ts,
            "process_count": len(runs),
        },
        **counters.snapshot(),
    }


def format_metrics_text(snapshot: dict[str, Any]) -> str:
    """Human-readable rendering of a live or replayed snapshot."""
    out: list[str] = []
    if snapshot.get("source") == "jsonl_replay":
        f = snapshot["file"]
        out.append(f"Event log : {f['path']}")
        if not f["exists"]:
            out.append("            (file not found — nothing has been logged yet)")
        else:
            span = f"{f['first_ts']} -> {f['last_ts']}" if f["first_ts"] else "-"
            out.append(
                f"Events    : {f['lines_parsed']} parsed, {f['lines_skipped']} skipped "
                f"(malformed/unknown/wrong-typed), {f['process_count']} process(es)"
            )
            out.append(f"Span      : {span}")
    else:
        p = snapshot["process"]
        out.append(
            f"Process   : pid {p['pid']}, run {p['run_id']}, started {p['started_at']}, "
            f"up {p['uptime_seconds']}s (live counters)"
        )

    tc = snapshot["tool_calls"]
    out.append("")
    errors = tc.get("errors", 0)
    unhandled = tc.get("unhandled", 0)
    suffix = ""
    if errors:
        suffix = f" ({errors} error{'s' if errors != 1 else ''}" + (f", {unhandled} unhandled" if unhandled else "") + ")"
    out.append(f"Tool calls: {tc['total']}" + suffix)
    if tc["by_tool"]:
        out.append(
            f"  {'tool':<24} {'calls':>6} {'errors':>6} {'avg ms':>9} {'max ms':>9} {'zero-result':>12}"
        )
        for tool, t in tc["by_tool"].items():
            out.append(
                f"  {tool:<24} {t['count']:>6} {t.get('error_calls', 0):>6} {t['avg_duration_ms']:>9.1f} "
                f"{t['max_duration_ms']:>9.1f} {t['zero_result_calls']:>12}"
            )

    sd = snapshot.get("search_degraded") or {}
    if sd.get("total"):
        degraded_calls = tc.get("degraded", 0)
        out.append("")
        out.append(f"Search degraded: {sd['total']} event(s), {degraded_calls} degraded call(s)")
        out.append("  by stage : " + ", ".join(f"{k}={v}" for k, v in sd["by_stage"].items()))
        out.append("  by reason: " + ", ".join(f"{k}={v}" for k, v in sd["by_reason"].items()))

    ef = snapshot["embed_failures"]
    out.append("")
    out.append(f"Embed failures: {ef['total']}")
    if ef["total"]:
        out.append("  by kind      : " + ", ".join(f"{k}={v}" for k, v in ef["by_kind"].items()))
        out.append("  by error type: " + ", ".join(f"{k}={v}" for k, v in ef["by_error_type"].items()))

    ix = snapshot.get("indexing") or {}
    failures = (ix.get("file_failures") or {}).get("total", 0)
    if ix.get("runs") or failures or ix.get("prunes"):
        out.append("")
        out.append(
            f"Indexing: {ix['runs']} run(s), {ix['chunks_total']} chunk(s), {failures} file failure(s), "
            f"{ix['prunes']} prune(s) ({ix['files_pruned_total']} file(s) pruned)"
        )
        if ix["by_outcome"]:
            out.append("  by outcome       : " + ", ".join(f"{k}={v}" for k, v in ix["by_outcome"].items()))
        if failures:
            out.append("  failures by stage: " + ", ".join(
                f"{k}={v}" for k, v in ix["file_failures"]["by_stage"].items()))
    bf = snapshot["log_epoch_backfills"]
    out.append("")
    out.append(
        f"Log-epoch backfills: {bf['events']} event(s), {bf['records_updated_total']} record(s) updated"
    )
    for collection, c in bf["by_collection"].items():
        out.append(f"  {collection:<24} {c['events']} event(s), {c['records_updated']} updated")
    return "\n".join(out)
