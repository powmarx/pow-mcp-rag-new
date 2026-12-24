"""Search failures are visible to the client (plan item P0-3(b), contract change).

  1. every targeted collection failed -> ``outcome="error"`` and
     ``Error: <tool> failed for all collections.`` + one line per collection
  2. ``ChromaStore.get_collection`` / ``delete_collection`` only treat
     ``NotFoundError`` as "does not exist"; other errors propagate
  3. nested tools read the structured result: no repeated error texts, no
     ``"No results"`` substring test
  4. partial failure -> ``ok`` + the answer + one line per failed collection
     (the reranker never adds a line)
  5. ``list_projects`` lists the collections that work
"""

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
from rag_mcp.chroma_store import ChromaStore
from rag_mcp.tools import documents, logs, management, search
from rag_mcp.tools.search_diagnostics import PARTIAL_HEADER

from test_search_degraded import FakeCollection, _ctx  # noqa: E402  (same folder)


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


def _calls(path: Path) -> list[dict]:
    if not path.exists():
        return []
    return [e for e in map(json.loads, path.read_text(encoding="utf-8").splitlines()) if e["event"] == "tool_call"]


@pytest.fixture
def use_ctx(monkeypatch):
    def apply(ctx):
        for mod in (search, documents, logs, management):
            monkeypatch.setattr(mod, "_ctx", ctx)
        return ctx
    return apply


def _skipped(*lines: str) -> str:
    return "\n\n" + PARTIAL_HEADER + "\n" + "\n".join(lines)


# ---------------------------------------------------------------------------
# 1. Every target failed
# ---------------------------------------------------------------------------


def test_search_docs_all_collections_failing_is_an_error(use_ctx, log_file):
    use_ctx(_ctx([FakeCollection("rag_a", query_exc=RuntimeError("x")),
                  FakeCollection("rag_b", query_exc=RuntimeError("y"))]))
    out = search._search_docs_sync("alpha")
    assert out == "Error: search_docs failed for all collections.\nrag_a: RuntimeError: x\nrag_b: RuntimeError: y"
    (call,) = _calls(log_file)
    assert call["outcome"] == "error" and "error_type" not in call


def test_listed_but_none_opened_is_an_error_and_an_empty_listing_is_unchanged(use_ctx):
    use_ctx(_ctx([FakeCollection("rag_a")], open_fails={"rag_a"}))
    assert search._search_docs_sync("alpha") == (
        "Error: search_docs failed for all collections.\nrag_a: RuntimeError: cannot open rag_a"
    )
    use_ctx(_ctx([]))
    assert search._search_docs_sync("alpha") == "No indexed collections found. Run `rag-mcp index` first."


def test_named_project_with_a_failing_store_is_not_reported_as_not_found(use_ctx):
    ctx = use_ctx(_ctx([]))
    ctx.store.get_collection.side_effect = RuntimeError("database is locked")
    out = search._search_docs_sync("alpha", project="a")
    assert out == "Error: search_docs failed for all collections.\nrag_a: RuntimeError: database is locked"
    assert "not found" not in out


def test_search_specs_uses_its_own_name_and_logs_as_search_docs(use_ctx, log_file):
    use_ctx(_ctx([FakeCollection("rag_a", query_exc=RuntimeError("x"))]))
    out = search._search_docs_sync("alpha", file_type="documentation", client_tool="search_specs")
    assert out.startswith("Error: search_specs failed for all collections.")
    assert [c["tool"] for c in _calls(log_file)] == ["search_docs"]


def test_dimension_mismatch_line_uses_the_classifier_wording(use_ctx):
    dim = InvalidArgumentError("Collection expecting embedding with dimension of 384, got 1024")
    use_ctx(_ctx([FakeCollection("rag_legacy", query_exc=dim)]))
    out = search._search_docs_sync("alpha")
    assert out.splitlines()[1] == (
        "rag_legacy: the collection stores 384-dimension vectors but the configured embedding model "
        "produces 1024-dimension vectors. Re-index it with `rag-mcp index --reset --project legacy`"
    )


def test_a_long_error_line_is_cut_to_500_characters(use_ctx):
    use_ctx(_ctx([FakeCollection("rag_a", query_exc=RuntimeError("z" * 2000))]))
    line = search._search_docs_sync("alpha").splitlines()[1]
    assert line == "rag_a: " + ("RuntimeError: " + "z" * 2000)[:observability.MAX_ERROR_CHARS] + "..."


def test_text_tools_all_failing_are_errors(use_ctx):
    use_ctx(_ctx([FakeCollection("rag_a", get_exc=RuntimeError("g"))]))
    assert search.search_hex_pattern("88a1") == "Error: search_hex_pattern failed for all collections.\nrag_a: RuntimeError: g"
    assert search.find_variable("X") == "Error: find_variable failed for all collections.\nrag_a: RuntimeError: g"


def test_search_logs_open_failures_join_the_all_failed_answer(use_ctx):
    use_ctx(_ctx([FakeCollection("rag_a", get_exc=RuntimeError("g")), FakeCollection("rag_b")], open_fails={"rag_b"}))
    out = logs._search_logs_sync(severity="ERROR")
    assert out == ("Error: search_logs failed for all collections.\n"
                   "rag_b: RuntimeError: cannot open rag_b\nrag_a: RuntimeError: g")


# ---------------------------------------------------------------------------
# 2. ChromaStore narrowing
# ---------------------------------------------------------------------------


def _store(client) -> ChromaStore:
    store = ChromaStore(SimpleNamespace(collection_prefix="rag", mode="local", path="", url=""))
    store.client = client
    return store


def test_get_collection_returns_none_only_for_not_found():
    client = MagicMock()
    client.get_collection.side_effect = NotFoundError("Collection [rag_a] does not exist")
    assert _store(client).get_collection("a") is None
    client.get_collection.side_effect = RuntimeError("locked")
    with pytest.raises(RuntimeError, match="locked"):
        _store(client).get_collection("a")


def test_delete_collection_tolerates_only_not_found():
    client = MagicMock()
    client.delete_collection.side_effect = NotFoundError("Collection [rag_a] does not exist")
    _store(client).delete_collection("a")
    client.delete_collection.side_effect = RuntimeError("locked")
    with pytest.raises(RuntimeError, match="locked"):
        _store(client).delete_collection("a")


def _mgmt_ctx(delete_exc):
    ctx = MagicMock()
    ctx.config.projects = [SimpleNamespace(name="p", removed=False, description="")]
    col = MagicMock()
    col.count.return_value = 7
    ctx.store.get_collection.return_value = col
    ctx.store.delete_collection.side_effect = delete_exc
    # ConfigLoader.update applies the change to the config in memory.
    ctx.loader.update.side_effect = lambda change, into=None: change(ctx.config)
    return ctx


def test_clear_project_index_reports_a_failed_delete(use_ctx):
    use_ctx(_mgmt_ctx(RuntimeError("locked")))
    assert management.clear_project_index("p") == "Error deleting collection: locked"


def test_remove_project_keeps_the_index(use_ctx, capsys):
    """Removing never deletes the index (config_loader.project_state), so a
    store that cannot delete does not matter."""
    ctx = use_ctx(_mgmt_ctx(RuntimeError("locked")))
    out = management.remove_project("p")
    assert out.startswith("Project 'p' removed from the RAG MCP server.\n  Index kept: 7 chunks")
    assert ctx.config.projects[0].removed is True
    ctx.store.delete_collection.assert_not_called()
    assert "[remove_project]" not in capsys.readouterr().err


# ---------------------------------------------------------------------------
# 3. Nested tools
# ---------------------------------------------------------------------------


def test_search_code_with_an_empty_query_answers_once(use_ctx):
    use_ctx(_ctx([FakeCollection("rag_a", ["x"])]))
    assert search._search_code_sync("") == "Error: query must not be empty."


def test_search_code_all_failing_is_one_error(use_ctx):
    use_ctx(_ctx([FakeCollection("rag_a", query_exc=RuntimeError("x"))]))
    assert search._search_code_sync("alpha") == "Error: search_code failed for all collections.\nrag_a: RuntimeError: x"


def test_search_code_keeps_a_result_that_contains_no_results(use_ctx):
    # A chunk that itself says "No results" used to make its half disappear.
    use_ctx(_ctx([FakeCollection("rag_a", ["alpha: No results here, see below"])]))
    out = search._search_code_sync("alpha")
    assert "No results here, see below" in out
    assert out.count("Found 1 results") == 2  # header and source halves both kept


def test_search_code_lists_skipped_collections_once(use_ctx):
    use_ctx(_ctx([FakeCollection("rag_a", ["alpha"]), FakeCollection("rag_b", query_exc=RuntimeError("x"))]))
    out = search._search_code_sync("alpha")
    assert out.count(PARTIAL_HEADER) == 1
    assert out.endswith(_skipped("rag_b: RuntimeError: x"))


def test_find_function_vector_fails_but_text_get_succeeds(use_ctx, log_file):
    use_ctx(_ctx([FakeCollection("rag_a", ["Foo here"], query_exc=RuntimeError("q"))]))
    out = search._find_function_sync("Foo")
    assert "=== Files containing 'Foo' ===" in out
    assert out.endswith(_skipped("rag_a: RuntimeError: q"))
    find = [c for c in _calls(log_file) if c["tool"] == "find_function"][0]
    assert find["outcome"] == "ok" and find["degraded"] is True


def test_compare_projects_shows_the_failed_side_and_keeps_both_headers(use_ctx, log_file):
    use_ctx(_ctx([FakeCollection("rag_a", query_exc=RuntimeError("x")), FakeCollection("rag_b", ["alpha"])]))
    out = documents._compare_projects_sync("alpha", "a", "b")
    assert "PROJECT A: a" in out and "PROJECT B: b" in out
    assert "Error: the search failed.\nrag_a: RuntimeError: x" in out
    assert "failed for all collections" not in out
    compare = [c for c in _calls(log_file) if c["tool"] == "compare_projects"][0]
    assert compare["outcome"] == "ok" and compare["result_count"] == 0


def test_compare_projects_both_sides_failing_is_an_error(use_ctx):
    use_ctx(_ctx([FakeCollection("rag_a", query_exc=RuntimeError("x")), FakeCollection("rag_b", query_exc=RuntimeError("y"))]))
    assert documents._compare_projects_sync("alpha", "a", "b") == (
        "Error: compare_projects failed for all collections.\nrag_a: RuntimeError: x\nrag_b: RuntimeError: y"
    )


def test_compare_projects_with_a_missing_project_is_unchanged(use_ctx):
    use_ctx(_ctx([FakeCollection("rag_a", ["alpha"])]))
    out = documents._compare_projects_sync("alpha", "a", "nope")
    assert "PROJECT B: nope" in out and "Error: Project 'nope' not found" in out


# ---------------------------------------------------------------------------
# 4. Partial failure
# ---------------------------------------------------------------------------


def test_partial_failure_with_no_hits_keeps_the_no_results_text(use_ctx, log_file):
    use_ctx(_ctx([FakeCollection("rag_a", []), FakeCollection("rag_b", query_exc=RuntimeError("x"))]))
    out = search._search_docs_sync("alpha")
    assert out == "No results found for query: 'alpha'" + _skipped("rag_b: RuntimeError: x")
    (call,) = _calls(log_file)
    assert call["outcome"] == "ok" and call["degraded"] is True


def test_rerank_failure_adds_no_line(use_ctx):
    cols = [FakeCollection("rag_a", ["alpha one", "alpha two"])]
    ctx = use_ctx(_ctx(cols))
    ctx.config.reranker.enabled = True
    ctx.config.reranker.overfetch_factor = 2
    ctx.reranker = MagicMock()
    ctx.reranker.rerank.side_effect = RuntimeError("reranker down")
    out = search._search_docs_sync("alpha")
    assert PARTIAL_HEADER not in out


def test_text_tools_partial_failure_lists_the_failed_collection(use_ctx):
    use_ctx(_ctx([FakeCollection("rag_a", get_exc=RuntimeError("g")), FakeCollection("rag_b", ["88a153 MAX_RETRY"])]))
    assert search.search_hex_pattern("88a153").endswith(_skipped("rag_a: RuntimeError: g"))
    assert search.find_variable("MAX_RETRY").endswith(_skipped("rag_a: RuntimeError: g"))


def test_search_logs_partial_failure_lists_the_failed_collection(use_ctx):
    use_ctx(_ctx([FakeCollection("rag_a", get_exc=RuntimeError("g")), FakeCollection("rag_b", ["log line"])]))
    out = logs._search_logs_sync(severity="ERROR")
    assert out.startswith("Found 1 log result(s).")
    assert out.endswith(_skipped("rag_a: RuntimeError: g"))


# ---------------------------------------------------------------------------
# 5. list_projects
# ---------------------------------------------------------------------------


def _list_ctx(collections, open_fails=()):
    ctx = _ctx(collections, open_fails)
    for c in collections:
        c.count = MagicMock(return_value=len(c.docs))
    return ctx


def test_list_projects_lists_the_others_and_the_failed_one(use_ctx):
    use_ctx(_list_ctx([FakeCollection("rag_a", ["x", "y"]), FakeCollection("rag_b")], open_fails={"rag_b"}))
    out = documents.list_projects()
    assert "  - a\n" in out and "Indexed chunks: 2" in out
    assert out.endswith(_skipped("rag_b: RuntimeError: cannot open rag_b"))


def test_list_projects_all_failing_is_an_error(use_ctx):
    use_ctx(_list_ctx([FakeCollection("rag_a")], open_fails={"rag_a"}))
    assert documents.list_projects() == "Error: list_projects failed for all collections.\nrag_a: RuntimeError: cannot open rag_a"
