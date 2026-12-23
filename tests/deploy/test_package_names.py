"""The package and the command are two names: the package on PyPI is
``pow-rag-mcp`` and the command it installs is ``rag-mcp``.

``rag-mcp`` on PyPI is an unrelated project, so installing it by that name
installs someone else's package. ``rag-mcp-new-pip-mcp`` exists nowhere.
"""

import subprocess
import sys
from pathlib import Path

import pytest

_REPO = Path(__file__).parent.parent.parent


def _mcp_json(tmp_path: Path, script: str, *args: str) -> dict:
    import json

    out = tmp_path / "mcp.json"
    if script == "setup_mcp_config":
        cmd = [sys.executable, str(_REPO / "scripts/setup_mcp_config.py"), "--uvx", "--index-url", "http://idx/simple/", "--out", str(out), *args]
    else:
        cmd = [sys.executable, str(_REPO / "scripts/remote_mcp_setup.py"), "--index-url", "http://idx/simple/", "--kiro-path", str(out), *args]
    run = subprocess.run(cmd, capture_output=True, text=True, cwd=_REPO)
    assert run.returncode == 0, run.stderr
    return json.loads(out.read_text(encoding="utf-8"))["mcpServers"]


@pytest.mark.parametrize("script", ["setup_mcp_config", "remote_mcp_setup"])
def test_uvx_runs_the_rag_mcp_command_from_the_pow_rag_mcp_package(tmp_path, script):
    (entry,) = _mcp_json(tmp_path, script).values()
    assert entry["command"] == "uvx"
    i = entry["args"].index("--from")
    assert entry["args"][i + 1:i + 3] == ["pow-rag-mcp", "rag-mcp"]


@pytest.mark.parametrize("script", ["setup_mcp_config", "remote_mcp_setup"])
def test_stable_points_at_the_rag_mcp_exe(tmp_path, script):
    (entry,) = _mcp_json(tmp_path, script, "--stable").values()
    assert Path(entry["command"]).stem == "rag-mcp"
    assert entry["args"][:2] == ["serve", "--no-reindex"]


def test_remote_setup_writes_the_rag_mcp_key(tmp_path):
    assert list(_mcp_json(tmp_path, "remote_mcp_setup")) == ["rag-mcp"]


def test_setup_pypi_installs_the_package_not_the_command():
    text = (_REPO / "setup-pypi.bat").read_text(encoding="utf-8")
    assert text.count("--force pow-rag-mcp") == 2
    assert "--force rag-mcp" not in text
    assert text.count("--package pow-rag-mcp ^") == 2
    assert "--package rag-mcp" not in text


@pytest.mark.parametrize(
    "path",
    [
        "scripts/remote_mcp_setup.py", "scripts/setup_mcp_config.py", "scripts/sync_package_data.py",
        "src/rag_mcp/__init__.py", "src/rag_mcp/_indexer.py", "doc/TROUBLESHOOTING.md", "setup-pypi.bat",
    ],
)
def test_no_file_names_the_package_that_does_not_exist(path):
    assert "rag-mcp-new-pip-mcp" not in (_REPO / path).read_text(encoding="utf-8")
