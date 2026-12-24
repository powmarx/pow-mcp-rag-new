"""The indexer command as the reader runs it in this installation.

Every message that tells the reader to run the indexer (reset after a model
change, no index yet, a collection without a stamp) builds the command here,
so it matches how this process was installed and started:

  1. RAG_INDEX_COMMAND, when set: the start of the command, written by the
     setup scripts into the MCP client entry (uvx, Docker with the real
     image, volume and projects folder names)
  2. Docker (RAG_RUNTIME=docker, set by the Dockerfile):
     docker run ... <image> rag-mcp index, with the default names
  3. a repository checkout (server.py or indexer.py passed repo_root): the
     interpreter and the indexer.py of that checkout, as absolute paths, so
     the command runs from any folder
  4. otherwise (pip, uv tool install): rag-mcp index
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

ENV_INDEX_COMMAND = "RAG_INDEX_COMMAND"
ENV_RUNTIME = "RAG_RUNTIME"

# docker/defaults.env
DOCKER_IMAGE = "rag-mcp:latest"
DOCKER_DATA_VOLUME = "rag-mcp-data"
DOCKER_PROJECTS_PLACEHOLDER = "<projects folder>"

_repo_root: Path | None = None


def set_entry(repo_root: Path | None) -> None:
    """Record how this process was started. ``repo_root`` is the checkout
    root for server.py and indexer.py, None for the rag-mcp command."""
    global _repo_root
    _repo_root = repo_root


def reset_entry() -> None:
    set_entry(None)


def docker_index_command(image: str, data_volume: str, projects_root: str) -> str:
    """``docker run`` of the indexer for one Docker deployment."""
    root = projects_root.replace("\\", "/")
    return f'docker run --rm -v "{root}:/projects:ro" -v {data_volume}:/app/data {image} rag-mcp index'


def _quoted(path: Path) -> str:
    text = path.as_posix()
    return f'"{text}"' if " " in text else text


def _base() -> str:
    configured = os.environ.get(ENV_INDEX_COMMAND, "").strip()
    if configured:
        return configured
    if os.environ.get(ENV_RUNTIME, "").strip() == "docker":
        return docker_index_command(DOCKER_IMAGE, DOCKER_DATA_VOLUME, DOCKER_PROJECTS_PLACEHOLDER)
    if _repo_root is not None:
        return f"{_quoted(Path(sys.executable))} {_quoted(_repo_root / 'indexer.py')}"
    return "rag-mcp index"


def index_command(*args: str) -> str:
    """The indexer command with ``args``, e.g. ``index_command("--reset", "--project", "p")``."""
    return " ".join([_base(), *args])
