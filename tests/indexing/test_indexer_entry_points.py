"""One indexer implementation (rag_mcp._indexer) behind both entry points.

* indexer.py of the repository root only calls ``main(repo_root=...)``
* ``python indexer.py`` and ``rag-mcp index`` give the same output
* --help works without a config
* the command suggested after --add-project follows the entry point
* config and model errors end with a message and status 1
* --estimate and --convert-pdfs print what the old root indexer printed
"""
from __future__ import annotations

import ast
import os
import subprocess
import sys
from pathlib import Path

import pytest

from rag_mcp import _indexer, observability
from rag_mcp.embedding_generator import EmbeddingGenerator

_REPO = Path(__file__).resolve().parent.parent.parent


def _flat(text: str) -> str:
    """rich wraps lines at 80 columns without a terminal."""
    return " ".join(text.split())


def _squeezed(text: str) -> str:
    """No whitespace at all: rich also breaks long paths in the middle."""
    return "".join(text.split())


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    project = tmp_path / "proj"
    project.mkdir()
    (project / "README.md").write_text("# Proj\n\nSome text.\n", encoding="utf-8")
    cfg = tmp_path / "config.yaml"
    cfg.write_text(
        "embedding:\n  model: m\n"
        "reranker:\n  enabled: false\n"
        f"storage:\n  path: '{(tmp_path / 'data').as_posix()}'\n  collection_prefix: rag\n"
        "projects:\n"
        f"- name: proj\n  base_path: '{project.as_posix()}'\n  sources:\n"
        "  - pattern: '**/*.md'\n    type: documentation\n    description: Docs\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("RAG_CONFIG_PATH", str(cfg))
    monkeypatch.delenv("RAG_DATA_PATH", raising=False)
    monkeypatch.setenv("RAG_OBSERVABILITY_STDERR", "0")
    yield tmp_path
    observability.configure(None)


def _run(monkeypatch, *argv, repo_root=None):
    monkeypatch.setattr(sys, "argv", ["indexer", *argv])
    _indexer.main(repo_root=repo_root)


# ---------------------------------------------------------------------------
# The repository shim
# ---------------------------------------------------------------------------


def test_root_indexer_py_only_calls_the_package_main():
    tree = ast.parse((_REPO / "indexer.py").read_text(encoding="utf-8"))
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported |= {a.name for a in node.names}
        elif isinstance(node, ast.ImportFrom):
            imported |= {f"{node.module}.{a.name}" for a in node.names}
    assert imported == {"sys", "pathlib.Path", "rag_mcp._indexer.main"}
    calls = [n for n in ast.walk(tree) if isinstance(n, ast.Call) and getattr(n.func, "id", None) == "main"]
    assert len(calls) == 1 and [k.arg for k in calls[0].keywords] == ["repo_root"]


def test_the_package_never_runs_a_root_script():
    source = (_REPO / "src/rag_mcp/_indexer.py").read_text(encoding="utf-8")
    assert "runpy" not in source and "_run_inline" not in source


def _cli(command: list[str], env_extra: dict[str, str]) -> subprocess.CompletedProcess:
    env = {k: v for k, v in os.environ.items() if k not in ("RAG_DATA_PATH",)}
    env.update(RAG_OBSERVABILITY_STDERR="0", HF_HUB_OFFLINE="1", PYTHONPATH=str(_REPO / "src"), **env_extra)
    return subprocess.run(
        command, cwd=_REPO, env=env, capture_output=True, text=True, encoding="utf-8",
        errors="replace", timeout=180,
    )


def test_indexer_py_and_rag_mcp_index_give_the_same_list(workspace):
    """Same output, except the indexer command each one shows (rag_mcp.commands)."""
    env = {"RAG_CONFIG_PATH": os.environ["RAG_CONFIG_PATH"]}
    root = _cli([sys.executable, str(_REPO / "indexer.py"), "--list-projects"], env)
    package = _cli([sys.executable, "-m", "rag_mcp.cli", "index", "--list-projects"], env)
    assert root.returncode == package.returncode == 0, root.stderr + package.stderr
    checkout = f"{Path(sys.executable).as_posix()} {(_REPO / 'indexer.py').as_posix()}"
    assert root.stdout == package.stdout.replace("`rag-mcp index`", f"`{checkout}`")
    assert "No projects indexed yet. Run `rag-mcp index` to index your projects." in package.stdout


@pytest.mark.parametrize("command", [["indexer.py"], ["-m", "rag_mcp.cli", "index"]], ids=["root", "rag-mcp"])
def test_help_works_without_a_config(tmp_path, command):
    if command == ["indexer.py"]:
        command = [str(_REPO / "indexer.py")]
    run = _cli([sys.executable, *command, "--help"], {"RAG_CONFIG_PATH": str(tmp_path / "missing.yaml")})
    assert run.returncode == 0, run.stderr
    assert run.stdout.startswith("usage:")


# ---------------------------------------------------------------------------
# Messages
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("checkout", [True, False], ids=["checkout", "rag-mcp"])
def test_add_project_suggests_the_command_of_the_entry_point(workspace, monkeypatch, capsys, checkout):
    other = workspace / "other"
    other.mkdir()
    (other / "notes.md").write_text("# Notes\n", encoding="utf-8")
    _run(monkeypatch, "--add-project", "--name", "other", "--path", str(other), repo_root=_REPO if checkout else None)
    command = (
        f"{Path(sys.executable).as_posix()} {(_REPO / 'indexer.py').as_posix()}" if checkout else "rag-mcp index"
    )
    assert _squeezed(f"Run {command} --project other to index it.") in _squeezed(capsys.readouterr().out)


def test_a_config_error_ends_with_a_message(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("RAG_CONFIG_PATH", str(tmp_path / "missing.yaml"))
    with pytest.raises(SystemExit) as excinfo:
        _run(monkeypatch)
    assert excinfo.value.code == 1
    assert _flat(capsys.readouterr().out).startswith("Error loading config:")


def test_a_model_load_error_ends_with_a_message(workspace, monkeypatch, capsys):
    def boom(self):
        raise OSError("boom")

    monkeypatch.setattr(EmbeddingGenerator, "load", boom)
    with pytest.raises(SystemExit) as excinfo:
        _run(monkeypatch)
    assert excinfo.value.code == 1
    out = _squeezed(capsys.readouterr().out)
    assert out.startswith(_squeezed(f"RAG Document Indexer Config: {os.environ['RAG_CONFIG_PATH']} Loading embedding model..."))
    assert out.endswith(_squeezed("Error loading embedding model: boom"))


def test_estimate_prints_the_config_and_the_basis(workspace, monkeypatch, capsys):
    _run(monkeypatch, "--estimate")
    out = _squeezed(capsys.readouterr().out)
    assert out.startswith(_squeezed(f"RAG Index Estimate Config: {os.environ['RAG_CONFIG_PATH']}"))
    assert out.endswith(_squeezed("(Based on ~10 KB per chunk including ChromaDB indexes)"))


def test_convert_pdfs_prints_each_project_and_its_folder(workspace, monkeypatch, capsys):
    _run(monkeypatch, "--convert-pdfs")
    out = _squeezed(capsys.readouterr().out)
    assert _squeezed(f"Converting PDFs for: proj Path: {workspace / 'proj'}") in out
