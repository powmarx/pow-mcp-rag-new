"""Durations use a monotonic clock (plan item P1-1).

``duration_ms`` in ``tool_call`` and ``log_epoch_backfill`` events, and
``process.uptime_seconds`` in the live snapshot, are measured with
``time.perf_counter()``, so a wall-clock step (NTP correction, manual
change) can neither make them negative nor inflate them. Whether time spent
with the machine suspended is included depends on the platform. ``ts`` and
``process.started_at`` are timestamps and stay on the wall clock.

The legacy ``start_time`` argument (a ``time.time()`` value) still works and
is clamped to >= 0. The other measured times (model load, per-file and total
times in ``index_log_file``'s text) are intentionally unchanged.

All tests use a fake clock: no ``sleep``, exact expected values.
"""

import json
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import chromadb
import pytest

_SRC_DIR = Path(__file__).parent.parent.parent / "src"
sys.path.insert(0, str(_SRC_DIR))

from rag_mcp import chroma_store as chroma_store_mod
from rag_mcp import observability
from rag_mcp.chroma_store import ChromaStore
from rag_mcp.collection_stamp import CollectionStamp
from rag_mcp.config_loader import StorageConfig
from rag_mcp.tools import helpers
from rag_mcp.tools.helpers import ToolCall, log_tool_call

WARNING_PREFIX = "[observability] WARNING"


# ---------------------------------------------------------------------------
# Fixtures / helpers
# ---------------------------------------------------------------------------


class FakeClock:
    """Stand-in for the ``time`` module: ``time()`` and ``perf_counter()``
    are driven by the test; everything else is the real module."""

    def __init__(self, wall: float = 1_800_000_000.0, perf: float = 1_000.0):
        self.wall = wall
        self.perf = perf

    def time(self) -> float:
        return self.wall

    def perf_counter(self) -> float:
        return self.perf

    def __getattr__(self, name):
        return getattr(time, name)

    def step(self, wall: float = 0.0, perf: float = 0.0) -> None:
        self.wall += wall
        self.perf += perf


@pytest.fixture(autouse=True)
def _clean_observability_state(monkeypatch):
    monkeypatch.delenv(observability.ENV_LOG_PATH, raising=False)
    observability.configure(None)
    observability.reset_counters()
    yield
    observability.configure(None)
    observability.reset_counters()


@pytest.fixture
def clock(monkeypatch) -> FakeClock:
    c = FakeClock()
    for mod in (helpers, observability, chroma_store_mod):
        monkeypatch.setattr(mod, "time", c)
    return c


def _by_tool(tool: str) -> dict:
    return observability.get_metrics_snapshot()["tool_calls"]["by_tool"][tool]


def _warnings(capsys) -> list[str]:
    return [ln for ln in capsys.readouterr().err.splitlines() if ln.startswith(WARNING_PREFIX)]


# ---------------------------------------------------------------------------
# tool_call through ToolCall (the path every tool uses)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("wall_step", [-3600.0, +3600.0], ids=["wall-back-1h", "wall-forward-1h"])
def test_toolcall_duration_follows_the_monotonic_clock(clock, wall_step):
    call = ToolCall("search_docs", {"query": "q"})
    clock.step(wall=wall_step, perf=0.25)
    call.ok(3, "text")

    err_call = ToolCall("search_docs", {"query": ""})
    clock.step(wall=wall_step, perf=0.0123)
    err_call.error("Error: empty")

    t = _by_tool("search_docs")
    assert t["max_duration_ms"] == 250.0
    assert t["total_duration_ms"] == pytest.approx(262.3)


def test_toolcall_event_fields_use_the_monotonic_duration(clock, capsys):
    call = ToolCall("a", {})
    clock.step(wall=-3600.0, perf=0.0424)

    call.ok(1, "text")

    rec = json.loads(capsys.readouterr().err.strip().splitlines()[-1])
    assert rec["duration_ms"] == 42.4
    assert rec["message"].endswith("-> 1 results in 42ms")


def test_toolcall_start_time_stays_on_the_wall_clock(clock):
    """``index_log_file`` reads ``call.start_time`` for its own text output."""
    call = ToolCall("a", {})
    assert call.start_time == clock.wall


def test_toolcall_ok_and_error_still_return_the_text(clock):
    assert ToolCall("a", {}).ok(1, "the text") == "the text"
    assert ToolCall("a", {}).error("Error: x") == "Error: x"


# ---------------------------------------------------------------------------
# Legacy ``start_time`` argument and explicit ``duration_ms``
# ---------------------------------------------------------------------------


def test_legacy_start_time_in_the_future_is_clamped_to_zero():
    rec = observability.log_tool_call_event("a", {}, time.time() + 5, 1)
    assert rec["duration_ms"] == 0.0
    assert rec["message"].endswith("in 0ms")


def test_legacy_start_time_via_helper_is_clamped_to_zero():
    log_tool_call("a", {}, time.time() + 5, 1)
    assert _by_tool("a")["total_duration_ms"] == 0.0


def test_legacy_start_time_in_the_past_still_measures():
    rec = observability.log_tool_call_event("a", {}, time.time() - 0.2, 1)
    assert 200.0 <= rec["duration_ms"] < 5000.0


def test_explicit_duration_wins_over_start_time():
    rec = observability.log_tool_call_event("a", {}, time.time() - 100, 1, duration_ms=12.34)
    assert rec["duration_ms"] == 12.3


def _strict_json(line: str) -> dict:
    def reject(constant):
        raise AssertionError(f"non-standard JSON constant {constant} in {line!r}")

    return json.loads(line, parse_constant=reject)


@pytest.mark.parametrize(
    "bad",
    [-5.0, -0.01, float("nan"), float("inf"), float("-inf")],
    ids=["neg", "tiny-neg", "nan", "inf", "minus-inf"],
)
def test_explicit_negative_nan_or_infinite_duration_is_clamped_to_zero(bad, capsys):
    rec = observability.log_tool_call_event("a", {}, time.time(), 1, duration_ms=bad)
    assert rec["duration_ms"] == 0.0
    assert str(rec["duration_ms"]) == "0.0", "no -0.0"
    lines = [ln for ln in capsys.readouterr().err.splitlines() if ln.strip()]
    assert len(lines) == 1, "one event line, no warning: the counters accept it"
    assert _strict_json(lines[0])["duration_ms"] == 0.0
    assert _by_tool("a")["total_duration_ms"] == 0.0


@pytest.mark.parametrize("start", [float("-inf"), float("inf"), float("nan")], ids=["minus-inf", "inf", "nan"])
def test_legacy_non_finite_start_time_is_clamped_to_zero(start, capsys):
    rec = observability.log_tool_call_event("a", {}, start, 1)
    assert rec["duration_ms"] == 0.0
    assert _strict_json(capsys.readouterr().err.strip())["duration_ms"] == 0.0


def test_backfill_infinite_duration_is_clamped_to_zero():
    rec = observability.log_log_epoch_backfill_event("rag_logs", 1, 1, 1, duration_ms=float("inf"))
    assert rec["duration_ms"] == 0.0


def test_error_outcome_duration_is_clamped_too():
    rec = observability.log_tool_call_event("a", {}, time.time() + 5, 0, "error", "Error: x")
    assert rec["duration_ms"] == 0.0
    assert rec["outcome"] == "error"


def test_counters_never_go_negative_with_future_start_times():
    for _ in range(3):
        log_tool_call("a", {}, time.time() + 5, 1)
    t = _by_tool("a")
    assert (t["total_duration_ms"], t["avg_duration_ms"], t["max_duration_ms"]) == (0.0, 0.0, 0.0)


# ---------------------------------------------------------------------------
# log_epoch_backfill
# ---------------------------------------------------------------------------


@pytest.fixture
def store():
    s = ChromaStore(StorageConfig(path="unused", collection_prefix="rag"), identity_provider=lambda: CollectionStamp("test-model", 3, ""))
    client = chromadb.EphemeralClient()
    for c in client.list_collections():
        client.delete_collection(c.name)
    s.client = client
    return s


def test_backfill_duration_follows_the_monotonic_clock(store, clock, monkeypatch, capsys):
    col = store.get_or_create_collection("logs")
    col.add(
        ids=["l0"],
        embeddings=[[0.1, 0.2, 0.3]],
        documents=["event"],
        metadatas=[{"file_type": "log", "timestamp_range_start": "2026-04-28T05:00:00Z",
                    "timestamp_range_end": "2026-04-28T05:00:30Z"}],
    )
    # Advance the fake clocks while the backfill is running (during its update).
    real_update = col.update

    def slow_update(*a, **kw):
        clock.step(wall=-3600.0, perf=0.75)
        return real_update(*a, **kw)

    monkeypatch.setattr(col, "update", slow_update)

    assert store.backfill_log_epochs(col) == 1

    recs = [json.loads(ln) for ln in capsys.readouterr().err.splitlines() if ln.startswith("{")]
    (rec,) = [r for r in recs if r["event"] == "log_epoch_backfill"]
    assert rec["duration_ms"] == 750.0


def test_backfill_legacy_start_time_in_the_future_is_clamped_to_zero():
    rec = observability.log_log_epoch_backfill_event("rag_logs", 1, 1, 1, time.time() + 5)
    assert rec["duration_ms"] == 0.0


def test_backfill_explicit_duration():
    rec = observability.log_log_epoch_backfill_event("rag_logs", 1, 1, 1, duration_ms=99.96)
    assert rec["duration_ms"] == 100.0


def test_backfill_without_any_timing_is_reported_once_and_never_raises(capsys):
    assert observability.log_log_epoch_backfill_event("rag_logs", 1, 1, 1) == {}
    assert observability.log_log_epoch_backfill_event("rag_logs", 1, 1, 1) == {}
    assert len(_warnings(capsys)) == 1


# ---------------------------------------------------------------------------
# Live snapshot: uptime vs started_at
# ---------------------------------------------------------------------------


def test_uptime_follows_the_monotonic_clock_started_at_stays_wall(monkeypatch):
    before = observability.get_metrics_snapshot()["process"]

    fake = FakeClock(wall=time.time() - 86_400.0, perf=time.perf_counter() + 10.0)
    monkeypatch.setattr(observability, "time", fake)
    after = observability.get_metrics_snapshot()["process"]

    assert after["uptime_seconds"] >= 0
    assert after["uptime_seconds"] == pytest.approx(before["uptime_seconds"] + 10.0, abs=0.5)
    assert after["started_at"] == before["started_at"], "a timestamp, not a duration"


def test_ts_is_not_taken_from_the_patched_clock(clock):
    """``ts`` comes from ``datetime.now`` (wall clock), not from the clock used
    for durations: with the fake clocks at 1970 / 0, ``ts`` is still "now"."""
    clock.wall, clock.perf = 0.0, 0.0
    before = datetime.now(timezone.utc)
    rec = observability.log_tool_call_event("a", {}, 0.0, 1, duration_ms=1.0)
    after = datetime.now(timezone.utc)

    ts = datetime.strptime(rec["ts"], "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=timezone.utc)
    # ``ts`` is truncated to milliseconds, so compare against ``before`` truncated too.
    assert before.replace(microsecond=before.microsecond // 1000 * 1000) <= ts <= after
