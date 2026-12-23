"""One server implementation (rag_mcp._server) behind both entry points.

* server.py of the repository root only calls ``main(repo_root=...)``: no
  logic of its own, and the package never runs it back (no recursion)
* ``rag-mcp serve`` and ``python server.py`` register the same tools
* the server does not re-index by default. ``--reindex`` starts the
  background model load and re-index, ``--no-reindex`` is accepted
* a failed model load never leaves a caller waiting
* config: <repo_root>/config/config.yaml for server.py, the per-user config
  for rag-mcp, RAG_CONFIG_PATH for both
"""
from __future__ import annotations

import ast
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from rag_mcp import _server, observability
from rag_mcp.embedding_generator import EmbeddingGenerator

_REPO = Path(__file__).resolve().parent.parent.parent


def _write_config(path: Path, data_dir: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "embedding:\n  model: m\n"
        "reranker:\n  enabled: false\n"
        f"storage:\n  path: '{data_dir.as_posix()}'\n  collection_prefix: rag\n"
        "projects: []\n",
        encoding="utf-8",
    )
    return path


@pytest.fixture
def config_env(tmp_path, monkeypatch):
    cfg = _write_config(tmp_path / "config.yaml", tmp_path / "data")
    monkeypatch.setenv("RAG_CONFIG_PATH", str(cfg))
    monkeypatch.delenv("RAG_DATA_PATH", raising=False)
    monkeypatch.setenv("RAG_OBSERVABILITY_STDERR", "0")
    yield cfg
    observability.configure(None)


@pytest.fixture
def fake_model(monkeypatch):
    loads = []

    def load(self):
        loads.append(self.model_name if hasattr(self, "model_name") else "m")
        self.model = object()

    monkeypatch.setattr(EmbeddingGenerator, "load", load)
    return loads


# ---------------------------------------------------------------------------
# The repository shim
# ---------------------------------------------------------------------------


def test_root_server_py_only_calls_the_package_main():
    tree = ast.parse((_REPO / "server.py").read_text(encoding="utf-8"))
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported |= {a.name for a in node.names}
        elif isinstance(node, ast.ImportFrom):
            imported |= {f"{node.module}.{a.name}" for a in node.names}
    assert imported == {"sys", "pathlib.Path", "rag_mcp._server.main"}
    calls = [n for n in ast.walk(tree) if isinstance(n, ast.Call) and getattr(n.func, "id", None) == "main"]
    assert len(calls) == 1 and [k.arg for k in calls[0].keywords] == ["repo_root"]


def test_the_package_never_runs_a_root_script():
    source = (_REPO / "src/rag_mcp/_server.py").read_text(encoding="utf-8")
    assert "runpy" not in source
    assert "find_server_script" not in source
    cli = (_REPO / "src/rag_mcp/cli.py").read_text(encoding="utf-8")
    assert "find_server_script" not in cli


def _list_tools(command: list[str], cfg: Path) -> str:
    env = {k: v for k, v in os.environ.items() if k not in ("RAG_DATA_PATH",)}
    env.update(RAG_CONFIG_PATH=str(cfg), RAG_OBSERVABILITY_STDERR="0", HF_HUB_OFFLINE="1",
               PYTHONPATH=str(_REPO / "src"))
    run = subprocess.run(
        command, cwd=_REPO, env=env, capture_output=True, text=True, encoding="utf-8",
        errors="replace", timeout=120,
    )
    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.startswith("Available tools:"), run.stdout
    return run.stdout


def test_server_py_and_rag_mcp_serve_list_the_same_tools(tmp_path):
    """Ends without recursion, and both entry points register the same tools.
    --list-tools loads no model, so this needs no model download."""
    cfg = _write_config(tmp_path / "config.yaml", tmp_path / "data")
    root = _list_tools([sys.executable, str(_REPO / "server.py"), "--list-tools"], cfg)
    package = _list_tools([sys.executable, "-m", "rag_mcp.cli", "serve", "--list-tools"], cfg)
    assert root == package
    assert "  - search_code(" in root


# ---------------------------------------------------------------------------
# Config of each entry point
# ---------------------------------------------------------------------------


def test_repo_root_reads_the_checkout_config(tmp_path, monkeypatch, fake_model):
    monkeypatch.delenv("RAG_CONFIG_PATH", raising=False)
    monkeypatch.delenv("RAG_DATA_PATH", raising=False)
    monkeypatch.setenv("RAG_OBSERVABILITY_STDERR", "0")
    repo = tmp_path / "repo"
    _write_config(repo / "config" / "config.yaml", tmp_path / "data")
    try:
        server = _server.build_server([], repo_root=repo)
    finally:
        observability.configure(None)
    assert server.config_path == repo / "config" / "config.yaml"


def test_without_repo_root_the_per_user_config_is_read(tmp_path, monkeypatch, fake_model):
    monkeypatch.delenv("RAG_CONFIG_PATH", raising=False)
    monkeypatch.delenv("RAG_DATA_PATH", raising=False)
    monkeypatch.setenv("RAG_OBSERVABILITY_STDERR", "0")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    user_cfg = _write_config(tmp_path / "xdg" / "rag-mcp" / "config.yaml", tmp_path / "data")
    try:
        server = _server.build_server([])
    finally:
        observability.configure(None)
    assert server.config_path == user_cfg


def test_rag_config_path_wins_for_both(config_env, tmp_path, fake_model):
    for repo_root in (tmp_path / "repo", None):
        assert _server.build_server([], repo_root=repo_root).config_path == config_env


# ---------------------------------------------------------------------------
# Re-index flags
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("argv", [[], ["--no-reindex"]], ids=["default", "no-reindex"])
def test_no_reindex_by_default_and_the_model_loads_before_the_event_loop(config_env, fake_model, capsys, argv):
    server = _server.build_server(argv)
    err = capsys.readouterr().err
    assert server.embedding_gen.model is not None
    assert fake_model == ["m"]
    assert "[startup] Auto-reindex off (pass --reindex to re-index changed files at startup)" in err
    assert "[startup] Model ready" in err
    assert "Background reindex scheduled" not in err
    assert server.reindex_thread is None


def test_reindex_flag_loads_and_reindexes_in_the_background(config_env, fake_model, capsys):
    server = _server.build_server(["--reindex"])
    thread = server.reindex_thread
    thread.join(timeout=60)
    assert not thread.is_alive()
    err = capsys.readouterr().err
    assert "[startup] Background reindex scheduled (waiting for model)" in err
    assert "[reindex] Done: up to date" in err
    assert server.embedding_gen.model is not None and fake_model == ["m"]
    assert server.reindex_in_progress is False


# ---------------------------------------------------------------------------
# A failed model load
# ---------------------------------------------------------------------------


def _failing_load(self):
    raise OSError("boom")


def test_failed_background_load_does_not_leave_callers_waiting(config_env, monkeypatch, capsys):
    monkeypatch.setattr(EmbeddingGenerator, "load", _failing_load)
    server = _server.build_server(["--reindex"])
    assert server.model_ready.wait(timeout=30), "the background load never signalled"
    assert isinstance(server.model_error, OSError)
    err = capsys.readouterr().err
    assert "[fatal] Embedding model m failed to load: boom" in err
    assert "[reindex]" not in err, "no re-index without a model"

    outcome = {}

    def call():
        try:
            server.ensure_model_loaded()
        except OSError as exc:
            outcome["error"] = exc

    caller = threading.Thread(target=call)
    caller.start()
    caller.join(timeout=10)
    assert not caller.is_alive(), "ensure_model_loaded hung after a failed load"
    assert str(outcome["error"]) == "boom"


def test_a_later_call_retries_the_load(config_env, monkeypatch):
    monkeypatch.setattr(EmbeddingGenerator, "load", _failing_load)
    server = _server.build_server(["--reindex"])
    assert server.model_ready.wait(timeout=30)
    monkeypatch.setattr(EmbeddingGenerator, "load", lambda self: setattr(self, "model", object()))
    server.ensure_model_loaded()
    assert server.embedding_gen.model is not None


def test_failed_load_at_startup_exits_with_a_fatal_line(config_env, monkeypatch, capsys):
    monkeypatch.setattr(EmbeddingGenerator, "load", _failing_load)
    with pytest.raises(SystemExit) as excinfo:
        _server.build_server([])
    assert excinfo.value.code == 1
    assert "[fatal] Embedding model m failed to load: boom" in capsys.readouterr().err


def test_background_threads_are_named_for_the_test_teardown(config_env, fake_model):
    """tests/conftest.py waits for rag-mcp-* threads after each test."""
    plain = _server.build_server([])
    assert plain.status_thread.name == "rag-mcp-index-status"
    plain.status_thread.join(timeout=30)
    reindexing = _server.build_server(["--reindex"])
    assert reindexing.reindex_thread.name == "rag-mcp-reindex"
    reindexing.reindex_thread.join(timeout=30)


def test_a_config_error_exits_with_a_fatal_line(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("RAG_CONFIG_PATH", str(tmp_path / "missing.yaml"))
    with pytest.raises(SystemExit) as excinfo:
        _server.build_server([])
    assert excinfo.value.code == 1
    assert capsys.readouterr().err.startswith("[fatal] Failed to load config:")
