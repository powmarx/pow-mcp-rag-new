"""Regression: a search over a collection built with another vector dimension
used to answer "No results found" (the query error was swallowed by
``except Exception: continue``). Spec docker-deploy-hardening, task 6.8, and
Requirements 3.1, 4.9 and 4.10: the answer now carries a report for that
collection in place of the no-results message."""

from conftest import DIM, MODEL
from rag_mcp.collection_stamp import CollectionStamp
from rag_mcp.tools import search


def test_stamped_with_another_dimension_reports_instead_of_no_results(env, queried):
    env.add("legacy", stamp=CollectionStamp(MODEL, 8, ""), dim=8)
    text = search._search_docs_sync("text", project="legacy")
    assert "No results found" not in text
    assert text == (
        "Error: search_docs failed for all collections.\n"
        f"rag_legacy: Collection 'rag_legacy' was indexed with embedding model '{MODEL}' (dimension 8), "
        f"but the configured model is '{MODEL}' (dimension {DIM}). It was left out of this search. "
        "To rebuild it with the configured model, run: rag-mcp index --reset --project legacy"
    )
    assert queried == [], "the stamp rejects it before any query"


def test_unstamped_with_another_stored_dimension_reports_instead_of_no_results(env, queried):
    """R4.9: an unstamped collection is queried (R3.6). ChromaDB refuses the
    query and its N becomes the stored dimension of the report."""
    env.add("legacy", stamp=None, dim=8)
    text = search._search_docs_sync("text", project="legacy")
    assert "No results found" not in text
    assert text == (
        "Error: search_docs failed for all collections.\n"
        "rag_legacy: the collection stores 8-dimension vectors but the configured embedding model "
        f"produces {DIM}-dimension vectors. Re-index it with `rag-mcp index --reset --project legacy`"
    )
    assert queried == ["rag_legacy"]


def test_unstamped_with_an_unreadable_stored_dimension_names_the_value_and_no_command(env):
    """R4.10, row R1a: N outside 1 to 8192 is unreadable. The line names the
    collection and the value and carries no reset command."""
    env.add("legacy", stamp=None, dim=9000)
    env.add("good", docs=[("good.md", "text of good")])
    text = search._search_docs_sync("text")
    assert "File: good.md" in text
    line = [entry for entry in text.splitlines() if entry.startswith("rag_legacy: ")]
    assert line == [
        "rag_legacy: Collection 'rag_legacy' has no embedding stamp and its stored vectors have "
        "dimension 9000, outside the valid range 1 to 8192, so they cannot be compared with the "
        "configured model. It was left out of this search."
    ]
    (event,) = [e for e in env.event_list("search_degraded") if e["collection"] == "rag_legacy"]
    assert event["stage"] == "stamp" and event["reason"] == "stored_dim_unreadable"
    assert event["error_type"] == "StoredDimUnreadableError"
    assert "rag-mcp" not in line[0]
