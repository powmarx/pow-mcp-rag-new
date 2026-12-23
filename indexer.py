"""Repository entry point of the document indexer.

Runs rag_mcp._indexer.main with this checkout as the repository root, so the
config is config/config.yaml (or RAG_CONFIG_PATH) and a relative storage.path
is resolved against this folder. The rag-mcp index command runs the same code
with the per-user config. Run ``python indexer.py --help`` for the options.
"""

import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(_REPO_ROOT / "src"))

from rag_mcp._indexer import main  # noqa: E402

if __name__ == "__main__":
    main(repo_root=_REPO_ROOT)
