"""The Docker image runs the installed project (step 6 of the unification).

Inside the image the code comes from /opt/venv, so the rag-mcp command and
the python server.py / indexer.py shims run the same code, with the config
and the data in the /app/data volume. Skipped without a Docker daemon
(tests/conftest.py) or without the image (RAG_MCP_IMAGE, default
rag-mcp:latest).
"""
from __future__ import annotations

import os
import subprocess

import pytest

_IMAGE = os.environ.get("RAG_MCP_IMAGE", "rag-mcp:latest")

pytestmark = pytest.mark.docker


def _docker(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["docker", *args], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=600,
    )


@pytest.fixture(scope="module", autouse=True)
def _image():
    if _docker("image", "inspect", _IMAGE).returncode != 0:
        pytest.skip(f"the image {_IMAGE} is not built (set RAG_MCP_IMAGE to test another one)")


def _run(*command: str) -> subprocess.CompletedProcess:
    run = _docker("run", "--rm", "-e", "RAG_OBSERVABILITY_STDERR=0", _IMAGE, *command)
    assert run.returncode == 0, run.stdout + run.stderr
    return run


def test_the_code_comes_from_the_venv():
    out = _run("python", "-c", "import rag_mcp; print(rag_mcp.__file__)").stdout.strip()
    assert out.startswith("/opt/venv/"), out


def test_rag_mcp_serve_and_server_py_list_the_same_tools():
    package = _run("rag-mcp", "serve", "--list-tools").stdout
    shim = _run("python", "server.py", "--list-tools").stdout
    assert package.startswith("Available tools:")
    assert package == shim


def test_rag_mcp_config_points_at_the_data_volume():
    lines = _run("rag-mcp", "config").stdout.splitlines()
    assert "Config : /app/data/config.yaml" in lines
    assert "Data   : /app/data" in lines


def test_rag_mcp_index_and_indexer_py_list_the_same_projects():
    package = _run("rag-mcp", "index", "--list-projects").stdout
    shim = _run("python", "indexer.py", "--list-projects").stdout
    assert package == shim


def test_the_indexer_command_shown_is_the_docker_form():
    out = _run("python", "-c", "from rag_mcp.commands import index_command; print(index_command('--reset'))").stdout
    assert out.strip() == (
        'docker run --rm -v "<projects folder>:/projects:ro" -v rag-mcp-data:/app/data '
        "rag-mcp:latest rag-mcp index --reset"
    )
