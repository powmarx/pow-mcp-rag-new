"""rag-mcp index --add-project gives the same patterns as the add_project
tool and rag-mcp discover (source_scanner.build_source_patterns)."""

from pathlib import Path
from types import SimpleNamespace

import pytest
from rich.console import Console

from rag_mcp._indexer import _handle_add_project
from rag_mcp.config_loader import ConfigLoader
from rag_mcp.source_scanner import build_source_patterns


def _write_config(path: Path) -> None:
    path.write_text(
        """
embedding:
  model: "sentence-transformers/all-MiniLM-L6-v2"
reranker:
  enabled: false
storage:
  path: "./data"
  collection_prefix: "test_rag"
  mode: "local"
  url: ""
chunking:
  chunk_size: 500
  chunk_overlap: 100
projects: []
index_extensions:
  - ext: ".pdf"
    type: "documentation"
    description: "PDF docs/specs"
  - ext: ".md"
    type: "documentation"
    description: "Markdown docs/specs"
  - ext: ".py"
    type: "source"
    description: "Python sources"
""".strip(),
        encoding="utf-8",
    )


def _add(tmp_path: Path, name: str, root: Path):
    config_path = tmp_path / "config.yaml"
    _write_config(config_path)
    loader = ConfigLoader(config_path)
    config = loader.load()
    console = Console(record=True, highlight=False, force_terminal=False)
    _handle_add_project(SimpleNamespace(name=name, path=str(root)), config, loader, console)
    return loader, config, console


def test_add_project_saves_the_patterns_of_add_project_and_discover(tmp_path):
    root = tmp_path / "python_project"
    (root / "doc").mkdir(parents=True)
    (root / "main.py").write_text("print('ok')\n", encoding="utf-8")
    (root / "doc" / "guide.md").write_text("# Guide\n", encoding="utf-8")
    (root / "notes.md").write_text("# Notes\n", encoding="utf-8")

    loader, config, _ = _add(tmp_path, "python-project", root)

    project = next(p for p in loader.load().projects if p.name == "python-project")
    expected = build_source_patterns(root, config)
    assert [(s.pattern, s.type) for s in project.sources] == [(s.pattern, s.type) for s in expected]
    assert [s.pattern for s in project.sources] == ["**/*.md", "**/*.py"]


def test_a_pdf_folder_also_gets_the_markdown_pattern(tmp_path):
    """PDFs are converted to Markdown at index time."""
    root = tmp_path / "docs_only"
    root.mkdir()
    (root / "manual.pdf").write_bytes(b"%PDF-1.4 test")

    loader, _, _ = _add(tmp_path, "docs", root)

    project = next(p for p in loader.load().projects if p.name == "docs")
    assert [s.pattern for s in project.sources] == ["**/*.pdf", "**/*.md"]


def test_a_folder_without_configured_files_exits_1_and_changes_nothing(tmp_path, capsys):
    root = tmp_path / "data_only"
    root.mkdir()
    (root / "table.csv").write_text("a,b\n", encoding="utf-8")
    config_path = tmp_path / "config.yaml"
    _write_config(config_path)
    before = config_path.read_bytes()
    loader = ConfigLoader(config_path)
    console = Console(highlight=False, force_terminal=False)

    with pytest.raises(SystemExit) as info:
        _handle_add_project(SimpleNamespace(name="empty", path=str(root)), loader.load(), loader, console)

    assert info.value.code == 1
    assert config_path.read_bytes() == before
    assert "No files of the configured index_extensions found in" in " ".join(capsys.readouterr().out.split())
