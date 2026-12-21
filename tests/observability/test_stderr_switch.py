"""``RAG_OBSERVABILITY_STDERR`` turns the stderr sink off (plan item P0-4, part 1).

A client that never reads the server's stderr fills the pipe, and a blocked
write stalls every tool call. With the switch off:

  * no event and no ``[observability] WARNING`` line is written to stderr
  * the file sink and the in-process counters still get every event
  * tool calls still return their text

Values that turn it off: ``0``, ``false``, ``no``, ``off`` (any case, spaces
ignored). Unset or any other value keeps stderr on.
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
from rag_mcp.tools.helpers import ToolCall, log_tool_call

ENV = observability.ENV_STDERR


@pytest.fixture(autouse=True)
def _clean_state(monkeypatch):
    monkeypatch.delenv(observability.ENV_LOG_PATH, raising=False)
    monkeypatch.delenv(ENV, raising=False)
    observability.configure(None)
    observability.reset_counters()
    yield
    observability.configure(None)
    observability.reset_counters()


def _file_events(path: Path) -> list[dict]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]


def test_env_var_name():
    assert ENV == "RAG_OBSERVABILITY_STDERR"


def test_unset_keeps_stderr_on(capsys):
    log_tool_call("search_docs", {"query": "a"}, time.time(), 1)
    err = capsys.readouterr().err
    assert '"event":"tool_call"' in err


@pytest.mark.parametrize("value", ["0", "false", "FALSE", "No", " off ", "OFF"])
def test_off_values_silence_stderr_but_not_file_or_counters(value, monkeypatch, capsys, tmp_path):
    monkeypatch.setenv(ENV, value)
    log_file = tmp_path / "events.jsonl"
    observability.configure(log_file)

    log_tool_call("search_docs", {"query": "a"}, time.time(), 2)
    log_tool_call("search_docs", {"query": ""}, time.time(), 0, outcome="error", error="Error: empty")

    assert capsys.readouterr().err == ""
    events = _file_events(log_file)
    assert [e["outcome"] for e in events] == ["ok", "error"]
    tc = observability.get_metrics_snapshot()["tool_calls"]
    assert tc["total"] == 2 and tc["errors"] == 1


@pytest.mark.parametrize("value", ["1", "true", "yes", "on", "", "  ", "2", "disabled"])
def test_other_values_keep_stderr_on(value, monkeypatch, capsys):
    monkeypatch.setenv(ENV, value)
    log_tool_call("list_projects", {}, time.time(), 1)
    assert '"event":"tool_call"' in capsys.readouterr().err


def test_stderr_enabled_reads_the_environment_on_every_call(monkeypatch):
    assert observability.stderr_enabled()
    monkeypatch.setenv(ENV, "0")
    assert not observability.stderr_enabled()
    monkeypatch.setenv(ENV, "1")
    assert observability.stderr_enabled()


def test_toolcall_returns_text_with_stderr_off(monkeypatch, capsys):
    monkeypatch.setenv(ENV, "0")
    call = ToolCall("search_docs", {"query": "x"})
    assert call.ok(3, "three results") == "three results"
    assert call.error("Error: boom") == "Error: boom"
    assert capsys.readouterr().err == ""
    assert observability.get_metrics_snapshot()["tool_calls"]["total"] == 2


def test_warnings_are_silenced_and_still_reported_once_stderr_is_back_on(monkeypatch, capsys, tmp_path):
    # A directory as the log path makes every file append fail.
    observability.configure(tmp_path)
    monkeypatch.setenv(ENV, "0")
    log_tool_call("a", {}, time.time(), 1)
    assert capsys.readouterr().err == ""

    monkeypatch.setenv(ENV, "1")
    log_tool_call("a", {}, time.time(), 1)
    err = capsys.readouterr().err
    assert err.count("[observability] WARNING: cannot append to") == 1
    assert '"event":"tool_call"' in err


def test_blocked_stderr_pipe_does_not_hang_with_stderr_off(tmp_path):
    """The P0-4 probe: a child whose stderr is a pipe nobody reads. With the
    switch off it must finish. (With stderr on it hangs, see the plan.)"""
    child = textwrap.dedent(
        f"""
        import sys
        sys.path.insert(0, {str(_SRC_DIR)!r})
        from rag_mcp import observability as o
        o.configure(None)
        for _ in range(5000):
            o.log_tool_call_event("search_docs", {{"query": "q" * 50, "project": "p"}}, None, 1, duration_ms=1.0)
        """
    )
    env = dict(os.environ, **{ENV: "0"})
    env.pop(observability.ENV_LOG_PATH, None)
    proc = subprocess.Popen(
        [sys.executable, "-c", child],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        env=env,
    )
    try:
        returncode = proc.wait(timeout=60)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()
        pytest.fail("child still running after 60 s with RAG_OBSERVABILITY_STDERR=0")
    finally:
        if proc.stderr:
            proc.stderr.close()
    assert returncode == 0
