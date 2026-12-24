"""The indexer command the messages show (rag_mcp.commands): one function,
in the form of the installation that runs it.

  RAG_INDEX_COMMAND set           -> its value (written by the setup scripts)
  RAG_RUNTIME=docker              -> docker run ... rag-mcp:latest rag-mcp index
  server.py / indexer.py checkout -> <interpreter> <checkout>/indexer.py
  otherwise (pip, uv tool)        -> rag-mcp index
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

from rag_mcp import commands
from rag_mcp.collection_stamp import format_reset_command, format_unstamped_warning

DOCKER = 'docker run --rm -v "<projects folder>:/projects:ro" -v rag-mcp-data:/app/data rag-mcp:latest rag-mcp index'


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    monkeypatch.delenv(commands.ENV_INDEX_COMMAND, raising=False)
    monkeypatch.delenv(commands.ENV_RUNTIME, raising=False)


def _checkout(root: Path) -> str:
    return f"{Path(sys.executable).as_posix()} {(root / 'indexer.py').as_posix()}"


def test_pip_is_the_default():
    assert commands.index_command() == "rag-mcp index"
    assert commands.index_command("--reset", "--project", "p") == "rag-mcp index --reset --project p"


def test_a_checkout_shows_its_interpreter_and_indexer_py(tmp_path):
    commands.set_entry(tmp_path)
    assert commands.index_command("--project", "p") == f"{_checkout(tmp_path)} --project p"


def test_a_path_with_spaces_is_quoted(tmp_path):
    root = tmp_path / "my repo"
    commands.set_entry(root)
    assert f'"{(root / "indexer.py").as_posix()}"' in commands.index_command()


def test_docker_without_the_variable_shows_the_default_names(tmp_path, monkeypatch):
    monkeypatch.setenv(commands.ENV_RUNTIME, "docker")
    commands.set_entry(tmp_path)  # python indexer.py inside the image: Docker wins
    assert commands.index_command("--reset") == DOCKER + " --reset"


def test_the_variable_wins_in_every_mode(tmp_path, monkeypatch):
    monkeypatch.setenv(commands.ENV_INDEX_COMMAND, "uvx --from pow-rag-mcp rag-mcp index")
    monkeypatch.setenv(commands.ENV_RUNTIME, "docker")
    commands.set_entry(tmp_path)
    assert commands.index_command("--project", "p") == "uvx --from pow-rag-mcp rag-mcp index --project p"


def test_a_blank_variable_is_ignored(monkeypatch):
    monkeypatch.setenv(commands.ENV_INDEX_COMMAND, "  ")
    assert commands.index_command() == "rag-mcp index"


def test_docker_index_command_uses_forward_slashes():
    assert commands.docker_index_command("img:1", "vol", "D:\\GitHub") == (
        'docker run --rm -v "D:/GitHub:/projects:ro" -v vol:/app/data img:1 rag-mcp index'
    )


def test_the_stamp_messages_use_it(tmp_path):
    commands.set_entry(tmp_path)
    assert format_reset_command("p") == f"{_checkout(tmp_path)} --reset --project p"
    assert format_unstamped_warning("rag_p", "p", writing=False).endswith(f"records it: {_checkout(tmp_path)} --project p")


def test_a_server_built_for_a_checkout_does_not_leak_into_the_next_test():
    """tests/mcp_tools/server_app.py builds a server with repo_root during
    collection. tests/conftest.py resets the entry before each test."""
    assert commands.index_command() == "rag-mcp index"
