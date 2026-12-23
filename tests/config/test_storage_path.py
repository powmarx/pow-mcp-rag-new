"""One rule for the ChromaDB storage directory (paths.resolve_storage_path).

Order: RAG_DATA_PATH, then an absolute storage.path, then a relative or empty
one, resolved against the repository root for server.py and indexer.py and
replaced by the XDG data directory for the rag-mcp command. Saving the config
writes back the value that was read, never the resolved directory.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from rag_mcp import paths
from rag_mcp.config_loader import ConfigLoader, StorageConfig

_REPO = Path(__file__).resolve().parent.parent.parent


@pytest.fixture(autouse=True)
def _no_data_env(monkeypatch, tmp_path):
    monkeypatch.delenv("RAG_DATA_PATH", raising=False)
    # Keep the XDG default inside the test directory on every platform.
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg"))


def _abs(tmp_path: Path, name: str) -> str:
    return str(tmp_path / name)


# ---------------------------------------------------------------------------
# resolve_storage_path
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("repo", [True, False], ids=["repo", "package"])
def test_env_comes_first(tmp_path, monkeypatch, repo):
    monkeypatch.setenv("RAG_DATA_PATH", _abs(tmp_path, "env"))
    root = tmp_path / "repo" if repo else None
    for configured in ("./data", "", None, _abs(tmp_path, "abs")):
        assert paths.resolve_storage_path(configured, root) == tmp_path / "env"


@pytest.mark.parametrize("repo", [True, False], ids=["repo", "package"])
def test_absolute_config_value_is_used(tmp_path, repo):
    root = tmp_path / "repo" if repo else None
    assert paths.resolve_storage_path(_abs(tmp_path, "abs"), root) == tmp_path / "abs"


@pytest.mark.parametrize(
    "configured, expected",
    [("./data", "data"), ("data", "data"), ("./other/db", "other/db"), ("", "data"), (None, "data"), ("  ", "data")],
)
def test_repo_entry_resolves_against_repo_root(tmp_path, configured, expected):
    root = tmp_path / "repo"
    assert paths.resolve_storage_path(configured, root) == root / expected


@pytest.mark.parametrize("configured", ["./data", "./other/db", "", None])
def test_package_entry_uses_the_xdg_data_dir(tmp_path, configured):
    assert paths.resolve_storage_path(configured) == tmp_path / "xdg" / "rag-mcp"
    assert paths.resolve_storage_path(configured) == paths.default_data_path()


def test_blank_env_is_ignored(tmp_path, monkeypatch):
    monkeypatch.setenv("RAG_DATA_PATH", "   ")
    assert paths.resolve_storage_path(_abs(tmp_path, "abs")) == tmp_path / "abs"


# ---------------------------------------------------------------------------
# apply_storage_path and storage_override_note
# ---------------------------------------------------------------------------


def test_apply_keeps_the_configured_value_and_is_idempotent(tmp_path):
    storage = StorageConfig(path="./data")
    root = tmp_path / "repo"
    assert paths.apply_storage_path(storage, root) == root / "data"
    assert storage.path == str(root / "data")
    assert storage.configured_path == "./data"
    paths.apply_storage_path(storage, root)
    assert storage.path == str(root / "data")
    assert storage.configured_path == "./data"


def test_configured_path_does_not_change_equality():
    a, b = StorageConfig(path="x"), StorageConfig(path="x")
    a.configured_path = "./data"
    assert a == b


def test_note_only_when_env_replaces_a_different_absolute_value(tmp_path, monkeypatch):
    def note(configured: str) -> str | None:
        storage = StorageConfig(path=configured)
        paths.apply_storage_path(storage)
        return paths.storage_override_note(storage)

    assert note(_abs(tmp_path, "abs")) is None  # no env
    monkeypatch.setenv("RAG_DATA_PATH", _abs(tmp_path, "env"))
    assert note("./data") is None  # relative: the env var replaces only the default
    assert note("") is None
    assert note(_abs(tmp_path, "env")) is None  # same directory
    assert note(_abs(tmp_path, "abs")) == (
        f"[startup] Storage: {tmp_path / 'env'} (RAG_DATA_PATH; config.yaml storage.path "
        f"{tmp_path / 'abs'} is ignored)"
    )


# ---------------------------------------------------------------------------
# ConfigLoader.save writes the configured value back
# ---------------------------------------------------------------------------


def _config_file(tmp_path: Path, storage_path: str) -> Path:
    cfg = tmp_path / "config.yaml"
    cfg.write_text(
        yaml.safe_dump(
            {
                "embedding": {"model": "m"},
                "reranker": {"enabled": False},
                "storage": {"path": storage_path, "collection_prefix": "rag"},
                "projects": [],
            }
        ),
        encoding="utf-8",
    )
    return cfg


@pytest.mark.parametrize("value", ["./data", "", "ABSOLUTE"])
@pytest.mark.parametrize("repo", [True, False], ids=["repo", "package"])
def test_save_writes_back_the_value_read(tmp_path, value, repo):
    if value == "ABSOLUTE":
        value = _abs(tmp_path, "abs")
    cfg = _config_file(tmp_path, value)
    loader = ConfigLoader(cfg)
    config = loader.load()
    paths.apply_storage_path(config.storage, tmp_path / "repo" if repo else None)
    assert Path(config.storage.path).is_absolute()

    loader.save(config)
    assert yaml.safe_load(cfg.read_text(encoding="utf-8"))["storage"]["path"] == value


def test_save_without_apply_writes_path(tmp_path):
    """Tools that never resolve the path still round-trip the loaded value."""
    cfg = _config_file(tmp_path, "./data")
    loader = ConfigLoader(cfg)
    loader.save(loader.load())
    assert yaml.safe_load(cfg.read_text(encoding="utf-8"))["storage"]["path"] == "./data"


# ---------------------------------------------------------------------------
# Entry points
# ---------------------------------------------------------------------------


def test_indexer_py_resolves_against_its_own_directory_not_the_cwd(tmp_path):
    """indexer.py used to open ./data under the current directory."""
    app = tmp_path / "app"
    app.mkdir()
    shutil.copy(_REPO / "indexer.py", app / "indexer.py")
    cwd = tmp_path / "elsewhere"
    cwd.mkdir()
    cfg = _config_file(tmp_path, "./data")
    env = {
        k: v for k, v in os.environ.items()
        if k not in ("RAG_DATA_PATH", "RAG_OBSERVABILITY_LOG_PATH")
    }
    env.update(
        RAG_CONFIG_PATH=str(cfg),
        PYTHONPATH=str(_REPO / "src"),
        HF_HUB_OFFLINE="1",
        RAG_OBSERVABILITY_STDERR="0",
    )
    run = subprocess.run(
        [sys.executable, str(app / "indexer.py"), "--list-projects"],
        cwd=cwd, env=env, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=180,
    )
    assert run.returncode == 0, run.stdout + run.stderr
    assert (app / "data" / "chroma.sqlite3").exists()
    assert not (cwd / "data").exists()
    assert yaml.safe_load(cfg.read_text(encoding="utf-8"))["storage"]["path"] == "./data"


def test_entry_points_use_the_single_rule():
    """Every entry point resolves storage.path through paths.apply_storage_path:
    server.py and indexer.py with their own directory, the package without it."""
    server = (_REPO / "server.py").read_text(encoding="utf-8")
    indexer = (_REPO / "indexer.py").read_text(encoding="utf-8")
    inline_server = (_REPO / "src/rag_mcp/_server.py").read_text(encoding="utf-8")
    inline_indexer = (_REPO / "src/rag_mcp/_indexer.py").read_text(encoding="utf-8")

    assert "apply_storage_path(config.storage, SCRIPT_DIR)" in server
    assert indexer.count("config = loader.load()") == indexer.count(
        "apply_storage_path(config.storage, SCRIPT_DIR)"
    ) == 7
    assert "apply_storage_path(config.storage)" in inline_server
    assert "apply_storage_path(config.storage)" in inline_indexer
    for text in (server, indexer, inline_server, inline_indexer):
        assert "is_absolute()" not in text


def test_docker_image_sets_rag_data_path():
    dockerfile = (_REPO / "Dockerfile").read_text(encoding="utf-8")
    assert "RAG_DATA_PATH=/app/data" in dockerfile
