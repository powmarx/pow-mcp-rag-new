"""Spec docker-deploy-hardening, task 6.8: one test per criterion of
Requirement 5, against the texts and outcomes of plan P0-3(b). The events of
plan P0-3(a) have their own tests in ``tests/observability/``."""

import pytest
from chromadb.api.models.Collection import Collection
from chromadb.errors import InvalidArgumentError, NotFoundError

from conftest import OTHER_MODEL
from rag_mcp import observability
from rag_mcp.tools import documents, logs, search
from rag_mcp.tools.search_diagnostics import PARTIAL_HEADER


@pytest.fixture
def failing(monkeypatch):
    """``failing({"rag_a": exc})`` makes every query and get of those
    collections raise ``exc``. Other collections answer normally."""
    def apply(errors: dict[str, BaseException], operations=("query", "get")):
        for op in operations:
            original = getattr(Collection, op)

            def wrapper(self, *args, _original=original, **kwargs):
                if self.name in errors:
                    raise errors[self.name]
                return _original(self, *args, **kwargs)

            monkeypatch.setattr(Collection, op, wrapper)
    return apply


def _tool_calls(env, tool):
    return [e for e in env.event_list("tool_call") if e["tool"] == tool]


def test_r5_1_one_line_per_collection_cut_to_500_characters(env, failing):
    env.add("a", file_type="source")
    failing({"rag_a": RuntimeError("z" * 2000)})
    # search_code runs two queries on the collection: still one line.
    text = search._search_code_sync("text")
    lines = text.splitlines()
    assert lines[0] == "Error: search_code failed for all collections."
    assert lines[1:] == ["rag_a: " + "RuntimeError: " + "z" * (500 - len("RuntimeError: ")) + "..."]


def test_r5_2_partial_failure_is_ok_with_the_lines_appended(env, failing):
    env.add("good", docs=[("good.md", "text of good")])
    env.add("bad")
    failing({"rag_bad": RuntimeError("database is locked")})
    text = search._search_docs_sync("text")
    assert "File: good.md" in text
    assert text.endswith("\n\n" + PARTIAL_HEADER + "\nrag_bad: RuntimeError: database is locked")
    (call,) = _tool_calls(env, "search_docs")
    assert call["outcome"] == "ok" and call.get("degraded") is True


def test_r5_2_partial_failure_with_no_match_keeps_the_no_match_text(env, failing):
    env.add("good", docs=[("good.md", "text of good")])
    env.add("bad")
    failing({"rag_bad": RuntimeError("database is locked")})
    text = search._search_docs_sync("text", file_type="header")
    assert text == (
        "No results found for query: 'text'\n\n" + PARTIAL_HEADER + "\nrag_bad: RuntimeError: database is locked"
    )


def test_r5_3_no_match_and_no_failure_is_the_plain_no_match_text(env):
    env.add("good", docs=[("good.md", "text of good")])
    text = search._search_docs_sync("text", file_type="header")
    assert text == "No results found for query: 'text'"
    (call,) = _tool_calls(env, "search_docs")
    assert call["outcome"] == "ok" and "degraded" not in call


def test_r5_4_every_target_failed_is_an_error(env, failing):
    env.add("a")
    env.add("b")
    failing({"rag_a": RuntimeError("x"), "rag_b": RuntimeError("y")})
    text = search._search_docs_sync("text")
    lines = text.splitlines()
    assert lines[0] == "Error: search_docs failed for all collections."
    assert sorted(lines[1:]) == ["rag_a: RuntimeError: x", "rag_b: RuntimeError: y"]
    (call,) = _tool_calls(env, "search_docs")
    assert call["outcome"] == "error"


def test_r5_4_a_single_named_project_that_failed_is_an_error(env, failing):
    env.add("a")
    failing({"rag_a": RuntimeError("x")})
    assert search._search_docs_sync("text", project="a") == (
        "Error: search_docs failed for all collections.\nrag_a: RuntimeError: x"
    )


def test_r5_4_empty_listing_and_missing_project_keep_their_texts(env):
    assert search._search_docs_sync("text") == "No indexed collections found. Run 'python indexer.py' first."
    assert search._search_docs_sync("text", project="nope").startswith("Error: Project 'nope' not found")


class _FailingReranker:
    model = object()

    def rerank(self, query, docs):
        raise RuntimeError("r" * 900)


def _enable_failing_reranker(env, monkeypatch):
    monkeypatch.setattr(env.config.reranker, "enabled", True)
    env.ctx.reranker = _FailingReranker()


def test_r5_5_a_failing_reranker_returns_the_vector_order(env, monkeypatch):
    env.add("good", docs=[("a.md", "text a"), ("b.md", "text b")])
    _enable_failing_reranker(env, monkeypatch)
    text = search._search_docs_sync("text")
    assert "File: a.md" in text and "File: b.md" in text
    assert PARTIAL_HEADER not in text


def test_r5_5_a_failing_reranker_with_zero_matches_is_the_no_match_text(env, monkeypatch):
    env.add("good")
    _enable_failing_reranker(env, monkeypatch)
    assert search._search_docs_sync("text", file_type="header") == "No results found for query: 'text'"


def test_r5_6_a_reranker_failure_adds_no_line_and_one_rerank_event(env, monkeypatch, capsys):
    env.add("good", docs=[("a.md", "text a")])
    _enable_failing_reranker(env, monkeypatch)
    text = search._search_docs_sync("text")
    assert PARTIAL_HEADER not in text and "rag_good:" not in text
    (event,) = env.event_list("search_degraded")
    assert event["stage"] == "rerank" and event["collection"] == ""
    assert len(event["error"]) == observability.MAX_ERROR_CHARS + len("...")
    assert "[search] Reranking failed, using vector-search order: " in capsys.readouterr().err


_ALL_FAILED_TOOLS = {
    "search_docs": lambda: search._search_docs_sync("text"),
    "search_specs": lambda: search._search_docs_sync("text", file_type="documentation", client_tool="search_specs"),
    "search_code": lambda: search._search_code_sync("text"),
    "find_function": lambda: search._find_function_sync("Fn"),
    "search_hex_pattern": lambda: search.search_hex_pattern("88a1"),
    "find_variable": lambda: search.find_variable("g_var"),
    "search_logs": lambda: logs._search_logs_sync(query="text"),
    "compare_projects": lambda: documents._compare_projects_sync("text", "a", "b"),
}


@pytest.mark.parametrize("tool", list(_ALL_FAILED_TOOLS))
def test_r5_8_every_covered_tool_reports_all_failed_collections(env, failing, tool):
    env.add("a", file_type="source")
    env.add("b", file_type="source")
    failing({"rag_a": RuntimeError("x"), "rag_b": RuntimeError("y")})
    lines = _ALL_FAILED_TOOLS[tool]().splitlines()
    assert lines[0] == f"Error: {tool} failed for all collections."
    assert sorted(lines[1:]) == ["rag_a: RuntimeError: x", "rag_b: RuntimeError: y"]


def test_r5_8_list_projects_lists_the_collections_that_work(env, monkeypatch):
    env.add("a")
    env.add("b")
    original = env.store.client.get_collection

    def get_collection(name, *args, **kwargs):
        if name == "rag_b":
            raise RuntimeError("cannot open rag_b")
        return original(name, *args, **kwargs)

    monkeypatch.setattr(env.store.client, "get_collection", get_collection)
    text = documents.list_projects()
    assert "rag_b: RuntimeError: cannot open rag_b" in text
    assert "a" in text.split(PARTIAL_HEADER)[0]


@pytest.mark.parametrize(
    "error, line",
    [
        (
            InvalidArgumentError("Collection expecting embedding with dimension of 384, got 4"),
            "rag_a: the collection stores 384-dimension vectors but the configured embedding model "
            "produces 4-dimension vectors. Re-index it with `rag-mcp index --reset --project a`",
        ),
        (NotFoundError("Collection rag_a does not exist"), "rag_a: collection removed during the query"),
    ],
    ids=["dimension_rejection", "collection_removed"],
)
def test_r5_9_dimension_rejection_and_removed_collection_wording(env, failing, error, line):
    env.add("a")
    failing({"rag_a": error}, operations=("query",))
    assert search._search_docs_sync("text").splitlines()[1] == line


def test_r5_9_stamp_rejection_wording_is_the_mismatch_report(env):
    env.add("a", stamp=OTHER_MODEL)
    assert search._search_docs_sync("text").splitlines()[1].startswith(
        "rag_a: Collection 'rag_a' was indexed with embedding model 'BAAI/bge-small-en-v1.5'"
    )


def test_r5_10_a_collection_that_answered_one_operation_counts_as_searched(env, failing):
    env.add("a", file_type="source", docs=[("fn.c", "void Fn(void) {}")])
    failing({"rag_a": RuntimeError("vector index broken")}, operations=("query",))
    text = search._find_function_sync("Fn")
    assert "=== Files containing 'Fn' ===" in text and "fn.c" in text
    assert text.endswith("\n\n" + PARTIAL_HEADER + "\nrag_a: RuntimeError: vector index broken")
    (call,) = _tool_calls(env, "find_function")
    assert call["outcome"] == "ok"
