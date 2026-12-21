"""stderr goes through a bounded writer thread (plan item P0-4, part 2).

A client that never reads the server's stderr fills the pipe and the next
write blocks. Events, ``[observability] WARNING`` lines and tracebacks are
queued for one writer thread instead. When the queue is full, the text is
dropped for stderr only and counted in ``process.stderr_dropped_events``. The
file sink and the counters still get every event.
"""

import json
import os
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest

_SRC_DIR = Path(__file__).parent.parent.parent / "src"
sys.path.insert(0, str(_SRC_DIR))

from rag_mcp import observability


@pytest.fixture(autouse=True)
def _async_writer(monkeypatch):
    monkeypatch.delenv(observability.ENV_LOG_PATH, raising=False)
    observability.configure(None)
    observability.reset_counters()
    observability._set_stderr_async(True)
    yield
    observability._set_stderr_async(False)
    observability.configure(None)
    observability.reset_counters()


def _emit(n: int = 1) -> None:
    for _ in range(n):
        observability.log_tool_call_event("search_docs", {"query": "q"}, None, 1, duration_ms=1.0)


def test_events_reach_stderr_through_the_writer(capsys):
    _emit(3)
    assert observability.flush_stderr(timeout=5)
    lines = [l for l in capsys.readouterr().err.splitlines() if l.startswith("{")]
    assert len(lines) == 3 and all(json.loads(l)["event"] == "tool_call" for l in lines)
    assert observability.stderr_dropped_events() == 0


def test_the_writer_is_a_daemon_thread():
    _emit()
    observability.flush_stderr(timeout=5)
    thread = observability._stderr_thread
    assert thread is not None and thread.daemon and thread.name == "rag-mcp-stderr-writer"


def test_flush_reports_a_timeout(monkeypatch):
    """A writer stuck on a full pipe: flush gives up instead of hanging."""
    import threading

    gate = threading.Event()

    class Blocking:
        def write(self, text):
            gate.wait(10)

        def flush(self):
            pass

    monkeypatch.setattr(sys, "stderr", Blocking())
    _emit()
    try:
        assert observability.flush_stderr(timeout=0.2) is False
    finally:
        gate.set()
        assert observability.flush_stderr(timeout=5)


def test_a_full_queue_drops_for_stderr_only_and_counts(monkeypatch, tmp_path):
    import threading

    gate = threading.Event()

    class Blocking:
        def write(self, text):
            gate.wait(10)

        def flush(self):
            pass

    log_file = tmp_path / "events.jsonl"
    observability.configure(log_file)
    monkeypatch.setattr(sys, "stderr", Blocking())
    extra = 50
    try:
        _emit(observability.STDERR_QUEUE_SIZE + extra + 1)
        dropped = observability.stderr_dropped_events()
        # One text is held by the stuck writer, the queue holds the rest.
        assert dropped >= extra
        assert observability.get_metrics_snapshot()["process"]["stderr_dropped_events"] == dropped
        # Nothing is lost in the file sink or the counters.
        assert len(log_file.read_text(encoding="utf-8").splitlines()) == observability.STDERR_QUEUE_SIZE + extra + 1
        assert observability.get_metrics_snapshot()["tool_calls"]["total"] == observability.STDERR_QUEUE_SIZE + extra + 1
    finally:
        gate.set()
        observability.flush_stderr(timeout=10)


def test_emitting_never_blocks_on_a_stuck_writer(monkeypatch):
    import threading

    gate = threading.Event()

    class Blocking:
        def write(self, text):
            gate.wait(10)

        def flush(self):
            pass

    monkeypatch.setattr(sys, "stderr", Blocking())
    try:
        start = time.perf_counter()
        _emit(observability.STDERR_QUEUE_SIZE * 2)
        assert time.perf_counter() - start < 5
    finally:
        gate.set()
        observability.flush_stderr(timeout=10)


def test_stderr_switch_still_wins(monkeypatch, capsys):
    monkeypatch.setenv(observability.ENV_STDERR, "0")
    _emit(5)
    observability.flush_stderr(timeout=5)
    assert capsys.readouterr().err == ""
    assert observability.stderr_dropped_events() == 0


def test_a_broken_stderr_is_reported_once_through_the_writer(monkeypatch, tmp_path):
    class Broken:
        def __init__(self):
            self.writes = 0

        def write(self, text):
            self.writes += 1
            raise OSError("pipe closed")

        def flush(self):
            pass

    broken = Broken()
    log_file = tmp_path / "events.jsonl"
    observability.configure(log_file)  # also re-arms the warnings
    monkeypatch.setattr(sys, "stderr", broken)
    _emit(3)
    assert observability.flush_stderr(timeout=5)
    # 3 events + 1 warning attempt, no loop.
    assert broken.writes == 4
    assert len(log_file.read_text(encoding="utf-8").splitlines()) == 3


def test_blocked_stderr_pipe_does_not_hang_with_stderr_on(tmp_path):
    """The P0-4 probe with stderr ON: a child whose stderr is a pipe nobody
    reads emits 5,000 events and must finish, counting the dropped ones."""
    out = tmp_path / "dropped.txt"
    child = textwrap.dedent(
        f"""
        import sys
        sys.path.insert(0, {str(_SRC_DIR)!r})
        from rag_mcp import observability as o
        o.configure(None)
        for _ in range(5000):
            o.log_tool_call_event("search_docs", {{"query": "q" * 50, "project": "p"}}, None, 1, duration_ms=1.0)
        open({str(out)!r}, "w").write(str(o.stderr_dropped_events()))
        """
    )
    env = dict(os.environ)
    env.pop(observability.ENV_STDERR, None)
    env.pop(observability.ENV_LOG_PATH, None)
    proc = subprocess.Popen([sys.executable, "-c", child], stdout=subprocess.DEVNULL,
                            stderr=subprocess.PIPE, env=env)
    try:
        returncode = proc.wait(timeout=60)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()
        pytest.fail("child still running after 60 s: the stderr writer did not prevent the hang")
    finally:
        if proc.stderr:
            proc.stderr.close()
    assert returncode == 0
    assert int(out.read_text()) > 0
