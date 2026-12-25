"""``type: auto`` source patterns: each file gets the type of its extension
(source_scanner.file_type_for), when it is added and when it is re-indexed.

Before, add_folder saved its pattern as ``type: source``, so a re-index
labeled its Markdown files ``source``, and add_pattern labeled each file by
its extension when it was added but with the pattern's type afterwards.
"""

from pathlib import Path
from unittest.mock import MagicMock

import pytest

from rag_mcp.chunker import Chunk, Chunker
from rag_mcp.config_loader import (
    AppConfig,
    ChunkingConfig,
    EmbeddingConfig,
    IndexExtension,
    ProjectConfig,
    SourcePattern,
    StorageConfig,
)
from rag_mcp.file_reader import FileContent
from rag_mcp.indexing_pipeline import IndexingPipeline
from rag_mcp.source_scanner import AUTO_TYPE, file_type_for


def _config(**kwargs) -> AppConfig:
    return AppConfig(
        embedding=EmbeddingConfig(model="m"),
        storage=StorageConfig(path="/nonexistent"),
        chunking=ChunkingConfig(chunk_size=1000, chunk_overlap=200),
        projects=[],
        **kwargs,
    )


# ---------------------------------------------------------------------------
# file_type_for
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "name, expected",
    [
        ("guide.md", "documentation"),
        ("notes.TXT", "documentation"),
        ("main.py", "source"),
        ("app.tsx", "source"),
        ("api.h", "header"),
        ("settings.yaml", "config"),
        ("package.json", "config"),
        ("table.csv", "source"),
        ("device.log", "source"),
    ],
)
def test_the_type_of_a_file_comes_from_its_extension(name, expected):
    assert file_type_for(name, _config()) == expected


def test_index_extensions_win_over_the_built_in_table():
    config = _config(index_extensions=[IndexExtension(".txt", "source", "Generated text")])
    assert file_type_for("notes.txt", config) == "source"
    assert file_type_for("settings.yaml", config) == "config"


# ---------------------------------------------------------------------------
# The re-index of a pattern
# ---------------------------------------------------------------------------


def _pipeline() -> tuple[IndexingPipeline, MagicMock]:
    store = MagicMock()
    store.get_existing_hash.return_value = None
    embedding_gen = MagicMock()
    embedding_gen.encode.side_effect = lambda texts: [[0.0] * 4 for _ in texts]
    chunker = MagicMock(spec=Chunker)
    chunker.chunk.side_effect = lambda text: [Chunk(content=text, index=0, total=1)]
    pipeline = IndexingPipeline(
        config=_config(), file_reader=MagicMock(), chunker=chunker,
        embedding_gen=embedding_gen, store=store, console=MagicMock(),
    )
    return pipeline, store


def _indexed_type(source: SourcePattern, rel: str) -> str:
    pipeline, store = _pipeline()
    content = FileContent(path=Path("/base") / rel, relative_path=rel, content="text", file_hash="h")
    pipeline._process_file(MagicMock(), content, source, "proj")
    (call,) = store.upsert_chunks.call_args_list
    return call.args[4]["file_type"]


@pytest.mark.parametrize("rel, expected", [("docs/guide.md", "documentation"), ("docs/tool.py", "source")])
def test_an_auto_pattern_labels_each_file_by_its_extension(rel, expected):
    source = SourcePattern(pattern="docs/**/*", type=AUTO_TYPE, description="Manually added folder: docs")
    assert _indexed_type(source, rel) == expected


def test_an_explicit_type_applies_to_every_file():
    source = SourcePattern(pattern="docs/**/*", type="documentation", description="docs")
    assert _indexed_type(source, "docs/tool.py") == "documentation"


def test_the_indexer_add_pattern_type_defaults_to_auto():
    from rag_mcp import _indexer

    assert _indexer._parser().parse_args(["--add-pattern"]).type == AUTO_TYPE
    assert _indexer._parser().parse_args(["--add-pattern", "--type", "config"]).type == "config"


# ---------------------------------------------------------------------------
# The MCP tools
# ---------------------------------------------------------------------------


def _tool_ctx(tmp_path: Path):
    from tests.mcp_tools.test_add_pattern import _make_ctx

    ctx, _, loader = _make_ctx(tmp_path)
    return ctx, loader


def _types(ctx) -> dict[str, str]:
    return {c.args[1]: c.args[4]["file_type"] for c in ctx.store.upsert_chunks.call_args_list}


def test_add_folder_saves_auto_and_labels_each_file(tmp_path):
    import rag_mcp.tools.management as mgmt

    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "guide.md").write_text("# Guide\n" * 10, encoding="utf-8")
    (tmp_path / "docs" / "tool.py").write_text("print('x')\n" * 10, encoding="utf-8")
    ctx, _ = _tool_ctx(tmp_path)
    mgmt._ctx = ctx

    out = mgmt._add_folder_sync(str(tmp_path / "docs"), "test_proj")

    assert out.startswith("Folder indexed and saved to config!"), out
    assert _types(ctx) == {"docs/guide.md": "documentation", "docs/tool.py": "source"}
    (saved,) = ctx.config.projects[0].sources
    assert (saved.pattern, saved.type) == ("docs/**/*", AUTO_TYPE)


def test_add_pattern_defaults_to_auto(tmp_path):
    import rag_mcp.tools.management as mgmt

    (tmp_path / "guide.md").write_text("# Guide\n" * 10, encoding="utf-8")
    (tmp_path / "tool.py").write_text("print('x')\n" * 10, encoding="utf-8")
    ctx, _ = _tool_ctx(tmp_path)
    mgmt._ctx = ctx

    mgmt._add_pattern_sync("test_proj", "*.*")

    assert _types(ctx) == {"guide.md": "documentation", "tool.py": "source"}
    (saved,) = ctx.config.projects[0].sources
    assert saved.type == AUTO_TYPE


def test_add_pattern_with_a_type_labels_every_file_with_it(tmp_path):
    """The same type the re-index gives them (test_an_explicit_type_applies_to_every_file)."""
    import rag_mcp.tools.management as mgmt

    (tmp_path / "guide.md").write_text("# Guide\n" * 10, encoding="utf-8")
    (tmp_path / "tool.py").write_text("print('x')\n" * 10, encoding="utf-8")
    ctx, _ = _tool_ctx(tmp_path)
    mgmt._ctx = ctx

    mgmt._add_pattern_sync("test_proj", "*.*", type="documentation")

    assert _types(ctx) == {"guide.md": "documentation", "tool.py": "documentation"}
    (saved,) = ctx.config.projects[0].sources
    assert saved.type == "documentation"
