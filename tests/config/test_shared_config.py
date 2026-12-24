"""config.yaml shared by several rag-mcp processes: the atomic write and the
lock of config_lock, ConfigLoader.update and ToolContext.refresh_config.
"""

import errno
import os
import re
import subprocess
import sys
import textwrap
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from rag_mcp import _indexer, config_lock, observability
from rag_mcp.config_lock import ConfigLockTimeout, file_stamp, lock_path
from rag_mcp.config_loader import (
    ConfigLoader,
    ProjectConfig,
    SourcePattern,
    append_source,
    find_project,
    put_project,
)
from rag_mcp.tools import ToolContext, helpers, management
from rag_mcp.tools.helpers import ToolCall, guard_tool

_SRC = Path(__file__).resolve().parent.parent.parent / "src"


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    project = tmp_path / "alpha"
    project.mkdir()
    (project / "README.md").write_text("# Alpha\n", encoding="utf-8")
    cfg = tmp_path / "config.yaml"
    cfg.write_text(
        "embedding:\n  model: m\n"
        "reranker:\n  enabled: false\n"
        f"storage:\n  path: '{(tmp_path / 'data').as_posix()}'\n  collection_prefix: rag\n"
        "projects:\n"
        f"- name: alpha\n  base_path: '{project.as_posix()}'\n  sources:\n"
        "  - pattern: '**/*.md'\n    type: documentation\n    description: Docs\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("RAG_CONFIG_PATH", str(cfg))
    monkeypatch.delenv("RAG_DATA_PATH", raising=False)
    monkeypatch.setenv("RAG_OBSERVABILITY_STDERR", "0")
    yield tmp_path
    observability.configure(None)


def _project(tmp_path: Path, name: str) -> ProjectConfig:
    return ProjectConfig(name=name, description="", base_path=tmp_path.as_posix(), sources=[])


def _patterns(cfg: Path, project: str) -> list[str]:
    return [s.pattern for s in find_project(ConfigLoader(cfg).load(), project).sources]


def _ctx(loader: ConfigLoader) -> ToolContext:
    return ToolContext(
        config=loader.load(),
        loader=loader,
        store=MagicMock(),
        embedding_gen=MagicMock(),
        ensure_model_loaded=MagicMock(),
        reindex_in_progress=lambda: False,
        indexing_cancelled=lambda: False,
        set_indexing_cancelled=MagicMock(),
    )


# ---------------------------------------------------------------------------
# The write
# ---------------------------------------------------------------------------


def test_a_failed_write_keeps_the_old_file(workspace, monkeypatch):
    cfg = workspace / "config.yaml"
    before = cfg.read_bytes()

    def broken_replace(src, dst):
        raise OSError(errno.EIO, "simulated failure")

    with monkeypatch.context() as patched:
        patched.setattr(config_lock.os, "replace", broken_replace)
        with pytest.raises(OSError, match="simulated failure"):
            ConfigLoader(cfg).update(put_project(_project(workspace, "beta")))

    assert cfg.read_bytes() == before
    # No temporary file and no lock left behind.
    assert sorted(p.name for p in workspace.iterdir()) == ["alpha", "config.yaml"]


def test_a_change_that_changes_nothing_does_not_write(workspace):
    cfg = workspace / "config.yaml"
    stamp = file_stamp(cfg)
    ConfigLoader(cfg).update(append_source("alpha", SourcePattern(pattern="**/*.md", type="documentation")))
    assert file_stamp(cfg) == stamp


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX permissions")
def test_a_write_keeps_the_permissions(workspace):
    cfg = workspace / "config.yaml"
    cfg.chmod(0o640)
    ConfigLoader(cfg).update(put_project(_project(workspace, "beta")))
    assert cfg.stat().st_mode & 0o777 == 0o640


# ---------------------------------------------------------------------------
# Changes from several processes
# ---------------------------------------------------------------------------


def test_indexer_add_project_then_server_add_pattern_keeps_both(workspace, monkeypatch):
    """The server read config.yaml before the indexer added a project. Its
    add_pattern writes from the file, not from its old copy."""
    cfg = workspace / "config.yaml"
    ctx = _ctx(ConfigLoader(cfg))
    management._ctx = ctx
    helpers.set_before_tool(None)  # keep the server's old copy until it writes

    other = workspace / "beta"
    other.mkdir()
    (other / "notes.md").write_text("# Notes\n", encoding="utf-8")
    monkeypatch.setattr(sys, "argv", ["indexer", "--add-project", "--name", "beta", "--path", str(other)])
    _indexer.main(repo_root=None)

    assert [p.name for p in ctx.config.projects] == ["alpha"]
    text = management._add_pattern_sync("alpha", "notes/**/*.txt", "documentation")
    assert text.startswith("Pattern saved to config"), text

    on_disk = ConfigLoader(cfg).load()
    assert [p.name for p in on_disk.projects] == ["alpha", "beta"]
    assert _patterns(cfg, "alpha") == ["**/*.md", "notes/**/*.txt"]
    assert [p.name for p in ctx.config.projects] == ["alpha", "beta"]


_WRITER = textwrap.dedent(
    """
    import sys
    from pathlib import Path
    sys.path.insert(0, sys.argv[3])
    from rag_mcp.config_loader import ConfigLoader, SourcePattern, append_source
    loader = ConfigLoader(Path(sys.argv[1]))
    for i in range(20):
        loader.update(append_source("alpha", SourcePattern(pattern=f"{sys.argv[2]}/{i}/*.md", type="documentation")))
    """
)


def test_two_processes_with_twenty_changes_each_keep_all_forty(workspace):
    cfg = workspace / "config.yaml"
    script = workspace / "writer.py"
    script.write_text(_WRITER, encoding="utf-8")
    writers = [
        subprocess.Popen(
            [sys.executable, str(script), str(cfg), tag, str(_SRC)],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        for tag in ("one", "two")
    ]
    for writer in writers:
        _, err = writer.communicate(timeout=120)
        assert writer.returncode == 0, err

    patterns = _patterns(cfg, "alpha")
    assert len(patterns) == 41
    for tag in ("one", "two"):
        assert [p for p in patterns if p.startswith(f"{tag}/")] == [f"{tag}/{i}/*.md" for i in range(20)]
    assert not lock_path(cfg).exists()


# ---------------------------------------------------------------------------
# The server reloads the project list
# ---------------------------------------------------------------------------


def _project_names_tool(ctx: ToolContext):
    @guard_tool
    def names() -> str:
        call = ToolCall("names", {})
        return call.ok(0, ",".join(p.name for p in ctx.config.projects))

    return names


def test_the_server_sees_a_project_another_process_added(workspace, capsys):
    cfg = workspace / "config.yaml"
    ctx = _ctx(ConfigLoader(cfg))
    helpers.set_before_tool(ctx.refresh_config)
    names = _project_names_tool(ctx)
    assert names() == "alpha"

    ConfigLoader(cfg).update(put_project(_project(workspace, "beta")))

    assert names() == "alpha,beta"
    assert "project list reloaded (2 projects)" in capsys.readouterr().err
    # Read once: the next tool finds the file unchanged.
    assert names() == "alpha,beta"
    assert "reloaded" not in capsys.readouterr().err


def test_the_reload_runs_after_a_tool_call_that_never_finished(workspace):
    """A ToolCall created outside guard_tool and never finished leaves
    _current_call set. The next tool still checks config.yaml."""
    cfg = workspace / "config.yaml"
    ctx = _ctx(ConfigLoader(cfg))
    helpers.set_before_tool(ctx.refresh_config)
    names = _project_names_tool(ctx)
    token = helpers._current_call.set(ToolCall("unfinished", {}))
    try:
        ConfigLoader(cfg).update(put_project(_project(workspace, "beta")))
        assert names() == "alpha,beta"
    finally:
        helpers._current_call.reset(token)


def test_a_nested_tool_does_not_check_again():
    checks = []
    helpers.set_before_tool(lambda: checks.append(1))

    @guard_tool
    def inner() -> str:
        return ToolCall("inner", {}).ok(0, "inner")

    @guard_tool
    def outer() -> str:
        call = ToolCall("outer", {})
        return call.ok(0, inner())

    assert outer() == "inner"
    assert checks == [1]


def test_concurrent_tool_threads_keep_every_change_and_the_last_list(workspace):
    """Server tools run in worker threads: each writes from the file, and the
    project list in memory ends as the file."""
    import threading

    cfg = workspace / "config.yaml"
    ctx = _ctx(ConfigLoader(cfg))
    helpers.set_before_tool(ctx.refresh_config)

    @guard_tool
    def add_one(i: int) -> str:
        call = ToolCall("add_one", {})
        ctx.loader.update(put_project(_project(workspace, f"p{i}")), into=ctx.config)
        return call.ok(0, "")

    threads = [threading.Thread(target=add_one, args=(i,)) for i in range(10)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)

    on_disk = sorted(p.name for p in ConfigLoader(cfg).load().projects)
    assert on_disk == sorted(["alpha"] + [f"p{i}" for i in range(10)])
    assert sorted(p.name for p in ctx.config.projects) == on_disk


def test_a_model_change_asks_for_a_restart_and_keeps_the_project_list(workspace, capsys):
    cfg = workspace / "config.yaml"
    ctx = _ctx(ConfigLoader(cfg))
    other = ConfigLoader(cfg)

    def new_model_and_project(config):
        config.embedding.model = "other-model"
        put_project(_project(workspace, "beta"))(config)

    other.update(new_model_and_project)
    ctx.refresh_config()

    assert [p.name for p in ctx.config.projects] == ["alpha"]
    assert ctx.config.embedding.model == "m"
    err = capsys.readouterr().err
    assert "changed (embedding). Restart the server to use the change." in err


def test_a_storage_path_resolved_at_startup_is_not_a_change(workspace):
    """The server replaces storage.path with the resolved directory
    (paths.apply_storage_path): the value in the file is the same."""
    from rag_mcp.paths import apply_storage_path

    cfg = workspace / "config.yaml"
    ctx = _ctx(ConfigLoader(cfg))
    apply_storage_path(ctx.config.storage, None)
    ConfigLoader(cfg).update(put_project(_project(workspace, "beta")))
    ctx.refresh_config()
    assert [p.name for p in ctx.config.projects] == ["alpha", "beta"]


# ---------------------------------------------------------------------------
# The lock
# ---------------------------------------------------------------------------


def test_a_lock_left_by_a_dead_process_is_taken_over(workspace, capsys):
    cfg = workspace / "config.yaml"
    lock = lock_path(cfg)
    lock.write_text("pid 1 on old-host since 2020-01-01 00:00:00", encoding="utf-8")
    old = time.time() - 2 * config_lock.LOCK_STALE_SECONDS
    os.utime(lock, (old, old))

    ConfigLoader(cfg).update(put_project(_project(workspace, "beta")))

    assert [p.name for p in ConfigLoader(cfg).load().projects] == ["alpha", "beta"]
    assert not lock.exists()
    assert "Taking over the lock" in capsys.readouterr().err


def test_a_held_lock_makes_the_other_writer_wait_then_fail(workspace):
    cfg = workspace / "config.yaml"
    before = cfg.read_bytes()
    with config_lock.config_lock(cfg):
        with pytest.raises(ConfigLockTimeout, match="is locked by another rag-mcp process") as info:
            with config_lock.config_lock(cfg, wait_seconds=0.2):
                pass
    assert str(lock_path(cfg)) in str(info.value)
    assert f"pid {os.getpid()}" in str(info.value)
    assert cfg.read_bytes() == before
    assert not lock_path(cfg).exists()


def _age(path: Path, seconds: float) -> None:
    old = time.time() - seconds
    os.utime(path, (old, old))


def test_a_lock_replaced_after_the_first_age_check_is_not_deleted(workspace, monkeypatch):
    """The race of two takers: the lock looked abandoned at the first check,
    then another process took it over. The second check, made with the
    breaker file, sees the new lock and leaves it."""
    lock = lock_path(workspace / "config.yaml")
    lock.write_text("pid 2 on other since now, id 0000beef", encoding="utf-8")  # the new lock
    real_stat = config_lock.os.stat
    calls = []

    def stat(path, *args, **kwargs):
        if Path(path) == lock and not calls:
            calls.append(1)
            return SimpleNamespace(st_mtime=time.time() - 2 * config_lock.LOCK_STALE_SECONDS)
        return real_stat(path, *args, **kwargs)

    monkeypatch.setattr(config_lock.os, "stat", stat)
    assert config_lock._take_over_stale(lock, config_lock.LOCK_STALE_SECONDS) is False
    monkeypatch.undo()
    assert lock.read_text(encoding="utf-8") == "pid 2 on other since now, id 0000beef"
    assert not config_lock.breaker_path(lock).exists()


def test_a_breaker_held_by_another_process_blocks_the_take_over(workspace):
    lock = lock_path(workspace / "config.yaml")
    lock.write_text("pid 1 on old-host since 2020-01-01 00:00:00", encoding="utf-8")
    _age(lock, 2 * config_lock.LOCK_STALE_SECONDS)
    breaker = config_lock.breaker_path(lock)
    breaker.write_text("", encoding="utf-8")
    assert config_lock._take_over_stale(lock, config_lock.LOCK_STALE_SECONDS) is False
    assert lock.exists() and breaker.exists()


def test_an_abandoned_breaker_is_deleted_and_the_lock_taken_over(workspace, capsys):
    cfg = workspace / "config.yaml"
    lock = lock_path(cfg)
    lock.write_text("pid 1 on old-host since 2020-01-01 00:00:00", encoding="utf-8")
    _age(lock, 2 * config_lock.LOCK_STALE_SECONDS)
    breaker = config_lock.breaker_path(lock)
    breaker.write_text("", encoding="utf-8")
    _age(breaker, 2 * config_lock.LOCK_STALE_SECONDS)

    ConfigLoader(cfg).update(put_project(_project(workspace, "beta")))

    assert [p.name for p in ConfigLoader(cfg).load().projects] == ["alpha", "beta"]
    assert not lock.exists() and not breaker.exists()
    assert capsys.readouterr().err.count("Taking over the lock") == 1


_TAKERS = textwrap.dedent(
    """
    import sys
    from pathlib import Path
    sys.path.insert(0, sys.argv[3])
    from rag_mcp.config_loader import ConfigLoader, SourcePattern, append_source
    loader = ConfigLoader(Path(sys.argv[1]))
    for i in range(10):
        loader.update(append_source("alpha", SourcePattern(pattern=f"{sys.argv[2]}/{i}/*.md", type="documentation")))
    """
)


def test_four_processes_on_an_abandoned_lock_take_it_over_once(workspace):
    cfg = workspace / "config.yaml"
    lock = lock_path(cfg)
    lock.write_text("pid 1 on old-host since 2020-01-01 00:00:00", encoding="utf-8")
    _age(lock, 2 * config_lock.LOCK_STALE_SECONDS)
    script = workspace / "takers.py"
    script.write_text(_TAKERS, encoding="utf-8")
    runs = [
        subprocess.Popen(
            [sys.executable, str(script), str(cfg), tag, str(_SRC)],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        for tag in ("a", "b", "c", "d")
    ]
    errors = ""
    for run in runs:
        _, err = run.communicate(timeout=120)
        assert run.returncode == 0, err
        errors += err

    assert len(_patterns(cfg, "alpha")) == 1 + 40
    assert errors.count("Taking over the lock") == 1
    assert not lock.exists() and not config_lock.breaker_path(lock).exists()


def test_a_lock_taken_over_while_held_is_left_in_place(workspace, capsys):
    cfg = workspace / "config.yaml"
    lock = lock_path(cfg)
    with config_lock.config_lock(cfg):
        own = lock.read_text(encoding="utf-8")
        assert re.fullmatch(rf"pid {os.getpid()} on .+ since .+, id [0-9a-f]{{8}}", own)
        lock.write_text("pid 5678 on other since later, id 9b1e77a2", encoding="utf-8")
    assert lock.read_text(encoding="utf-8") == "pid 5678 on other since later, id 9b1e77a2"
    assert (
        f"[config] The lock {lock.as_posix()} was taken over by another rag-mcp process while "
        f"this one held it (now: pid 5678 on other since later, id 9b1e77a2). It was left in place."
    ) in capsys.readouterr().err


def test_a_lock_that_cannot_be_read_on_release_is_deleted(workspace, monkeypatch):
    cfg = workspace / "config.yaml"
    lock = lock_path(cfg)
    real_read = Path.read_text

    def read_text(self, *args, **kwargs):
        if self == lock:
            raise PermissionError("in use")
        return real_read(self, *args, **kwargs)

    with config_lock.config_lock(cfg):
        monkeypatch.setattr(Path, "read_text", read_text)
    monkeypatch.undo()
    assert not lock.exists()
