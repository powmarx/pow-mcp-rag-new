"""Logging must never break the caller (plan item P0-1).

``emit()`` has four steps: update the in-process counters, serialise the
record, write it to stderr, append it to the JSONL file. Each step is guarded
on its own, so one failing step neither raises into the caller nor stops the
other steps. The first failure of each kind is reported once with an
``[observability] WARNING: ...`` line on stderr, the same way the file sink
already did; ``configure()`` re-arms the warnings.

Only ``Exception`` is swallowed: ``KeyboardInterrupt`` / ``SystemExit`` still
propagate.
"""

import errno
import io
import json
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

_SRC_DIR = Path(__file__).parent.parent.parent / "src"
sys.path.insert(0, str(_SRC_DIR))

from rag_mcp import observability
from rag_mcp.embedding_generator import EmbeddingGenerator
from rag_mcp.tools.helpers import ToolCall, log_tool_call

WARNING_PREFIX = "[observability] WARNING"


# ---------------------------------------------------------------------------
# Fixtures / helpers
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _clean_observability_state(monkeypatch):
    monkeypatch.delenv(observability.ENV_LOG_PATH, raising=False)
    observability.configure(None)
    observability.reset_counters()
    yield
    observability.configure(None)
    observability.reset_counters()


@pytest.fixture
def log_file(tmp_path):
    path = tmp_path / "events.jsonl"
    observability.configure(path)
    return path


class _RaisingStream:
    """A stderr replacement whose every write raises ``exc``."""

    def __init__(self, exc: BaseException):
        self.exc = exc
        self.attempted: list[str] = []

    def write(self, text):
        self.attempted.append(text)
        raise self.exc

    def flush(self):
        pass


class _JsonRejectingStream:
    """Fails only on JSON event lines, accepts everything else. Lets a test
    see the one-time warning that a fully broken stream would swallow."""

    def __init__(self):
        self.accepted: list[str] = []

    def write(self, text):
        if text.startswith("{"):
            raise OSError(errno.EAGAIN, "Resource temporarily unavailable")
        self.accepted.append(text)
        return len(text)

    def flush(self):
        pass

    def lines(self) -> list[str]:
        return [ln for ln in "".join(self.accepted).splitlines() if ln.strip()]


class _Unprintable:
    def __str__(self):
        raise RuntimeError("no str for you")

    def __repr__(self):
        raise RuntimeError("no repr for you")


def _file_records(path: Path) -> list[dict]:
    return [json.loads(ln) for ln in path.read_text(encoding="utf-8").splitlines() if ln.strip()]


def _stderr_lines(capsys) -> list[str]:
    return [ln for ln in capsys.readouterr().err.splitlines() if ln.strip()]


def _warnings(lines: list[str]) -> list[str]:
    return [ln for ln in lines if ln.startswith(WARNING_PREFIX)]


def _json_records(lines: list[str]) -> list[dict]:
    return [json.loads(ln) for ln in lines if ln.startswith("{")]


def _tool_calls_total() -> int:
    return observability.get_metrics_snapshot()["tool_calls"]["total"]


# ---------------------------------------------------------------------------
# stderr sink failures
# ---------------------------------------------------------------------------

STDERR_FAILURES = [
    pytest.param(BrokenPipeError(errno.EPIPE, "Broken pipe"), id="broken-pipe"),
    pytest.param(OSError(errno.EINVAL, "Invalid argument"), id="oserror-einval"),
    pytest.param(ValueError("I/O operation on closed file."), id="closed-file"),
]


@pytest.mark.parametrize("exc", STDERR_FAILURES)
def test_broken_stderr_does_not_break_ok_or_error_returns(exc, log_file, monkeypatch):
    monkeypatch.setattr(sys, "stderr", _RaisingStream(exc))

    assert ToolCall("search_docs", {"query": "q"}).ok(3, "the results") == "the results"
    assert ToolCall("search_docs", {"query": ""}).error("Error: empty") == "Error: empty"

    recs = _file_records(log_file)
    assert [(r["tool"], r["outcome"]) for r in recs] == [("search_docs", "ok"), ("search_docs", "error")], \
        "file sink still written"
    assert _tool_calls_total() == 2, "counters still updated"


def test_broken_stderr_is_reported_once(log_file, monkeypatch):
    stream = _JsonRejectingStream()
    monkeypatch.setattr(sys, "stderr", stream)

    for i in range(3):
        log_tool_call("a", {"i": i}, time.time(), 1)

    warnings = _warnings(stream.lines())
    assert len(warnings) == 1, stream.lines()
    assert "stderr" in warnings[0] and "BlockingIOError" in warnings[0]  # OSError(EAGAIN) maps to this subclass
    assert len(_file_records(log_file)) == 3


def test_fully_broken_stderr_attempts_the_warning_only_once(monkeypatch):
    stream = _RaisingStream(BrokenPipeError(errno.EPIPE, "Broken pipe"))
    monkeypatch.setattr(sys, "stderr", stream)

    for _ in range(5):
        log_tool_call("a", {}, time.time(), 1)

    # Each event line is attempted; the warning only once, not once per call.
    # (Counted by content, not by number of write() calls, which is a detail
    # of how print() splits its output.)
    assert len([t for t in stream.attempted if t.startswith("{")]) == 5
    assert len([t for t in stream.attempted if t.startswith(WARNING_PREFIX)]) == 1
    assert _tool_calls_total() == 5


def test_missing_stderr_never_falls_back_to_stdout(log_file, monkeypatch, capsys):
    """``print(file=None)`` writes to stdout, which is the MCP JSON-RPC channel
    in stdio mode. With ``sys.stderr is None`` (e.g. pythonw) nothing may go there."""
    monkeypatch.setattr(sys, "stderr", None)

    assert ToolCall("a", {}).ok(1, "text") == "text"

    assert capsys.readouterr().out == ""
    assert len(_file_records(log_file)) == 1


def test_file_sink_warning_with_broken_stderr_does_not_raise(tmp_path, monkeypatch):
    """The existing file-sink warning is itself a stderr write."""
    blocker = tmp_path / "not-a-dir"
    blocker.write_text("")
    observability.configure(blocker / "events.jsonl")
    monkeypatch.setattr(sys, "stderr", _RaisingStream(BrokenPipeError(errno.EPIPE, "Broken pipe")))

    assert ToolCall("a", {}).ok(1, "text") == "text"
    assert _tool_calls_total() == 1


def test_real_tool_returns_its_text_with_broken_stderr(log_file, monkeypatch):
    from rag_mcp.tools import search as search_mod

    col = MagicMock()
    col.get.return_value = {
        "ids": ["c1"],
        "documents": ["int NOTE_MAX = 3; // NOTE_MAX used here"],
        "metadatas": [{"file_path": "inc/notes.h", "file_type": "header"}],
    }
    ctx = MagicMock()
    ctx.store.get_collection.return_value = col
    # The project is configured (config_loader.project_state).
    ctx.config.projects = [SimpleNamespace(name="proj", removed=False)]
    monkeypatch.setattr(search_mod, "_ctx", ctx)
    monkeypatch.setattr(sys, "stderr", _RaisingStream(BrokenPipeError(errno.EPIPE, "Broken pipe")))

    out = search_mod.find_variable("NOTE_MAX", project="proj")

    assert "Found 'NOTE_MAX' in 1 file(s)" in out
    assert [r["tool"] for r in _file_records(log_file)] == ["find_variable"]


# ---------------------------------------------------------------------------
# Counter ingest failures
# ---------------------------------------------------------------------------


def _break_ingest(monkeypatch, exc: BaseException):
    def boom(record):
        raise exc

    monkeypatch.setattr(observability._counters, "ingest", boom)


def test_failing_ingest_is_reported_once_and_sinks_still_written(log_file, monkeypatch, capsys):
    _break_ingest(monkeypatch, RuntimeError("boom"))

    assert ToolCall("a", {}).ok(1, "first") == "first"
    assert ToolCall("a", {}).error("Error: x") == "Error: x"

    lines = _stderr_lines(capsys)
    warnings = _warnings(lines)
    assert len(warnings) == 1
    assert "counters" in warnings[0] and "RuntimeError: boom" in warnings[0]
    assert [r["outcome"] for r in _json_records(lines)] == ["ok", "error"], "stderr sink still written"
    assert [r["outcome"] for r in _file_records(log_file)] == ["ok", "error"], "file sink still written"


def test_keyboard_interrupt_is_not_swallowed(monkeypatch):
    _break_ingest(monkeypatch, KeyboardInterrupt())
    with pytest.raises(KeyboardInterrupt):
        log_tool_call("a", {}, time.time(), 1)


# ---------------------------------------------------------------------------
# Serialisation / event-building failures
# ---------------------------------------------------------------------------


def test_param_with_raising_str_and_repr_still_emits(log_file, capsys):
    assert ToolCall("a", {"x": _Unprintable(), "k": 1}).ok(1, "text") == "text"

    lines = _stderr_lines(capsys)
    assert _warnings(lines) == [], "handled in place, nothing to report"
    rec = _json_records(lines)[0]
    assert rec["params"] == {"x": "<unprintable _Unprintable>", "k": 1}
    assert rec["tool"] == "a" and rec["result_count"] == 1
    assert _file_records(log_file) == [rec]


def _circular_dict() -> dict:
    params: dict = {"a": []}
    params["a"].append(params)
    return params


def _circular_list() -> dict:
    lst: list = [1]
    lst.append(lst)
    return {"l": lst, "k": 1}


def _shared_not_circular() -> dict:
    shared = [1, 2]
    return {"a": shared, "b": {"c": shared}, (0,): "forces the fallback"}


class _UnprintableKey:
    def __hash__(self):
        return 1

    def __str__(self):
        raise RuntimeError("no str")


# (params passed to the tool, params expected in the JSON line)
UNSERIALISABLE_PARAMS = [
    # The tool_call helper copies the top-level params dict, so the cycle is
    # cut where the original dict repeats, one level down.
    pytest.param(_circular_dict(), {"a": [{"a": "<circular>"}]}, id="circular-dict"),
    pytest.param(_circular_list(), {"l": [1, "<circular>"], "k": 1}, id="circular-list"),
    pytest.param({(1, 2): "tuple key"}, {"(1, 2)": "tuple key"}, id="tuple-key"),
    pytest.param(
        {"query": "q", "top_k": 5, "nested": {"deep": {frozenset(): 1}, "ok": [1, "x"]}},
        {"query": "q", "top_k": 5, "nested": {"deep": {"frozenset()": 1}, "ok": [1, "x"]}},
        id="bad-key-deep-inside-good-siblings-untouched",
    ),
    pytest.param(
        # json.dumps turns these native keys into "1" / "null" / "true" / "1.5":
        # the fallback must do exactly the same.
        # (2, not 1: in Python 1 == True, so they would be the same dict key.)
        {2: "int", None: "none", True: "bool", 1.5: "float", (2,): "tuple"},
        {"2": "int", "null": "none", "true": "bool", "1.5": "float", "(2,)": "tuple"},
        id="native-keys-keep-json-conversion",
    ),
    pytest.param(
        _shared_not_circular(),
        {"a": [1, 2], "b": {"c": [1, 2]}, "(0,)": "forces the fallback"},
        id="shared-reference-is-not-circular",
    ),
    pytest.param(
        {"p": Path("inc/a.h"), "s": {3}, "u": _Unprintable(), (9,): "x"},
        {"p": str(Path("inc/a.h")), "s": "{3}", "u": "<unprintable _Unprintable>", "(9,)": "x"},
        id="odd-values-same-as-normal-path",
    ),
    pytest.param({_UnprintableKey(): "v"}, {"<unprintable _UnprintableKey>": "v"}, id="unprintable-key"),
]


@pytest.mark.parametrize("params, expected", UNSERIALISABLE_PARAMS)
def test_unserialisable_params_stay_an_object(params, expected, log_file, capsys):
    assert ToolCall("a", params).ok(2, "text") == "text"
    assert ToolCall("a", params).ok(2, "text") == "text"

    lines = _stderr_lines(capsys)
    assert len(_warnings(lines)) == 1, "reported once"
    recs = _json_records(lines)
    assert len(recs) == 2
    for rec in recs:
        assert rec["params"] == expected, "params stays an object; only the bad key/value is text"
        # Every envelope / event field survives unchanged.
        assert rec["event"] == "tool_call" and rec["tool"] == "a"
        assert rec["result_count"] == 2 and rec["outcome"] == "ok"
        assert isinstance(rec["duration_ms"], float)
        # version: present when the package is installed. component: only
        # after an entry point called configure_from_config().
        assert set(rec) - {"version", "component"} == {
            "ts", "level", "event", "pid", "run_id", "message", "tool", "params",
            "duration_ms", "result_count", "outcome"}
    assert _file_records(log_file) == recs
    assert _tool_calls_total() == 2


def test_too_deeply_nested_params_stay_an_object(log_file, capsys):
    deep: dict = {}
    node = deep
    for _ in range(20_000):  # deeper than json.dumps can go (RecursionError)
        node["n"] = {}
        node = node["n"]

    assert ToolCall("a", {"deep": deep, "k": 1}).ok(1, "text") == "text"

    rec = _json_records(_stderr_lines(capsys))[0]
    params = rec["params"]
    assert isinstance(params, dict) and params["k"] == 1
    depth, node = 0, params["deep"]
    while isinstance(node, dict):
        node, depth = node["n"], depth + 1
    assert node == "<too deep>"
    assert depth < observability._MAX_JSON_DEPTH
    assert _file_records(log_file) == [rec]


def _nested(levels: int) -> dict:
    root: dict = {}
    node = root
    for _ in range(levels):
        node["n"] = {}
        node = node["n"]
    return root


@pytest.mark.parametrize(
    "value",
    [
        {"ts": "t", "event": "tool_call", "params": {"query": "q", "top_k": 5, "xs": [1, 2.5, None, True]}},
        {"params": {"p": Path("a/b"), "t": (1, 2), "e": "", "u": "ünïcode ✓"}},
        {"params": {1: "int key", None: "none key"}},
        {"params": {}},
        {"params": {"deep": _nested(150)}},
    ],
)
def test_fallback_does_not_change_what_serialises_normally(value):
    """The fallback is only used when ``json.dumps`` fails, but it must render
    every good value exactly as the normal path does."""
    assert observability._dumps(observability._json_safe(value)) == observability._dumps(value)


@pytest.mark.parametrize(
    "call",
    [
        pytest.param(lambda: observability.log_tool_call_event("a", ["not", "a", "dict"], time.time(), 1),
                     id="tool_call-params-not-a-dict"),
        pytest.param(lambda: observability.log_tool_call_event("a", {}, None, 1),
                     id="tool_call-start-time-none"),
        pytest.param(lambda: observability.log_log_epoch_backfill_event("c", 1, 1, 1, "not-a-time"),
                     id="backfill-start-time-str"),
    ],
)
def test_bad_arguments_to_event_helpers_never_raise(call, capsys):
    assert call() == {}
    assert call() == {}
    assert len(_warnings(_stderr_lines(capsys))) == 1, "reported once"


def test_embed_failure_with_unprintable_exception_still_emits(capsys):
    class WeirdError(Exception):
        def __str__(self):
            raise RuntimeError("cannot render")

    rec = observability.log_embed_failure_event(WeirdError(), kind="query", batch_size=1, model="m")

    assert rec["error_type"] == "WeirdError"
    assert rec["error"] == "<unprintable WeirdError>"
    assert _json_records(_stderr_lines(capsys)) == [rec]


# ---------------------------------------------------------------------------
# Embedding errors survive broken logging
# ---------------------------------------------------------------------------


def test_encode_reraises_original_exception_when_logging_is_broken(monkeypatch):
    original = RuntimeError("orig")
    gen = EmbeddingGenerator("m")
    gen.model = MagicMock()
    gen.model.encode.side_effect = original
    monkeypatch.setattr(sys, "stderr", _RaisingStream(BrokenPipeError(errno.EPIPE, "Broken pipe")))
    _break_ingest(monkeypatch, RuntimeError("ingest broken"))

    with pytest.raises(RuntimeError) as excinfo:
        gen.encode(["x"])

    assert excinfo.value is original


# ---------------------------------------------------------------------------
# Warning bookkeeping
# ---------------------------------------------------------------------------


def test_each_failure_kind_is_reported_separately(log_file, monkeypatch, capsys):
    _break_ingest(monkeypatch, RuntimeError("boom"))
    ToolCall("a", {(1,): "x"}).ok(1, "t")
    ToolCall("a", {(1,): "x"}).ok(1, "t")

    warnings = _warnings(_stderr_lines(capsys))
    assert len(warnings) == 2, warnings
    assert any("counters" in w for w in warnings)
    assert any("serialise" in w for w in warnings)


def test_rejected_record_and_failing_counters_are_reported_separately(monkeypatch, capsys):
    """Two different counter problems: the first must not silence the second."""
    observability.emit("tool_call", "m", tool="x", duration_ms="abc", result_count=1, outcome="ok")
    _break_ingest(monkeypatch, RuntimeError("boom"))
    log_tool_call("a", {}, time.time(), 1)

    warnings = _warnings(_stderr_lines(capsys))
    assert len(warnings) == 2, warnings
    assert "counters skipped a tool_call event" in warnings[0]
    assert "cannot update the in-process counters" in warnings[1]


def _real_stderr_like() -> io.TextIOWrapper:
    """What Python gives a process as stderr: UTF-8 (here) with
    errors="backslashreplace". pytest's capture stream is strict instead."""
    return io.TextIOWrapper(io.BytesIO(), encoding="utf-8", errors="backslashreplace", write_through=True)


def test_lone_surrogate_in_params_is_written_to_the_file(log_file, monkeypatch):
    """A JSON string may carry a lone surrogate escape (``"\\ud800"``); the
    file sink writes it escaped instead of dropping the event."""
    stream = _real_stderr_like()
    monkeypatch.setattr(sys, "stderr", stream)
    query = json.loads('"abc\\ud800"')
    assert query == "abc\ud800"

    assert ToolCall("search_docs", {"query": query}).ok(1, "text") == "text"
    assert ToolCall("list_projects", {}).ok(1, "t") == "t"

    stderr_text = stream.buffer.getvalue().decode("utf-8")
    assert WARNING_PREFIX not in stderr_text, stderr_text
    recs = _file_records(log_file)
    assert [r["tool"] for r in recs] == ["search_docs", "list_projects"]
    assert recs[0]["params"]["query"] == query, "the escape round-trips"
    assert log_file.read_text(encoding="utf-8").splitlines() == stderr_text.splitlines(), \
        "file and stderr carry the same line"

    snap = observability.aggregate_events_from_log(log_file)
    assert (snap["file"]["lines_parsed"], snap["file"]["lines_skipped"]) == (2, 0)


def test_configure_rearms_the_warnings(monkeypatch, capsys):
    _break_ingest(monkeypatch, RuntimeError("boom"))
    log_tool_call("a", {}, time.time(), 1)
    log_tool_call("a", {}, time.time(), 1)
    observability.configure(None)
    log_tool_call("a", {}, time.time(), 1)

    assert len(_warnings(_stderr_lines(capsys))) == 2
