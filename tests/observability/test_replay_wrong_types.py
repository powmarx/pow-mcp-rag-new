"""Replay survives wrong-typed fields (plan item P1-2).

A valid JSON line whose counted fields have the wrong type is skipped and
counted in ``lines_skipped``, like a malformed line; it never crashes the
replay and never leaves the counters half-updated. The rules, per field the
counters read:

  tool_call           tool (string), duration_ms (finite number),
                      result_count (non-negative integer), outcome (string)
  embed_failure       kind, error_type (strings)
  log_epoch_backfill  collection (string), records_updated (non-negative integer)

* A missing or ``null`` field keeps its default, so old files still replay:
  name -> "?", duration_ms -> 0, records_updated -> 0, result_count -> not a
  zero-result call, outcome -> "ok".
* A NEGATIVE ``duration_ms`` is counted as 0, not skipped: files written
  before the monotonic-clock fix can contain them (wall-clock step).
* ``bool`` is not a number here, although Python treats it as an int.
* Fields the counters do not read (params, message, error, ...) are not checked.
"""

import json
import sys
from pathlib import Path

import pytest

_SRC_DIR = Path(__file__).parent.parent.parent / "src"
sys.path.insert(0, str(_SRC_DIR))

from rag_mcp import cli, observability

WARNING_PREFIX = "[observability] WARNING"

TOOL = {"ts": "2026-04-28T05:00:00.000Z", "level": "INFO", "event": "tool_call", "pid": 1,
        "message": "m", "tool": "search_docs", "params": {}, "duration_ms": 10.0,
        "result_count": 1, "outcome": "ok"}
EMBED = {"ts": "2026-04-28T05:00:00.000Z", "level": "ERROR", "event": "embed_failure", "pid": 1,
         "message": "m", "kind": "query", "batch_size": 1, "model": "m",
         "error_type": "RuntimeError", "error": "x"}
BACKFILL = {"ts": "2026-04-28T05:00:00.000Z", "level": "INFO", "event": "log_epoch_backfill", "pid": 1,
            "message": "m", "collection": "rag_logs", "records_checked": 3, "records_missing": 3,
            "records_updated": 3, "duration_ms": 5.0}

COUNTED = ("tool_calls", "embed_failures", "log_epoch_backfills")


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


def _replay(tmp_path: Path, *lines: str) -> dict:
    path = tmp_path / "events.jsonl"
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return observability.aggregate_events_from_log(path)


def _line(base: dict, **changes) -> str:
    """``base`` with ``changes`` applied; a value of ``...`` removes the key.
    ``allow_nan`` so the test can write NaN / Infinity literals."""
    rec = {k: v for k, v in {**base, **changes}.items() if v is not ...}
    return json.dumps(rec, allow_nan=True)


def _raw(base: dict, field: str, literal: str) -> str:
    """``base`` with ``field`` set to a raw JSON literal that ``json.dumps``
    cannot produce (e.g. ``1e400``, a 400-digit integer)."""
    marker = "__RAW__"
    line = json.dumps({**base, field: marker})
    assert line.count(f'"{marker}"') == 1
    return line.replace(f'"{marker}"', literal)


def _empty_sections() -> dict:
    snap = observability._Counters().snapshot()
    return {k: snap[k] for k in COUNTED}


def _sections(snap: dict) -> dict:
    return {k: snap[k] for k in COUNTED}


# ---------------------------------------------------------------------------
# Wrong-typed fields: skipped, not fatal, nothing counted
# ---------------------------------------------------------------------------

WRONG_TYPED_LINES = [
    # tool_call.duration_ms
    pytest.param(_line(TOOL, duration_ms="abc"), id="duration-str"),
    pytest.param(_line(TOOL, duration_ms="12.5"), id="duration-numeric-str"),
    pytest.param(_line(TOOL, duration_ms=[1]), id="duration-list"),
    pytest.param(_line(TOOL, duration_ms={}), id="duration-object"),
    pytest.param(_line(TOOL, duration_ms=True), id="duration-bool"),
    pytest.param(_line(TOOL, duration_ms=float("nan")), id="duration-NaN"),
    pytest.param(_line(TOOL, duration_ms=float("inf")), id="duration-Infinity"),
    pytest.param(_line(TOOL, duration_ms=float("-inf")), id="duration-minus-Infinity"),
    pytest.param(_raw(TOOL, "duration_ms", "1e400"), id="duration-1e400"),        # parses as inf
    pytest.param(_raw(TOOL, "duration_ms", "9" * 400), id="duration-huge-int"),   # too big for a float
    # tool_call.result_count
    pytest.param(_line(TOOL, result_count="0"), id="result_count-str"),
    pytest.param(_line(TOOL, result_count=-1), id="result_count-negative"),
    pytest.param(_line(TOOL, result_count=1.5), id="result_count-float"),
    pytest.param(_line(TOOL, result_count=False), id="result_count-bool"),
    # tool_call.tool / outcome
    pytest.param(_line(TOOL, tool=123), id="tool-int"),
    pytest.param(_line(TOOL, tool=["search_docs"]), id="tool-list"),
    pytest.param(_line(TOOL, tool={"name": "x"}), id="tool-object"),
    pytest.param(_line(TOOL, outcome=5), id="outcome-int"),
    pytest.param(_line(TOOL, outcome=["error"]), id="outcome-list"),
    # embed_failure
    pytest.param(_line(EMBED, kind=1), id="embed-kind-int"),
    pytest.param(_line(EMBED, error_type=["RuntimeError"]), id="embed-error_type-list"),
    # log_epoch_backfill
    pytest.param(_line(BACKFILL, records_updated="x"), id="backfill-records_updated-str"),
    pytest.param(_line(BACKFILL, records_updated=-1), id="backfill-records_updated-negative"),
    pytest.param(_line(BACKFILL, records_updated=1.5), id="backfill-records_updated-float"),
    pytest.param(_line(BACKFILL, records_updated=True), id="backfill-records_updated-bool"),
    pytest.param(_line(BACKFILL, collection=5), id="backfill-collection-int"),
]


@pytest.mark.parametrize("line", WRONG_TYPED_LINES)
def test_wrong_typed_line_is_skipped_and_counts_nothing(line, tmp_path):
    snap = _replay(tmp_path, line)

    f = snap["file"]
    assert (f["lines_total"], f["lines_parsed"], f["lines_skipped"]) == (1, 0, 1)
    assert _sections(snap) == _empty_sections(), "nothing counted, not even half a line"
    assert f["first_ts"] is None and f["process_count"] == 0, "a skipped line does not widen the span"
    json.dumps(snap, allow_nan=False)  # strict JSON: no NaN / Infinity leaks out


@pytest.mark.parametrize("line", WRONG_TYPED_LINES)
def test_direct_ingest_of_wrong_typed_record_returns_false_and_changes_nothing(line):
    counters = observability._Counters()
    assert counters.ingest(json.loads(line)) is False
    assert _sections(counters.snapshot()) == _empty_sections()


def test_backfill_with_bad_records_updated_is_not_half_counted(tmp_path):
    """Before the fix, ``events`` was incremented before ``int()`` raised."""
    snap = _replay(tmp_path, _line(BACKFILL, records_updated="x"), _line(BACKFILL, records_updated=2))

    assert snap["log_epoch_backfills"] == {
        "events": 1, "records_updated_total": 2, "by_collection": {"rag_logs": {"events": 1, "records_updated": 2}},
    }
    assert snap["file"]["lines_skipped"] == 1


def test_good_lines_around_a_bad_one_are_all_counted(tmp_path):
    snap = _replay(
        tmp_path,
        _line(TOOL, ts="2026-04-28T05:00:00.000Z", pid=1, duration_ms=10.0),
        _line(TOOL, ts="2026-04-28T05:00:01.000Z", pid=2, duration_ms="abc"),
        _line(TOOL, ts="2026-04-28T05:00:02.000Z", pid=3, duration_ms=30.0, result_count=0),
    )

    f = snap["file"]
    assert (f["lines_total"], f["lines_parsed"], f["lines_skipped"]) == (3, 2, 1)
    assert (f["first_ts"], f["last_ts"]) == ("2026-04-28T05:00:00.000Z", "2026-04-28T05:00:02.000Z")
    assert f["process_count"] == 2, "pid of the skipped line not counted"
    assert snap["tool_calls"]["by_tool"]["search_docs"] == {
        "count": 2, "total_duration_ms": 40.0, "avg_duration_ms": 20.0, "max_duration_ms": 30.0,
        "error_calls": 0, "unhandled_calls": 0, "zero_result_calls": 1, "degraded_calls": 0,
    }


# ---------------------------------------------------------------------------
# Negative durations (old files, wall-clock bug): counted with 0
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("negative", [-5000.0, -0.5, -1, -1e9])
def test_negative_duration_is_counted_with_zero(negative, tmp_path):
    snap = _replay(tmp_path, _line(TOOL, duration_ms=negative))

    assert snap["file"]["lines_skipped"] == 0
    t = snap["tool_calls"]["by_tool"]["search_docs"]
    assert t["count"] == 1
    assert (t["total_duration_ms"], t["avg_duration_ms"], t["max_duration_ms"]) == (0.0, 0.0, 0.0)


def test_negative_duration_does_not_pull_the_totals_down(tmp_path):
    snap = _replay(tmp_path, _line(TOOL, duration_ms=-5000.0), _line(TOOL, duration_ms=10.0))

    t = snap["tool_calls"]["by_tool"]["search_docs"]
    assert (t["count"], t["total_duration_ms"], t["avg_duration_ms"], t["max_duration_ms"]) == (2, 10.0, 5.0, 10.0)


def test_negative_backfill_duration_does_not_skip_the_line(tmp_path):
    # duration_ms is not counted for backfills; the line must still be accepted.
    snap = _replay(tmp_path, _line(BACKFILL, duration_ms=-5000.0))
    assert snap["file"]["lines_skipped"] == 0
    assert snap["log_epoch_backfills"]["events"] == 1


# ---------------------------------------------------------------------------
# Missing / null fields keep their defaults (old files still replay)
# ---------------------------------------------------------------------------


def test_missing_and_null_fields_keep_their_defaults(tmp_path):
    snap = _replay(
        tmp_path,
        _line(TOOL, duration_ms=...),                   # missing duration -> 0
        _line(TOOL, duration_ms=None),                  # null duration -> 0
        _line(TOOL, tool=..., duration_ms=4.0),         # missing tool -> "?"
        _line(TOOL, tool=None, duration_ms=6.0),        # null tool -> "?"
        _line(TOOL, result_count=...),                  # missing result_count: not a zero-result call
        _line(TOOL, result_count=None),
        _line(TOOL, outcome=...),                       # missing outcome -> ok
        _line(TOOL, outcome=None),
        _line(EMBED, kind=..., error_type=None),        # -> "?"
        _line(BACKFILL, collection=None, records_updated=...),  # -> "?", 0
        _line(BACKFILL, records_updated=None),          # -> 0
    )

    assert snap["file"]["lines_skipped"] == 0
    by_tool = snap["tool_calls"]["by_tool"]
    assert by_tool["search_docs"]["count"] == 6
    assert by_tool["search_docs"]["total_duration_ms"] == 40.0  # 0 + 0 + 4 x 10
    assert by_tool["search_docs"]["zero_result_calls"] == 0
    assert by_tool["search_docs"]["error_calls"] == 0
    assert by_tool["?"] == {"count": 2, "total_duration_ms": 10.0, "avg_duration_ms": 5.0,
                            "max_duration_ms": 6.0, "error_calls": 0, "unhandled_calls": 0,
                            "zero_result_calls": 0, "degraded_calls": 0}
    assert snap["embed_failures"]["by_kind"] == {"?": 1}
    assert snap["embed_failures"]["by_error_type"] == {"?": 1}
    assert snap["log_epoch_backfills"]["by_collection"] == {
        "?": {"events": 1, "records_updated": 0},
        "rag_logs": {"events": 1, "records_updated": 0},
    }


@pytest.mark.parametrize(
    "line",
    [
        _line(TOOL, duration_ms=12),                   # int duration
        _line(TOOL, result_count=0, outcome="weird"),  # unknown outcome string -> ok (D5)
        _line(TOOL, params="not an object", message=5, error=[1]),  # fields the counters do not read
        _line(EMBED, batch_size="x", model=None),
        _line(BACKFILL, records_checked="x", duration_ms="x"),  # not counted for backfills
    ],
)
def test_fields_outside_the_rules_are_not_checked(line, tmp_path):
    assert _replay(tmp_path, line)["file"]["lines_skipped"] == 0


# ---------------------------------------------------------------------------
# Safety net, live path, real emitters, CLI
# ---------------------------------------------------------------------------


def test_replay_survives_any_exception_from_ingest(tmp_path, monkeypatch):
    """Future fields: whatever ``ingest`` raises, the line is skipped, not fatal."""
    real = observability._Counters.ingest

    def flaky(self, record):
        if record.get("pid") == 2:
            raise RuntimeError("unexpected")
        return real(self, record)

    monkeypatch.setattr(observability._Counters, "ingest", flaky)
    snap = _replay(tmp_path, _line(TOOL, pid=1), _line(TOOL, pid=2), _line(TOOL, pid=3))

    assert (snap["file"]["lines_parsed"], snap["file"]["lines_skipped"]) == (2, 1)
    assert snap["tool_calls"]["total"] == 2


def test_live_event_with_wrong_typed_field_is_not_counted_and_reported_once(capsys, tmp_path):
    observability.configure(tmp_path / "events.jsonl")
    observability.emit("tool_call", "m", tool="x", duration_ms="abc", result_count=1, outcome="ok")
    observability.emit("tool_call", "m", tool="x", duration_ms="abc", result_count=1, outcome="ok")

    err = capsys.readouterr().err.splitlines()
    warnings = [ln for ln in err if ln.startswith(WARNING_PREFIX)]
    assert len(warnings) == 1
    assert "tool_call" in warnings[0] and "duration_ms" in warnings[0]
    assert observability.get_metrics_snapshot()["tool_calls"]["total"] == 0
    # Still written to both sinks: the file is the record of what happened.
    assert len([ln for ln in err if ln.startswith("{")]) == 2
    assert len((tmp_path / "events.jsonl").read_text(encoding="utf-8").splitlines()) == 2


def test_live_unknown_event_type_is_not_reported(capsys):
    observability.emit("future_event", "m", anything=1)
    assert not [ln for ln in capsys.readouterr().err.splitlines() if ln.startswith(WARNING_PREFIX)]


def test_every_real_emitter_produces_records_the_counters_accept(capsys):
    """Guard: the stricter checks must never drop what our own code writes."""
    from rag_mcp.tools.helpers import ToolCall

    records = [
        observability.log_tool_call_event("a", {"query": "q"}, 0.0, 3, duration_ms=1.0),
        observability.log_tool_call_event("a", {}, 0.0, 0, "error", "Error: x", duration_ms=1.0),
        observability.log_embed_failure_event(RuntimeError("x"), kind="query", batch_size=1, model="m"),
        observability.log_log_epoch_backfill_event("rag_logs", 3, 3, 3, duration_ms=1.0),
    ]
    ToolCall("b", {}).ok(2, "t")
    ToolCall("b", {}).error("Error: y")

    for rec in records:
        assert observability._Counters().ingest(rec) is True, rec
    snap = observability.get_metrics_snapshot()
    assert snap["tool_calls"]["total"] == 4
    assert snap["embed_failures"]["total"] == 1
    assert snap["log_epoch_backfills"]["events"] == 1
    assert not [ln for ln in capsys.readouterr().err.splitlines() if ln.startswith(WARNING_PREFIX)]


def test_cli_report_survives_a_wrong_typed_line(tmp_path, monkeypatch, capsys):
    path = tmp_path / "events.jsonl"
    path.write_text("\n".join([
        _line(TOOL),
        _line(TOOL, duration_ms="abc"),
        _line(BACKFILL, records_updated="x"),
        _line(TOOL, duration_ms=-5000.0),
    ]) + "\n", encoding="utf-8")

    for extra in ([], ["--json"]):
        monkeypatch.setattr(sys, "argv", ["rag-mcp", "get_metrics", "--file", str(path), *extra])
        cli.main()
        out = capsys.readouterr().out
        if extra:
            snap = json.loads(out)
            assert (snap["file"]["lines_parsed"], snap["file"]["lines_skipped"]) == (2, 2)
            assert snap["tool_calls"]["by_tool"]["search_docs"]["total_duration_ms"] == 10.0
        else:
            assert "Events    : 2 parsed, 2 skipped (malformed/unknown/wrong-typed), 1 process(es)" in out
            assert "Tool calls: 2" in out
