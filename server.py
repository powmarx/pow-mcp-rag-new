"""Repository entry point of the RAG MCP server.

Runs rag_mcp._server.main with this checkout as the repository root, so the
config is config/config.yaml (or RAG_CONFIG_PATH) and a relative storage.path
is resolved against this folder. The rag-mcp command runs the same code with
the per-user config.

Usage:
    python server.py                    # stdio transport, no re-index at startup
    python server.py --reindex          # Re-index changed files of every project in the background after startup
    python server.py --http [--host H] [--port N]  # Streamable HTTP transport, on 127.0.0.1 by default
    python server.py --list-tools       # Show available tools
"""

import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(_REPO_ROOT / "src"))

from rag_mcp._server import main  # noqa: E402

if __name__ == "__main__":
    main(repo_root=_REPO_ROOT)
