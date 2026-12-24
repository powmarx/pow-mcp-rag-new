"""Repository entry point of project discovery, for setup.bat, setup.sh and
setup-docker.*.

Runs rag_mcp._discover.main with this checkout as the repository root, so the
default config is config/config.yaml (or RAG_CONFIG_PATH). The rag-mcp
discover command runs the same code with the per-user config. Run
``python scripts/setup_discover.py --help`` for the options.
"""

import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_REPO_ROOT / "src"))

from rag_mcp._discover import main  # noqa: E402

if __name__ == "__main__":
    main(repo_root=_REPO_ROOT)
