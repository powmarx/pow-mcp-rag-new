"""Tests that the observability layer is documented and the doc is bundled.

  * doc/OBSERVABILITY.md exists and covers the log file, the format, the
    counters, the MCP tool and the CLI
  * it is bundled: listed in scripts/sync_package_data.py, in cli._BUNDLED_DOCS,
    copied into src/rag_mcp/data/docs/ and in sync with doc/
  * `rag-mcp docs observability` prints it
  * CLI_REFERENCE.md / TOOLS_GUIDE.md / README.md reference the new command/tool
"""

import sys
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).parent.parent.parent
sys.path.insert(0, str(_REPO_ROOT / "src"))
sys.path.insert(0, str(_REPO_ROOT))

from rag_mcp import cli, observability

DOC = _REPO_ROOT / "doc" / "OBSERVABILITY.md"
BUNDLED = _REPO_ROOT / "src" / "rag_mcp" / "data" / "docs" / "OBSERVABILITY.md"


def _doc() -> str:
    return DOC.read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# Content
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "expected",
    [
        observability.ENV_LOG_PATH,                       # env override documented
        str(observability.DEFAULT_LOG_RELATIVE_PATH),     # observability/events.jsonl
        "## Log format",
        '"event":"tool_call"', '"event":"embed_failure"', '"event":"log_epoch_backfill"',
        '"outcome":"ok"', '"outcome":"error"',           # both tool_call variants shown
        "`outcome`", "`error`",                          # ... and their field rows
        "## Counters",
        "zero_result_calls", "error_calls", "`errors`", "records_updated_total", "by_error_type",
        "calls errors",                                  # text-report column header
        "Tool calls: 4 (1 error)",                       # text-report suffix
        'select(.event=="tool_call" and .outcome=="error")',  # recipe
        "## `get_metrics` MCP tool",
        '"source": "live"', '"source": "jsonl_replay"',
        "## `rag-mcp get_metrics` CLI",
        "--json", "--file PATH",
        "No rotation",
    ],
)
def test_observability_doc_covers(expected):
    assert expected in _doc(), f"OBSERVABILITY.md missing {expected!r}"


def test_observability_doc_no_longer_claims_the_coverage_gap():
    doc = _doc()
    assert "Coverage note" not in doc
    assert "no success/error outcome field yet" not in doc
    assert "emit nothing, exactly as before" not in doc


def test_observability_doc_explains_outcome_semantics():
    doc = _doc()
    # the three decisions a reader needs: what is an error, level stays INFO, params are raw
    assert "`level` stays `INFO` for returned error texts" in doc
    assert "so its event has\nlevel `ERROR`" in doc  # escaped exceptions (P0-2)
    assert "as received" in doc and "clamp" in doc
    assert "disjoint subsets of `count`" in doc
    # legacy replay rule
    assert "without an `outcome` field" in doc and "replay as\n  `ok`" in doc


def test_observability_doc_states_the_wrapper_tools_attribution():
    """search_specs / search_code emit no event of their own — the doc must say so."""
    doc = _doc()
    assert "**Nesting.**" in doc
    assert "**no** `search_specs` event" in doc
    assert "**no** `search_code` event" in doc
    assert "never contains `search_specs` or `search_code`" in doc


def test_documented_field_lists_match_the_emitted_records(capsys, tmp_path):
    """Every field each event type actually emits is mentioned in the doc."""
    import time
    from unittest.mock import MagicMock
    from rag_mcp.embedding_generator import EmbeddingGenerator

    observability.configure(None)
    tool = observability.log_tool_call_event("search_docs", {"query": "q"}, time.time(), 1)
    tool_error = observability.log_tool_call_event("search_docs", {"query": ""}, time.time(), 0, "error", "Error: x")
    gen = EmbeddingGenerator("m")
    gen.model = MagicMock()
    gen.model.encode.side_effect = RuntimeError("x")
    with pytest.raises(RuntimeError):
        gen.encode(["a"])
    backfill = observability.log_log_epoch_backfill_event("rag_logs", 1, 1, 1, time.time())
    index_run = observability.log_index_run_event(
        "docs", "rag_docs", False, "rejected", 1, 0, 0, 0, 0,
        duration_ms=1.0, error="x", error_type="StampMismatchError",
    )
    file_failure = observability.log_index_file_failure_event("docs", "a.md", "index", RuntimeError("x"))
    prune = observability.log_index_prune_event(
        "docs", "rag_docs", 1, 0, duration_ms=1.0, outcome="rejected", error="x", error_type="E",
    )
    capsys.readouterr()

    doc = _doc()
    embed_fields = {"kind", "batch_size", "model", "error_type", "error"}
    indexing = set(index_run) | set(file_failure) | set(prune)
    for field in set(tool) | set(tool_error) | embed_fields | set(backfill) | indexing:
        assert f"`{field}`" in doc, f"field {field!r} emitted but not documented"


def test_documented_cli_flags_exist():
    """Flags in the doc are the flags the CLI parses (and vice versa)."""
    src = (_REPO_ROOT / "src" / "rag_mcp" / "cli.py").read_text(encoding="utf-8")
    for flag in ("--json", "--file"):
        assert flag in _doc() and f'"{flag}"' in src


# ---------------------------------------------------------------------------
# Bundling
# ---------------------------------------------------------------------------


def test_doc_is_listed_for_bundling():
    sync_src = (_REPO_ROOT / "scripts" / "sync_package_data.py").read_text(encoding="utf-8")
    assert '"OBSERVABILITY.md"' in sync_src
    assert cli._BUNDLED_DOCS.get("observability") == "OBSERVABILITY.md"


def test_bundled_copy_is_in_sync_with_doc():
    assert BUNDLED.exists(), "run: python scripts/sync_package_data.py"
    assert BUNDLED.read_text(encoding="utf-8") == _doc()


def test_rag_mcp_docs_observability_prints_the_guide(monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["rag-mcp", "docs", "observability"])
    cli.main()
    out = capsys.readouterr().out
    assert out.startswith("# Observability Guide")
    assert "rag-mcp get_metrics" in out


def test_rag_mcp_docs_lists_observability(monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["rag-mcp", "docs"])
    cli.main()
    out = capsys.readouterr().out
    assert "observability" in out and "OBSERVABILITY.md" in out
    assert "OBSERVABILITY.md  [missing]" not in out


# ---------------------------------------------------------------------------
# Cross-references in the existing docs
# ---------------------------------------------------------------------------


def test_cli_reference_documents_get_metrics_and_env_var():
    text = (_REPO_ROOT / "doc" / "CLI_REFERENCE.md").read_text(encoding="utf-8")
    assert "## `get_metrics`" in text
    assert "rag-mcp get_metrics --json" in text
    assert "calls errors" in text and "Tool calls: 4 (1 error)" in text  # sample report has the errors column
    assert observability.ENV_LOG_PATH in text
    assert "rag-mcp docs observability" in text


@pytest.mark.parametrize("doc_name", ["OBSERVABILITY.md", "CLI_REFERENCE.md"])
def test_sample_report_events_line_matches_the_real_output(doc_name, tmp_path):
    """The sample CLI report in the docs uses the label the code prints."""
    path = tmp_path / "events.jsonl"
    path.write_text('{"event":"tool_call","tool":"a","duration_ms":1.0}\n', encoding="utf-8")
    snap = observability.aggregate_events_from_log(path)
    snap["file"].update(lines_parsed=7, lines_skipped=0, process_count=2)  # the docs' sample numbers
    (events_line,) = [ln for ln in observability.format_metrics_text(snap).splitlines() if ln.startswith("Events")]

    text = (_REPO_ROOT / "doc" / doc_name).read_text(encoding="utf-8")
    assert events_line in text


def test_observability_doc_states_only_the_portable_clock_guarantee():
    doc = _doc()
    assert "VM resume" not in doc, "platform-dependent: not guaranteed"
    assert "an NTP correction or a manual clock change cannot make it negative or inflate it" in doc
    assert "suspended is included depends on the platform" in doc


def test_observability_doc_says_unprintable_values_do_not_warn():
    doc = _doc()
    assert "`\"<unprintable TypeName>\"` without a warning" in doc


def test_hardening_plan_status_reflects_implementation():
    text = (_REPO_ROOT / "doc" / "specifications" / "observability-hardening" / "plan.md").read_text(encoding="utf-8")
    assert "nothing implemented" not in text
    assert "P0-1, P0-2, P0-3, P0-4, P1-1 and P1-2 implemented" in text
    for heading in ("### P0-1.", "### P0-2.", "### P0-3.", "### P0-4.", "### P1-1.", "### P1-2."):
        (line,) = [ln for ln in text.splitlines() if ln.startswith(heading)]
        assert line.endswith("[implemented]"), line


def test_tools_guide_documents_get_metrics_tool():
    text = (_REPO_ROOT / "doc" / "TOOLS_GUIDE.md").read_text(encoding="utf-8")
    assert "| 20 | [`get_metrics`]" in text
    assert "### 20. get_metrics" in text
    assert "error calls" in text and "`error_calls`" in text
    flat = " ".join(text.split())  # the guide wraps at 100 columns
    assert "`outcome` of `ok` or `error`" in flat, "guide must say every other tool is logged with an outcome"
    assert "logged under `search_docs`" in flat
    assert "OBSERVABILITY.md" in text


def test_architecture_doc_lists_the_observability_layer():
    text = (_REPO_ROOT / "doc" / "ARCHITECTURE.md").read_text(encoding="utf-8")
    assert "observability.py" in text and "metrics.py" in text
    assert "ToolCall" in text
    assert "**Observability**" in text and "OBSERVABILITY.md" in text
    # get_metrics is not logged and nested tools emit more than one event: no "every call, exactly one"
    assert "Every MCP tool call ends in exactly one" not in text
    assert "except `get_metrics`" in text and "nested `search_docs`" in text


def test_docs_state_the_result_count_caveats_and_stderr_mix():
    doc = _doc()
    assert "`compare_projects` always reports `0`" in doc
    assert "cancelled mid-file" in doc
    assert "only lines starting with `{` are events" in doc
    guide = (_REPO_ROOT / "doc" / "TOOLS_GUIDE.md").read_text(encoding="utf-8")
    assert "log their own event plus the `search_docs` events" in guide
    assert "logged once per call" not in guide


def test_plan_status_reflects_implementation():
    text = (_REPO_ROOT / "doc" / "specifications" / "tool-call-outcome" / "plan.md").read_text(encoding="utf-8")
    assert "nothing implemented yet" not in text
    assert "Parts 1–4 implemented" in text and "P0-2" in text


def test_readme_links_the_observability_guide():
    text = (_REPO_ROOT / "README.md").read_text(encoding="utf-8")
    assert "[doc/OBSERVABILITY.md](doc/OBSERVABILITY.md)" in text
    assert "`rag-mcp docs observability`" in text
