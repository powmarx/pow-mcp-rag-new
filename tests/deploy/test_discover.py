"""Project discovery: rag_mcp._discover behind ``rag-mcp discover`` and the
``scripts/setup_discover.py`` shim that the setup scripts run.

* the config each entry point writes (spec item C1: the shim used to write
  src/rag_mcp/config/config.yaml, which the server does not read)
* --list writes nothing
* the wheel installs only rag_mcp (no top-level scripts package)
"""

import ast
import shutil
import sys
import tomllib
from pathlib import Path

import pytest
import yaml

from rag_mcp import _discover, cli

_REPO = Path(__file__).resolve().parent.parent.parent


@pytest.fixture
def env(tmp_path, monkeypatch):
    """A projects root with one folder, an empty per-user config home and a
    checkout-like repo root with the real template."""
    root = tmp_path / "projects"
    (root / "demo").mkdir(parents=True)
    (root / "demo" / "README.md").write_text("# Demo\n", encoding="utf-8")
    repo = tmp_path / "repo"
    (repo / "config").mkdir(parents=True)
    shutil.copy(_REPO / "config" / "config.template.yaml", repo / "config" / "config.template.yaml")
    monkeypatch.delenv("RAG_CONFIG_PATH", raising=False)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    return tmp_path


def _run(monkeypatch, *argv, repo_root=None):
    monkeypatch.setattr(sys, "argv", ["discover", *argv])
    _discover.main(repo_root=repo_root)


def _project_names(path: Path) -> list[str]:
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    return [p["name"] for p in data.get("projects") or []]


# ---------------------------------------------------------------------------
# The shim
# ---------------------------------------------------------------------------


def test_setup_discover_py_only_calls_the_package_main():
    tree = ast.parse((_REPO / "scripts" / "setup_discover.py").read_text(encoding="utf-8"))
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported |= {a.name for a in node.names}
        elif isinstance(node, ast.ImportFrom):
            imported |= {f"{node.module}.{a.name}" for a in node.names}
    assert imported == {"sys", "pathlib.Path", "rag_mcp._discover.main"}
    calls = [n for n in ast.walk(tree) if isinstance(n, ast.Call) and getattr(n.func, "id", None) == "main"]
    assert len(calls) == 1 and [k.arg for k in calls[0].keywords] == ["repo_root"]


# ---------------------------------------------------------------------------
# The config that is written
# ---------------------------------------------------------------------------


def test_the_checkout_writes_config_config_yaml(env, monkeypatch, capsys):
    repo = env / "repo"
    _run(monkeypatch, str(env / "projects"), "--all", repo_root=repo)
    target = repo / "config" / "config.yaml"
    assert _project_names(target) == ["demo"]
    assert not (repo / "src").exists()
    assert f"Saved 1 selected project(s) to {target.as_posix()}" in capsys.readouterr().out


def test_the_checkout_keeps_an_existing_config(env, monkeypatch):
    """setup.bat and setup.sh create config/config.yaml before discovery."""
    repo = env / "repo"
    target = repo / "config" / "config.yaml"
    shutil.copy(repo / "config" / "config.template.yaml", target)
    _run(monkeypatch, str(env / "projects"), "--all", repo_root=repo)
    assert _project_names(target) == ["demo"]


def test_rag_mcp_discover_writes_the_per_user_config(env, monkeypatch):
    monkeypatch.setattr(sys, "argv", ["rag-mcp", "discover", str(env / "projects"), "--all"])
    cli.main()
    assert _project_names(env / "xdg" / "rag-mcp" / "config.yaml") == ["demo"]


def test_rag_config_path_wins_over_the_default(env, monkeypatch):
    target = env / "other" / "config.yaml"
    monkeypatch.setenv("RAG_CONFIG_PATH", str(target))
    _run(monkeypatch, str(env / "projects"), "--all", repo_root=env / "repo")
    assert _project_names(target) == ["demo"]
    assert not (env / "repo" / "config" / "config.yaml").exists()


def test_the_config_option_wins_over_rag_config_path(env, monkeypatch):
    monkeypatch.setenv("RAG_CONFIG_PATH", str(env / "env.yaml"))
    target = env / "given.yaml"
    _run(monkeypatch, str(env / "projects"), "--all", "--config", str(target), repo_root=env / "repo")
    assert _project_names(target) == ["demo"]
    assert not (env / "env.yaml").exists()


@pytest.mark.parametrize("checkout", [True, False], ids=["checkout", "rag-mcp"])
def test_list_writes_nothing(env, monkeypatch, capsys, checkout):
    before = sorted(p.relative_to(env) for p in env.rglob("*"))
    _run(monkeypatch, str(env / "projects"), "--list", repo_root=env / "repo" if checkout else None)
    assert "[1] demo" in capsys.readouterr().out
    assert sorted(p.relative_to(env) for p in env.rglob("*")) == before


def test_rag_mcp_discover_help_works(monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["rag-mcp", "discover", "--help"])
    with pytest.raises(SystemExit) as info:
        cli.main()
    assert info.value.code == 0
    assert "projects_root" in capsys.readouterr().out


# ---------------------------------------------------------------------------
# What the wheel installs
# ---------------------------------------------------------------------------


def test_the_wheel_installs_only_rag_mcp():
    from setuptools import find_packages

    project = tomllib.loads((_REPO / "pyproject.toml").read_text(encoding="utf-8"))
    find = project["tool"]["setuptools"]["packages"]["find"]
    packages = []
    for where in find["where"]:
        packages += find_packages(where=str(_REPO / where), include=find["include"])
    assert packages and all(p == "rag_mcp" or p.startswith("rag_mcp.") for p in packages)
    assert "rag_mcp" in packages
    assert project["project"]["scripts"] == {"rag-mcp": "rag_mcp.cli:main"}
