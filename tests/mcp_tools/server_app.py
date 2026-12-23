"""One server for the whole mcp_tools package, built once on first import.

``server`` is a ``rag_mcp._server.Server``: ``config``, ``loader``, ``store``,
``embedding_gen``, ``mcp`` and ``ensure_model_loaded()``. Building it registers
the tools, so the module-level ``_ctx`` of every rag_mcp.tools.* module points
at it (tests/conftest.py restores ``_ctx`` after each test).

Without RAG_CONFIG_PATH the server reads a copy of the bundled template whose
storage.path points at a temporary directory, so the tests never touch the
repository's config/config.yaml or its index.
"""

import os
import tempfile
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent.parent

if not os.environ.get("RAG_CONFIG_PATH"):
    _template = _REPO_ROOT / "src" / "rag_mcp" / "data" / "config.template.yaml"
    _tmp_dir = Path(tempfile.mkdtemp(prefix="rag-mcp-tests-"))
    _cfg_path = _tmp_dir / "config.yaml"
    _data_path = (_tmp_dir / "data").as_posix()
    _cfg_path.write_text(
        _template.read_text(encoding="utf-8").replace('path: "./data"', f'path: "{_data_path}"'),
        encoding="utf-8",
    )
    os.environ["RAG_CONFIG_PATH"] = str(_cfg_path)

from rag_mcp._server import build_server  # noqa: E402

server = build_server([], repo_root=_REPO_ROOT)
# Built during collection, outside any test: wait for the index status line here.
if server.status_thread is not None:
    server.status_thread.join(timeout=30)
