"""Swallowed search failures are recorded (plan item P0-3(a)).

The search tools keep going when one collection fails and answer with the
others. Each swallowed failure is now recorded by the invocation's
``SearchDiagnostics`` collector:

  * one ``search_degraded`` event (level WARNING) per ``(stage, collection)``
  * the ``tool_call`` of the answer carries ``degraded: true``, counted in
    ``degraded_calls``

What the client sees (all-failed errors, skipped-collection lines) is part (b),
tested in ``test_search_errors_visible.py``.
"""

import ast
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from chromadb.errors import InvalidArgumentError, NotFoundError

_SRC_DIR = Path(__file__).parent.parent.parent / "src"
sys.path.insert(0, str(_SRC_DIR))

from rag_mcp import observability
from rag_mcp.tools import documents, logs, search
from rag_mcp.tools.search_diagnostics import STAGES, SearchDiagnostics, classify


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


def _events(path: Path, kind: str | None = None) -> list[dict]:
    if not path.exists():
        return []
    out = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]
    return [e for e in out if kind is None or e["event"] == kind]


class FakeCollection:
    """Enough of a ChromaDB collection for the search tools."""

    def __init__(self, name, docs=(), query_exc=None, get_exc=None):
        self.name = name
        self.docs = list(docs)
        self.query_exc = query_exc
        self.get_exc = get_exc

    def _metas(self, docs):
        return [{"file_path": f"{self.name}/{i}.md", "project": self.name, "file_type": "source",
                 "source_description": "", "breadcrumb": ""} for i, _ in enumerate(docs)]

    def query(self, query_embeddings, n_results, where=None, include=None):
        if self.query_exc:
            raise self.query_exc
        docs = self.docs[:n_results]
        return {"documents": [docs], "metadatas": [self._metas(docs)],
                "distances": [[0.1 * (i + 1) for i, _ in enumerate(docs)]]}

    def get(self, where_document=None, where=None, include=None, limit=None):
        if self.get_exc:
            raise self.get_exc
        docs = [d for d in self.docs if where_document is None or where_document["$contains"] in d]
        if limit:
            docs = docs[:limit]
        return {"ids": [f"{self.name}-{i}" for i, _ in enumerate(docs)], "documents": docs,
                "metadatas": self._metas(docs)}


def _ctx(collections, open_fails=()):
    """A ToolContext double over ``collections`` (ChromaDB names rag_<project>)."""
    by_name = {c.name: c for c in collections}

    def client_get(name):
        if name in open_fails:
            raise RuntimeError(f"cannot open {name}")
        return by_name[name]

    ctx = MagicMock()
    ctx.config.storage.collection_prefix = "rag"
    # Every collection belongs to a configured project (config_loader.project_state).
    ctx.config.projects = [
        SimpleNamespace(name=name[len("rag_"):], removed=False, description="", base_path="")
        for name in by_name
    ]
    ctx.config.reranker.enabled = False
    ctx.reranker = None
    ctx.reindex_in_progress.return_value = False
    ctx.embedding_gen.encode_query.return_value = [0.0, 0.0, 0.0]
    ctx.store.list_collections.return_value = [SimpleNamespace(name=n) for n in by_name]
    ctx.store.client.get_collection.side_effect = client_get
    ctx.store.get_collection.side_effect = lambda project: by_name.get(f"rag_{project}")
    return ctx


@pytest.fixture
def use_ctx(monkeypatch):
    def apply(ctx):
        for mod in (search, documents, logs):
            monkeypatch.setattr(mod, "_ctx", ctx)
        return ctx
    return apply


def _degraded(events: list[dict]) -> list[tuple]:
    return [(e["tool"], e["stage"], e["collection"], e["reason"]) for e in events]


# ---------------------------------------------------------------------------
# search_docs
# ---------------------------------------------------------------------------


def test_one_failing_collection_query_is_recorded_and_listed_after_the_answer(use_ctx, log_file):
    good = FakeCollection("rag_a", ["alpha one", "alpha two"])
    use_ctx(_ctx([good, FakeCollection("rag_b", [])]))
    baseline = search._search_docs_sync("alpha")

    observability.reset_counters()
    log_file.unlink()
    use_ctx(_ctx([good, FakeCollection("rag_b", query_exc=RuntimeError("boom"))]))
    out = search._search_docs_sync("alpha")

    # P0-3(b): the answer is the same, plus one line per skipped collection.
    assert out == baseline + "\n\nCollections skipped because the search failed:\nrag_b: RuntimeError: boom"
    (ev,) = _events(log_file, "search_degraded")
    assert _degraded([ev]) == [("search_docs", "collection_query", "rag_b", "other")]
    assert ev["level"] == "WARNING"
    assert ev["error_type"] == "RuntimeError" and ev["error"] == "RuntimeError: boom"
    (call,) = _events(log_file, "tool_call")
    assert call["outcome"] == "ok" and call["degraded"] is True and "(degraded)" in call["message"]
    snap = observability.get_metrics_snapshot()
    assert snap["tool_calls"]["by_tool"]["search_docs"]["degraded_calls"] == 1
    assert snap["tool_calls"]["degraded"] == 1
    assert snap["search_degraded"] == {"total": 1, "by_stage": {"collection_query": 1}, "by_reason": {"other": 1}}


def test_a_clean_search_is_not_degraded(use_ctx, log_file):
    use_ctx(_ctx([FakeCollection("rag_a", ["alpha"])]))
    search._search_docs_sync("alpha")
    (call,) = _events(log_file, "tool_call")
    assert "degraded" not in call
    assert _events(log_file, "search_degraded") == []


def test_a_collection_that_cannot_be_opened_is_recorded(use_ctx, log_file):
    use_ctx(_ctx([FakeCollection("rag_a", ["alpha"]), FakeCollection("rag_b", ["alpha"])], open_fails={"rag_b"}))
    search._search_docs_sync("alpha")
    assert _degraded(_events(log_file, "search_degraded")) == [("search_docs", "get_collection", "rag_b", "other")]


def test_rerank_failure_is_recorded_keeps_vector_order_and_the_stderr_line(use_ctx, log_file, capsys):
    cols = [FakeCollection("rag_a", ["alpha one", "alpha two", "alpha three"])]
    use_ctx(_ctx(cols))
    baseline = search._search_docs_sync("alpha", top_k=3)

    log_file.unlink()
    ctx = use_ctx(_ctx(cols))
    ctx.config.reranker.enabled = True
    ctx.config.reranker.overfetch_factor = 2
    ctx.reranker = MagicMock()
    ctx.reranker.rerank.side_effect = RuntimeError("reranker down")
    capsys.readouterr()
    out = search._search_docs_sync("alpha", top_k=3)

    assert out == baseline
    assert "[search] Reranking failed, using vector-search order: reranker down" in capsys.readouterr().err
    assert _degraded(_events(log_file, "search_degraded")) == [("search_docs", "rerank", "", "other")]


def test_event_error_is_truncated(use_ctx, log_file):
    use_ctx(_ctx([FakeCollection("rag_a", ["alpha"]), FakeCollection("rag_b", query_exc=RuntimeError("z" * 2000))]))
    search._search_docs_sync("alpha")
    (ev,) = _events(log_file, "search_degraded")
    assert len(ev["error"]) == observability.MAX_ERROR_CHARS + len("...")
    assert len(ev["message"]) <= observability.MAX_ERROR_CHARS + len("...")


# ---------------------------------------------------------------------------
# Classifier
# ---------------------------------------------------------------------------


def test_dimension_mismatch_and_bad_where_get_different_wordings(use_ctx, log_file):
    dim = InvalidArgumentError("Collection expecting embedding with dimension of 1024, got 384")
    where = InvalidArgumentError("Invalid where clause")
    assert classify(dim, "b")[0] == "dimension_mismatch"
    assert classify(where, "b") == ("other", "InvalidArgumentError: Invalid where clause")
    reason, wording = classify(dim, "b")
    assert "1024-dimension" in wording and "384-dimension" in wording
    assert "`rag-mcp index --reset --project b`" in wording

    use_ctx(_ctx([FakeCollection("rag_a", ["alpha"]), FakeCollection("rag_b", query_exc=dim)]))
    search._search_docs_sync("alpha")
    (ev,) = _events(log_file, "search_degraded")
    assert ev["reason"] == "dimension_mismatch"
    assert "--project b" in ev["message"]


def test_a_removed_collection_has_its_own_wording():
    assert classify(NotFoundError("Collection [x] does not exist")) == (
        "collection_removed", "collection removed during the query",
    )


def test_stages_are_documented():
    assert STAGES == ("get_collection", "collection_query", "get", "rerank", "stamp")


# ---------------------------------------------------------------------------
# Nested tools share one collector
# ---------------------------------------------------------------------------


def test_search_code_nested_calls_share_one_collector(use_ctx, log_file):
    use_ctx(_ctx([FakeCollection("rag_a", ["code alpha"]), FakeCollection("rag_b", query_exc=RuntimeError("x"))]))
    search._search_code_sync("alpha")
    # Two nested search_docs calls hit rag_b, one event.
    assert _degraded(_events(log_file, "search_degraded")) == [("search_docs", "collection_query", "rag_b", "other")]
    calls = _events(log_file, "tool_call")
    assert [c["tool"] for c in calls] == ["search_docs", "search_docs"]
    assert all(c["degraded"] is True for c in calls)


def test_find_function_records_vector_and_text_stages_separately(use_ctx, log_file):
    use_ctx(_ctx([FakeCollection("rag_a", ["Foo here"], query_exc=RuntimeError("q"), get_exc=RuntimeError("g"))]))
    out = search._find_function_sync("Foo")
    assert _degraded(_events(log_file, "search_degraded")) == [
        ("search_docs", "collection_query", "rag_a", "other"),
        ("find_function", "get", "rag_a", "other"),
    ]
    # P0-3(b): every operation on every collection failed. One line per
    # collection, from its first record.
    assert out == "Error: find_function failed for all collections.\nrag_a: RuntimeError: q"
    find = [c for c in _events(log_file, "tool_call") if c["tool"] == "find_function"][0]
    assert find["outcome"] == "error"


def test_find_function_with_an_unknown_project_answers_one_error(use_ctx, log_file):
    use_ctx(_ctx([FakeCollection("rag_a", ["Foo"])]))
    out = search._find_function_sync("Foo", "nope")
    # P0-3(b): the nested error is no longer embedded twice in an "ok" answer.
    assert out == "Error: Project 'nope' not found. Use list_projects() to see available projects."
    find = [c for c in _events(log_file, "tool_call") if c["tool"] == "find_function"][0]
    assert find["outcome"] == "error"


def test_compare_projects_shares_the_collector_and_is_degraded(use_ctx, log_file):
    use_ctx(_ctx([FakeCollection("rag_a", query_exc=RuntimeError("x")), FakeCollection("rag_b", ["alpha"])]))
    documents._compare_projects_sync("alpha", "a", "b")
    assert _degraded(_events(log_file, "search_degraded")) == [("search_docs", "collection_query", "rag_a", "other")]
    compare = [c for c in _events(log_file, "tool_call") if c["tool"] == "compare_projects"][0]
    assert compare["degraded"] is True and compare["result_count"] == 0


# ---------------------------------------------------------------------------
# Text tools and search_logs
# ---------------------------------------------------------------------------


def test_hex_pattern_records_one_event_for_all_failing_variants(use_ctx, log_file):
    use_ctx(_ctx([FakeCollection("rag_a", get_exc=RuntimeError("g")), FakeCollection("rag_b", ["code 88a153"])]))
    out = search.search_hex_pattern("88a153")
    assert out.startswith("Found 1 matches")
    assert _degraded(_events(log_file, "search_degraded")) == [("search_hex_pattern", "get", "rag_a", "other")]


def test_find_variable_records_a_failing_get(use_ctx, log_file):
    use_ctx(_ctx([FakeCollection("rag_a", get_exc=RuntimeError("g")), FakeCollection("rag_b", ["MAX_RETRY = 3"])]))
    out = search.find_variable("MAX_RETRY")
    assert "Found 'MAX_RETRY' in 1 file(s)" in out
    assert _degraded(_events(log_file, "search_degraded")) == [("find_variable", "get", "rag_a", "other")]


def test_search_logs_records_the_failed_collection_and_keeps_its_stderr_line(use_ctx, log_file, capsys):
    use_ctx(_ctx([FakeCollection("rag_a", get_exc=RuntimeError("g")), FakeCollection("rag_b", ["log line"])]))
    capsys.readouterr()
    out = logs._search_logs_sync(severity="ERROR")
    assert not out.startswith("Error")
    assert "[search_logs] Error querying collection a: g" in capsys.readouterr().err
    assert _degraded(_events(log_file, "search_degraded")) == [("search_logs", "get", "rag_a", "other")]


def test_search_logs_open_failure_is_recorded_but_not_added_to_errors(use_ctx, log_file):
    use_ctx(_ctx([FakeCollection("rag_a", ["x"]), FakeCollection("rag_b", ["x"])], open_fails={"rag_b"}))
    out = logs._search_logs_sync(severity="ERROR")
    assert not out.startswith("Error")
    assert _degraded(_events(log_file, "search_degraded")) == [("search_logs", "get_collection", "rag_b", "other")]


# ---------------------------------------------------------------------------
# Sinks, replay, report, static guard
# ---------------------------------------------------------------------------


def test_stderr_switch_silences_search_degraded(use_ctx, log_file, monkeypatch, capsys):
    monkeypatch.setenv(observability.ENV_STDERR, "0")
    use_ctx(_ctx([FakeCollection("rag_a", ["alpha"]), FakeCollection("rag_b", query_exc=RuntimeError("x"))]))
    search._search_docs_sync("alpha")
    assert '"search_degraded"' not in capsys.readouterr().err
    assert len(_events(log_file, "search_degraded")) == 1


def test_live_and_replayed_counters_agree(use_ctx, log_file):
    use_ctx(_ctx([FakeCollection("rag_a", ["Foo alpha"], get_exc=RuntimeError("g")),
                  FakeCollection("rag_b", query_exc=InvalidArgumentError("Collection expecting embedding with dimension of 3, got 2"))]))
    search._find_function_sync("Foo")
    search._search_docs_sync("alpha")
    live = observability.get_metrics_snapshot()
    replay = observability.aggregate_events_from_log(log_file)
    for section in ("tool_calls", "search_degraded"):
        assert live[section] == replay[section], section
    assert replay["file"]["lines_skipped"] == 0


def test_replay_skips_a_wrong_typed_degraded(tmp_path):
    path = tmp_path / "events.jsonl"
    path.write_text(
        json.dumps({"event": "tool_call", "tool": "a", "duration_ms": 1.0, "result_count": 1,
                    "outcome": "ok", "degraded": "yes"}) + "\n", encoding="utf-8")
    snap = observability.aggregate_events_from_log(path)
    assert snap["file"]["lines_skipped"] == 1 and snap["tool_calls"]["total"] == 0


def test_text_report_shows_search_degraded_only_when_there_are_events(use_ctx):
    text = observability.format_metrics_text(observability.get_metrics_snapshot())
    assert "Search degraded" not in text
    use_ctx(_ctx([FakeCollection("rag_a", ["alpha"]), FakeCollection("rag_b", query_exc=RuntimeError("x"))]))
    search._search_docs_sync("alpha")
    text = observability.format_metrics_text(observability.get_metrics_snapshot())
    assert "Search degraded: 1 event(s), 1 degraded call(s)" in text
    assert "by stage : collection_query=1" in text


def test_record_never_raises_and_is_idempotent(log_file):
    diag = SearchDiagnostics()
    diag.record("collection_query", "rag_a", RuntimeError("x"))
    diag.record("collection_query", "rag_a", RuntimeError("y"))
    diag.record("get", "rag_a", RuntimeError("z"))

    class Unprintable(Exception):
        def __str__(self):
            raise RuntimeError("no str")

    diag.record("get", "rag_b", Unprintable())
    assert [(r["stage"], r["collection"]) for r in diag.records] == [
        ("collection_query", "rag_a"), ("get", "rag_a"), ("get", "rag_b"),
    ]
    assert len(_events(log_file, "search_degraded")) == 3


def test_no_bare_swallow_is_left_in_the_search_tools():
    """Every ``except Exception`` in the search bodies names the exception, so it
    can be recorded. A bare ``except Exception:`` would reopen the gap."""
    offenders = []
    for mod, funcs in (("search", None), ("logs", {"_search_logs_sync"})):
        tree = ast.parse((_SRC_DIR / "rag_mcp" / "tools" / f"{mod}.py").read_text(encoding="utf-8"))
        for fn in tree.body:
            if not isinstance(fn, ast.FunctionDef) or (funcs and fn.name not in funcs):
                continue
            for node in ast.walk(fn):
                if isinstance(node, ast.ExceptHandler) and node.name is None:
                    offenders.append(f"{mod}.{fn.name}:{node.lineno}")
    assert not offenders, offenders
