"""Plan item P1-4: a process run is identified by ``run_id``, not by ``pid``.

In Docker every process is PID 1 and PIDs are reused over time, so the
replay counts distinct ``run_id`` values. Records written before ``run_id``
existed still count, by ``pid``.
"""

import json
import re
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

_REPO = Path(__file__).parent.parent.parent
sys.path.insert(0, str(_REPO / "src"))

from rag_mcp import observability

ENTRY_POINTS = {
    "server.py": "server",
    "src/rag_mcp/_server.py": "server",
    "indexer.py": "indexer",
    "src/rag_mcp/_indexer.py": "indexer",
}


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    monkeypatch.delenv(observability.ENV_LOG_PATH, raising=False)
    monkeypatch.setattr(observability, "_component", None)
    observability.configure(None)
    yield
    observability.configure(None)


def _record(**overrides):
    base = {"ts": "2026-04-28T05:00:00.000Z", "level": "INFO", "event": "tool_call", "pid": 1,
            "message": "m", "tool": "search_docs", "params": {}, "duration_ms": 1.0,
            "result_count": 1, "outcome": "ok"}
    base.update(overrides)
    return {k: v for k, v in base.items() if v is not None}


def _replay(tmp_path, records):
    path = tmp_path / "events.jsonl"
    path.write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")
    return observability.aggregate_events_from_log(path)["file"]["process_count"]


def test_two_runs_with_the_same_pid_count_as_two_processes(tmp_path):
    records = [_record(run_id="aaaaaaaa"), _record(run_id="aaaaaaaa"), _record(run_id="bbbbbbbb")]
    assert _replay(tmp_path, records) == 2


def test_old_records_without_run_id_still_count_by_pid(tmp_path):
    records = [_record(pid=1), _record(pid=1), _record(pid=2), _record(pid=1, run_id="cccccccc")]
    assert _replay(tmp_path, records) == 3


def test_every_event_carries_the_run_id_and_the_version(capsys):
    rec = observability.emit("tool_call", "m")
    assert re.fullmatch(r"[0-9a-f]{8}", rec["run_id"])
    assert observability.emit("tool_call", "m")["run_id"] == rec["run_id"], "one id per process run"
    assert rec.get("version") == observability._package_version()
    assert "component" not in rec, "no component before an entry point configures it"
    capsys.readouterr()


def test_the_entry_point_sets_the_component(tmp_path, capsys):
    observability.configure_from_config(SimpleNamespace(storage=SimpleNamespace(path=str(tmp_path))), "indexer")
    assert observability.emit("tool_call", "m")["component"] == "indexer"
    capsys.readouterr()


def test_an_unknown_component_is_refused(tmp_path):
    with pytest.raises(ValueError, match="component must be one of"):
        observability.configure_from_config(SimpleNamespace(storage=SimpleNamespace(path=str(tmp_path))), "worker")


def test_a_forked_child_gets_a_new_run_id(monkeypatch):
    parent = observability.run_id()
    monkeypatch.setattr(observability.os, "getpid", lambda: -12345)
    assert observability.run_id() != parent


def test_the_live_process_block_and_text_show_the_run_id():
    snap = observability.get_metrics_snapshot()
    assert snap["process"]["run_id"] == observability.run_id()
    text = observability.format_metrics_text(snap)
    assert text.startswith(f"Process   : pid {snap['process']['pid']}, run {snap['process']['run_id']}, started ")


@pytest.mark.parametrize("entry_point, component", list(ENTRY_POINTS.items()))
def test_each_entry_point_names_its_component(entry_point, component):
    source = (_REPO / entry_point).read_text(encoding="utf-8")
    assert f'observability.configure_from_config(config, "{component}")' in source
