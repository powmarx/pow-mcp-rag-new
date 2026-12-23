"""Exceptions that escape a tool body (plan item P0-2).

Before: the MCP SDK turned such an exception into an error result for the
client and nothing was logged, so there was no event, no counter and no
traceback. Now every function whose body creates a ``ToolCall`` is wrapped by
``guard_tool``:

  * the body's ``ToolCall`` emits one ``tool_call`` with ``outcome="error"``,
    ``error_type``, ``error="<Type>: <message>"`` and level ``ERROR``
  * the traceback goes to stderr (honouring ``RAG_OBSERVABILITY_STDERR``)
  * the exception is re-raised unchanged
  * nested guarded calls each report their own ``ToolCall``
  * counters: ``unhandled_calls`` per tool (a subset of ``error_calls``) and
    ``tool_calls.unhandled``
"""

import ast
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
from rag_mcp.tools import helpers, search
from rag_mcp.tools.helpers import ToolCall, guard_tool

_TOOLS_DIR = _SRC_DIR / "rag_mcp" / "tools"
_MODULES = ("search", "documents", "management", "logs")


@pytest.fixture(autouse=True)
def _clean_state(monkeypatch):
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


def _events(path: Path) -> list[dict]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]


@pytest.fixture
def ctx(monkeypatch):
    """A search context whose store can be told to fail."""
    c = MagicMock()
    c.ensure_model_loaded.return_value = None
    c.embedding_gen.encode_query.return_value = [0.0, 0.0, 0.0]
    c.config.reranker.enabled = False
    c.config.storage.collection_prefix = "rag"
    # rag_a, the collection these tests list, belongs to a configured project.
    c.config.projects = [SimpleNamespace(name="a", removed=False, description="")]
    c.reindex_in_progress.return_value = False
    monkeypatch.setattr(search, "_ctx", c)
    return c


# ---------------------------------------------------------------------------
# One tool body
# ---------------------------------------------------------------------------


def test_escaped_exception_emits_one_error_event_and_propagates(ctx, log_file, capsys):
    ctx.store.list_collections.side_effect = RuntimeError("chroma down")

    with pytest.raises(RuntimeError, match="chroma down"):
        search._search_docs_sync("dispense")

    (event,) = _events(log_file)
    assert event["tool"] == "search_docs"
    assert event["outcome"] == "error"
    assert event["error_type"] == "RuntimeError"
    assert event["error"] == "RuntimeError: chroma down"
    assert event["level"] == "ERROR"
    assert event["result_count"] == 0
    assert event["params"]["query"] == "dispense"
    assert "unhandled exception" in event["message"]

    err = capsys.readouterr().err
    assert "[observability] traceback of the unhandled exception in search_docs:" in err
    assert "Traceback (most recent call last)" in err
    assert "RuntimeError: chroma down" in err

    tc = observability.get_metrics_snapshot()["tool_calls"]
    assert tc["errors"] == 1 and tc["unhandled"] == 1
    sd = tc["by_tool"]["search_docs"]
    assert sd["error_calls"] == 1 and sd["unhandled_calls"] == 1 and sd["zero_result_calls"] == 0


def test_returned_error_text_has_no_error_type_and_stays_info(ctx, log_file):
    out = search._search_docs_sync("")
    assert out == "Error: query must not be empty."
    (event,) = _events(log_file)
    assert event["outcome"] == "error"
    assert "error_type" not in event
    assert event["level"] == "INFO"
    assert observability.get_metrics_snapshot()["tool_calls"]["unhandled"] == 0


def test_normal_return_emits_once_and_prints_no_traceback(ctx, log_file, capsys):
    ctx.store.list_collections.return_value = []
    out = search._search_docs_sync("q")
    assert out.startswith("No indexed collections found")
    assert len(_events(log_file)) == 1
    assert "traceback" not in capsys.readouterr().err


def test_current_call_is_restored_after_an_exception(ctx):
    ctx.store.list_collections.side_effect = RuntimeError("x")
    before = helpers._current_call.get()
    with pytest.raises(RuntimeError):
        search._search_docs_sync("q")
    assert helpers._current_call.get() is before


# ---------------------------------------------------------------------------
# Nested calls
# ---------------------------------------------------------------------------


def test_nested_raise_emits_one_event_per_implementation(ctx, log_file):
    # find_function -> _search_docs_sync, which raises on list_collections.
    ctx.store.list_collections.side_effect = RuntimeError("down")
    with pytest.raises(RuntimeError):
        search._find_function_sync("Foo")
    events = _events(log_file)
    assert [(e["tool"], e.get("error_type")) for e in events] == [
        ("search_docs", "RuntimeError"),
        ("find_function", "RuntimeError"),
    ]


def test_nested_successes_then_outer_raise(ctx, log_file):
    # Both nested searches answer (no hits), then find_function's own
    # list_collections call raises.
    empty = MagicMock()
    empty.name = "rag_a"
    empty.query.return_value = {"documents": [[]], "metadatas": [[]], "distances": [[]]}
    ctx.store.client.get_collection.return_value = empty
    meta = MagicMock()
    meta.name = "rag_a"
    ctx.store.list_collections.side_effect = [[meta], [meta], RuntimeError("late")]
    with pytest.raises(RuntimeError, match="late"):
        search._find_function_sync("Foo")
    events = _events(log_file)
    assert [(e["tool"], e["outcome"], e.get("error_type")) for e in events] == [
        ("search_docs", "ok", None),
        ("search_docs", "ok", None),
        ("find_function", "error", "RuntimeError"),
    ]
    snap = observability.get_metrics_snapshot()["tool_calls"]
    assert snap["errors"] == 1 and snap["unhandled"] == 1


# ---------------------------------------------------------------------------
# guard_tool edge cases
# ---------------------------------------------------------------------------


def test_keyboard_interrupt_passes_through_without_an_event(log_file):
    @guard_tool
    def body():
        call = ToolCall("dummy", {})  # noqa: F841
        raise KeyboardInterrupt

    before = helpers._current_call.get()
    with pytest.raises(KeyboardInterrupt):
        body()
    assert _events(log_file) == []
    assert helpers._current_call.get() is before


def test_exception_before_the_toolcall_emits_nothing(log_file):
    @guard_tool
    def body():
        raise ValueError("before any ToolCall")

    with pytest.raises(ValueError):
        body()
    assert _events(log_file) == []


def test_guard_keeps_name_doc_and_signature():
    import inspect

    from rag_mcp.tools import documents

    fn = documents.get_document
    assert fn.__name__ == "get_document"
    assert fn.__doc__ and "Retrieve all indexed chunks" in fn.__doc__
    assert list(inspect.signature(fn).parameters) == ["file_path", "project"]


# ---------------------------------------------------------------------------
# stderr switch and traceback size
# ---------------------------------------------------------------------------


def test_stderr_off_silences_the_traceback_but_not_the_event(ctx, log_file, monkeypatch, capsys):
    monkeypatch.setenv(observability.ENV_STDERR, "0")
    ctx.store.list_collections.side_effect = RuntimeError("x")
    with pytest.raises(RuntimeError):
        search._search_docs_sync("q")
    assert capsys.readouterr().err == ""
    assert _events(log_file)[0]["error_type"] == "RuntimeError"


def test_traceback_keeps_the_tail_within_the_limit(capsys):
    try:
        raise RuntimeError("x" * 10_000 + " END-OF-MESSAGE")
    except RuntimeError as exc:
        observability.write_traceback("t", exc)
    err = capsys.readouterr().err
    header, _, body = err.partition("\n")
    assert header == "[observability] traceback of the unhandled exception in t:"
    assert body.startswith("...\n")
    assert len(body) <= observability.MAX_TRACEBACK_CHARS + len("...\n") + 1
    assert body.rstrip("\n").endswith("END-OF-MESSAGE")


def test_event_error_text_is_truncated(ctx, log_file):
    ctx.store.list_collections.side_effect = RuntimeError("y" * 2000)
    with pytest.raises(RuntimeError):
        search._search_docs_sync("q")
    error = _events(log_file)[0]["error"]
    assert error.startswith("RuntimeError: yyy")
    assert len(error) == observability.MAX_ERROR_CHARS + len("...")


# ---------------------------------------------------------------------------
# Replay and report
# ---------------------------------------------------------------------------


def test_replay_counts_unhandled_and_skips_a_wrong_typed_error_type(tmp_path):
    path = tmp_path / "events.jsonl"
    lines = [
        {"event": "tool_call", "tool": "a", "duration_ms": 1.0, "result_count": 0, "outcome": "error",
         "error": "RuntimeError: x", "error_type": "RuntimeError"},
        {"event": "tool_call", "tool": "a", "duration_ms": 1.0, "result_count": 0, "outcome": "error",
         "error": "Error: handled"},
        # Older record: no outcome, no error_type.
        {"event": "tool_call", "tool": "a", "duration_ms": 1.0, "result_count": 2},
        {"event": "tool_call", "tool": "a", "duration_ms": 1.0, "result_count": 0, "outcome": "error",
         "error_type": 42},
    ]
    path.write_text("\n".join(json.dumps(r) for r in lines) + "\n", encoding="utf-8")
    snap = observability.aggregate_events_from_log(path)
    assert snap["file"]["lines_parsed"] == 3 and snap["file"]["lines_skipped"] == 1
    a = snap["tool_calls"]["by_tool"]["a"]
    assert (a["count"], a["error_calls"], a["unhandled_calls"]) == (3, 2, 1)
    assert snap["tool_calls"]["unhandled"] == 1


def test_text_report_mentions_unhandled_only_when_there_are_some():
    observability.log_tool_call_event("a", {}, None, 0, "error", "Error: x", duration_ms=1.0)
    text = observability.format_metrics_text(observability.get_metrics_snapshot())
    assert "Tool calls: 1 (1 error)" in text
    observability.log_tool_call_event(
        "a", {}, None, 0, "error", "RuntimeError: y", duration_ms=1.0, error_type="RuntimeError"
    )
    text = observability.format_metrics_text(observability.get_metrics_snapshot())
    assert "Tool calls: 2 (2 errors, 1 unhandled)" in text


def test_error_type_is_ignored_on_an_ok_event(log_file):
    observability.log_tool_call_event("a", {}, None, 3, "ok", duration_ms=1.0, error_type="RuntimeError")
    (event,) = _events(log_file)
    assert event["outcome"] == "ok" and "error_type" not in event and event["level"] == "INFO"


# ---------------------------------------------------------------------------
# Static checks: every ToolCall body is guarded, FastMCP sees the same tools
# ---------------------------------------------------------------------------


def _toolcall_bodies() -> dict[tuple[str, str], ast.FunctionDef]:
    out = {}
    for mod in _MODULES:
        tree = ast.parse((_TOOLS_DIR / f"{mod}.py").read_text(encoding="utf-8"))
        for node in tree.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and any(
                isinstance(n, ast.Call) and getattr(n.func, "id", None) == "ToolCall" for n in ast.walk(node)
            ):
                out[(mod, node.name)] = node
    return out


def test_every_function_that_creates_a_toolcall_is_guarded():
    bodies = _toolcall_bodies()
    # 4 in search (incl. _search_docs_sync), 5 documents, 7 management, 2 logs.
    assert len(bodies) == 18, sorted(bodies)
    unguarded = [
        f"{mod}.{name}"
        for (mod, name), node in bodies.items()
        if not any(getattr(d, "id", None) == "guard_tool" for d in node.decorator_list)
    ]
    assert not unguarded, unguarded


def test_fastmcp_schema_is_the_same_for_guarded_tools():
    from mcp.server.fastmcp import FastMCP

    from rag_mcp.tools import register_all_tools

    mcp = FastMCP("guarded")
    register_all_tools(mcp, MagicMock())
    wrapped = [t for t in mcp._tool_manager._tools.values() if hasattr(t.fn, "__wrapped__")]
    assert len(wrapped) == 9, sorted(t.name for t in wrapped)  # the sync tools registered directly
    for tool in wrapped:
        plain = FastMCP("plain")
        plain.tool()(tool.fn.__wrapped__)
        (expected,) = plain._tool_manager._tools.values()
        assert tool.name == expected.name
        assert tool.description == expected.description
        assert tool.parameters == expected.parameters, tool.name


async def test_exception_through_fastmcp_is_logged(log_file):
    """End to end: FastMCP calls a guarded sync tool whose store raises."""
    from mcp.server.fastmcp import FastMCP

    from rag_mcp.tools import register_all_tools

    ctx = MagicMock()
    ctx.store.list_collections.side_effect = RuntimeError("store broken")
    mcp = FastMCP("e2e")
    register_all_tools(mcp, ctx)
    with pytest.raises(Exception, match="store broken"):
        await mcp.call_tool("list_projects", {})
    (event,) = _events(log_file)
    assert (event["tool"], event["error_type"], event["level"]) == ("list_projects", "RuntimeError", "ERROR")
