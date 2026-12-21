"""Spec docker-deploy-hardening, task 6.8: one test per response composition
rule of Requirement 3 (the search mismatch report), against a real store.

The report reaches the client through plan P0-3: the collection's line under
``Collections skipped because the search failed:``, or after
``Error: <tool> failed for all collections.`` when nothing else answered.
"""

import pytest

from conftest import CONFIGURED, DIM, MODEL, OTHER_MODEL
from rag_mcp.collection_stamp import CollectionStamp
from rag_mcp.tools import documents, logs, search
from rag_mcp.tools.search_diagnostics import PARTIAL_HEADER

REPORT = (
    "rag_old: Collection 'rag_old' was indexed with embedding model 'BAAI/bge-small-en-v1.5' "
    f"(dimension {DIM}), but the configured model is '{MODEL}' (dimension {DIM}). It was left "
    "out of this search. To rebuild it with the configured model, run: "
    "rag-mcp index --reset --project old"
)


def _search_tools():
    """Every embedding query tool of R3.1, as ``name -> call(project)``."""
    return {
        "search_docs": lambda p: search._search_docs_sync("text", project=p),
        "search_specs": lambda p: search._search_docs_sync(
            "text", project=p, file_type="documentation", client_tool="search_specs"
        ),
        "search_code": lambda p: search._search_code_sync("text", project=p),
        "find_function": lambda p: search._find_function_sync("nomatch_xyz", project=p),
        "search_logs": lambda p: logs._search_logs_sync(query="text", project=p),
        "compare_projects": lambda p: documents._compare_projects_sync("text", p or "old", "new"),
    }


# R3.1 ---------------------------------------------------------------------


@pytest.mark.parametrize("tool", list(_search_tools()))
def test_r3_1_every_embedding_query_tool_includes_the_mismatch_report(env, tool):
    """The report names the project (in the reset command), the stamped model
    id and dimension, the configured model id and dimension, and the reset
    command. Both dimensions appear even when only the model id differs."""
    env.add("old", stamp=OTHER_MODEL, file_type="source")
    env.add("new", file_type="source")
    text = _search_tools()[tool]("old")
    assert REPORT in text.splitlines(), text


def test_r3_1_a_dimension_only_difference_names_both_models_and_dimensions(env):
    env.add("old", stamp=CollectionStamp(MODEL, 8, ""), dim=8)
    text = search._search_docs_sync("text", project="old")
    assert text.splitlines()[1] == (
        f"rag_old: Collection 'rag_old' was indexed with embedding model '{MODEL}' (dimension 8), "
        f"but the configured model is '{MODEL}' (dimension {DIM}). It was left out of this search. "
        "To rebuild it with the configured model, run: rag-mcp index --reset --project old"
    )


# R3.2 ---------------------------------------------------------------------


def test_r3_2_results_from_matching_collections_plus_one_report_per_mismatch(env):
    env.add("new", docs=[("new.md", "text of new")])
    env.add("old", stamp=OTHER_MODEL, docs=[("old.md", "text of old")])
    env.add("older", stamp=CollectionStamp("x/model", 16, ""), dim=16, docs=[("older.md", "text of older")])
    text = search._search_docs_sync("text")
    assert "File: new.md" in text
    assert "old.md" not in text.split(PARTIAL_HEADER)[0]
    block = sorted(text.split("\n\n" + PARTIAL_HEADER + "\n")[1].splitlines())
    assert block[0] == REPORT
    assert block[1].startswith("rag_older: Collection 'rag_older' was indexed with embedding model 'x/model' (dimension 16)")
    assert len(block) == 2


# R3.3 and R3.4 ------------------------------------------------------------


def test_r3_3_every_collection_mismatched_is_an_all_failed_error(env):
    env.add("old", stamp=OTHER_MODEL)
    env.add("other", stamp=OTHER_MODEL)
    text = search._search_docs_sync("text")
    lines = text.splitlines()
    assert lines[0] == "Error: search_docs failed for all collections."
    reports = sorted(lines[1:])  # the collection listing has no fixed order
    assert reports[0] == REPORT
    assert reports[1].startswith("rag_other: Collection 'rag_other' was indexed with embedding model")
    assert len(reports) == 2
    assert "No results found" not in text


def test_r3_4_a_named_mismatched_project_reports_in_place_of_no_results(env):
    env.add("old", stamp=OTHER_MODEL)
    env.add("new")
    text = search._search_docs_sync("text", project="old")
    assert text == "Error: search_docs failed for all collections.\n" + REPORT
    (call,) = [e for e in env.event_list("tool_call") if e["tool"] == "search_docs"]
    assert call["outcome"] == "error"


# R3.5 ---------------------------------------------------------------------


def test_r3_5_no_query_embedding_and_no_document_from_a_mismatched_collection(env, queried):
    env.add("new", docs=[("new.md", "text of new")])
    env.add("old", stamp=OTHER_MODEL, docs=[("old.md", "text of old")])
    text = search._search_docs_sync("text", top_k=20)
    assert queried == ["rag_new"]
    assert "File: old.md" not in text and "text of old" not in text


# R3.6 ---------------------------------------------------------------------


def test_r3_6_an_unstamped_collection_is_queried_with_no_report(env, queried):
    env.add("legacy", stamp=None, docs=[("legacy.md", "text of legacy")])
    text = search._search_docs_sync("text")
    assert queried == ["rag_legacy"]
    assert "File: legacy.md" in text
    assert PARTIAL_HEADER not in text and "Error" not in text


# R3.7 ---------------------------------------------------------------------


@pytest.mark.parametrize(
    "run",
    [
        lambda: search._search_code_sync("text"),
        lambda: search._find_function_sync("nomatch_xyz"),
        lambda: documents._compare_projects_sync("text", "old", "old"),
    ],
    ids=["search_code", "find_function", "compare_projects"],
)
def test_r3_7_nested_searches_report_a_collection_once(env, run):
    env.add("old", stamp=OTHER_MODEL, file_type="source")
    env.add("new", file_type="source")
    text = run()
    assert text.count("rag_old: Collection 'rag_old' was indexed") == 1, text
    degraded = [e for e in env.event_list("search_degraded") if e["stage"] == "stamp"]
    assert len(degraded) == 1 and degraded[0]["collection"] == "rag_old"
    assert degraded[0]["reason"] == "model_id_mismatch"
    assert degraded[0]["error_type"] == "StampMismatchError"


# R3.8 ---------------------------------------------------------------------


def test_r3_8_text_and_metadata_matches_run_whatever_the_stamp_says(env):
    env.add(
        "old",
        stamp=OTHER_MODEL,
        file_type="source",
        docs=[("dispense.c", "void CmdDispense(void) { int g_counter = 0x88a153; }")],
    )
    # find_function: the vector part reports the mismatch, the exact-name
    # match still lists the file (the collection answered one operation).
    found = search._find_function_sync("CmdDispense")
    assert "=== Files containing 'CmdDispense' ===" in found and "dispense.c" in found
    assert found.count("rag_old: Collection 'rag_old' was indexed") == 1
    # The pure text-match tools carry no mismatch report.
    hex_text = search.search_hex_pattern("88a153")
    var_text = search.find_variable("g_counter")
    for text in (hex_text, var_text):
        assert "dispense.c" in text, text
        assert "was indexed with embedding model" not in text


def test_r3_8_search_logs_without_a_query_ignores_the_stamp(env):
    env.add("old", stamp=OTHER_MODEL, file_type="log", docs=[("app.log", "12:00:00 ERROR boom")])
    text = logs._search_logs_sync(project="old")
    assert "app.log" in text
    assert "was indexed with embedding model" not in text


# R3.9 ---------------------------------------------------------------------


def test_r3_9_a_query_instruction_difference_is_queried_and_warned_once(env, capsys, queried):
    env.add("qi", stamp=CollectionStamp(MODEL, DIM, "query: "), docs=[("qi.md", "text of qi")])
    for _ in range(2):
        text = search._search_docs_sync("text")
        assert "File: qi.md" in text and PARTIAL_HEADER not in text
    assert queried == ["rag_qi", "rag_qi"]
    warnings = [line for line in capsys.readouterr().err.splitlines() if line.startswith("[stamp] warning: ")]
    assert warnings == [
        "[stamp] warning: Collection 'rag_qi' was indexed with query instruction 'query: ', but "
        "the configured query instruction is ''. Searches use the configured one. No reindex is needed."
    ]
    assert CONFIGURED.query_instruction == ""
