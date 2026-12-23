"""Plan item P3-4: every entry point configures the event log through
``observability.configure_from_config()``, so a setting added later (P1-4,
P2-5, P2-7) is read in one place."""

import ast
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

_REPO = Path(__file__).parent.parent.parent
sys.path.insert(0, str(_REPO / "src"))

from rag_mcp import observability

# server.py of the repository root only calls rag_mcp._server.main (tests/server/test_entry_points.py).
ENTRY_POINTS = ["indexer.py", "src/rag_mcp/_server.py", "src/rag_mcp/_indexer.py"]


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    monkeypatch.delenv(observability.ENV_LOG_PATH, raising=False)
    monkeypatch.setattr(observability, "_component", None)  # restored after the test
    yield
    observability.configure(None)


def _config(storage_path):
    return SimpleNamespace(storage=SimpleNamespace(path=str(storage_path)))


def test_it_points_the_file_sink_next_to_the_data_and_returns_the_path(tmp_path):
    path = observability.configure_from_config(_config(tmp_path), "server")
    assert path == tmp_path / "observability" / "events.jsonl"
    assert observability.resolve_log_path() == path


def test_the_environment_override_still_wins(tmp_path, monkeypatch):
    override = tmp_path / "elsewhere.jsonl"
    monkeypatch.setenv(observability.ENV_LOG_PATH, str(override))
    assert observability.configure_from_config(_config(tmp_path / "data"), "indexer") == override


def _attribute_calls(tree: ast.AST, owner: str, name: str) -> int:
    return sum(
        1
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == name
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id == owner
    )


@pytest.mark.parametrize("entry_point", ENTRY_POINTS)
def test_every_entry_point_uses_the_single_function(entry_point):
    tree = ast.parse((_REPO / entry_point).read_text(encoding="utf-8"))
    assert _attribute_calls(tree, "observability", "configure_from_config") == 1
    assert _attribute_calls(tree, "observability", "configure") == 0
    assert _attribute_calls(tree, "observability", "default_log_path") == 0
