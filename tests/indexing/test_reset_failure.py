"""``rag-mcp index --reset`` when ChromaDB cannot delete the collection.

Since plan item P0-3(b)2, ``ChromaStore.delete_collection`` only tolerates
``NotFoundError``. Any other failure (locked, corrupt, unreachable store) stops
that project with ``CollectionDeleteError`` before anything is written. The
Indexer continues with the other projects and exits with status 1 (spec
docker-deploy-hardening R2.8, R2.9). A missing collection is still not an error.

Covered at three levels: the pipeline, the inline indexer used by pip/uvx
installs (``_indexer._run_inline``) and the real ``rag-mcp index --reset``
command in a subprocess (which, in a repo checkout, runs ``indexer.py``). An
embedder double replaces the model, so no model is loaded or downloaded.
"""

import os
import subprocess
import sys
import textwrap
from pathlib import Path
from unittest.mock import MagicMock

import chromadb
import pytest

_REPO = Path(__file__).parent.parent.parent
_SRC_DIR = _REPO / "src"
sys.path.insert(0, str(_SRC_DIR))

from rag_mcp.chroma_store import ChromaStore
from rag_mcp.chunker import Chunker
from rag_mcp.collection_stamp import CollectionDeleteError, identity_of
from rag_mcp.config_loader import ConfigLoader
from rag_mcp.embedding_generator import EmbeddingGenerator
from rag_mcp.file_reader import FileReader
from rag_mcp.indexing_pipeline import IndexingPipeline

DIM = 8


@pytest.fixture
def workspace(tmp_path):
    """A config, a one-file project and an already indexed collection."""
    project = tmp_path / "project"
    project.mkdir()
    (project / "readme.md").write_text("# Demo\n\nSome text for one chunk.\n", encoding="utf-8")
    data = tmp_path / "data"
    config = tmp_path / "config.yaml"
    config.write_text(
        textwrap.dedent(
            f"""
            embedding:
              model: "fake-model"
              query_instruction: ""
            reranker:
              enabled: false
            storage:
              path: "{data.as_posix()}"
              collection_prefix: "rag"
            projects:
              - name: "demo"
                description: "reset check"
                base_path: "{project.as_posix()}"
                sources:
                  - pattern: "**/*.md"
                    type: documentation
                    description: "docs"
            """
        ),
        encoding="utf-8",
    )
    col = chromadb.PersistentClient(path=str(data)).get_or_create_collection("rag_demo")
    col.add(ids=["old"], embeddings=[[0.5] * DIM], documents=["previous chunk"])
    return SimpleWorkspace(config, data)


class SimpleWorkspace:
    def __init__(self, config: Path, data: Path):
        self.config = config
        self.data = data

    def ids(self) -> list[str]:
        return sorted(chromadb.PersistentClient(path=str(self.data)).get_collection("rag_demo").get()["ids"])


def _fake_embedder(monkeypatch):
    monkeypatch.setattr(EmbeddingGenerator, "load", lambda self: setattr(self, "model", object()))
    monkeypatch.setattr(EmbeddingGenerator, "encode", lambda self, texts, batch_size=256: [[0.1] * DIM for _ in texts])


def _flat(text: str) -> str:
    """rich wraps lines at 80 columns without a terminal."""
    return " ".join(text.split())


def _broken_delete(monkeypatch):
    def delete(self, name, *args, **kwargs):
        raise RuntimeError("database is locked")

    monkeypatch.setattr(chromadb.api.client.Client, "delete_collection", delete)


def _pipeline(workspace) -> tuple[IndexingPipeline, object]:
    config = ConfigLoader(workspace.config).load()
    embedder = EmbeddingGenerator("fake-model")
    embedder.load()
    store = ChromaStore(config.storage, identity_provider=lambda: identity_of(embedder))
    store.connect()
    pipeline = IndexingPipeline(
        config=config,
        file_reader=FileReader(),
        chunker=Chunker(config.chunking),
        embedding_gen=embedder,
        store=store,
        console=MagicMock(),
    )
    return pipeline, config.projects[0]


# ---------------------------------------------------------------------------
# Pipeline
# ---------------------------------------------------------------------------


def test_reset_stops_when_the_delete_fails_and_writes_nothing(workspace, monkeypatch):
    _fake_embedder(monkeypatch)
    _broken_delete(monkeypatch)
    pipeline, project = _pipeline(workspace)
    with pytest.raises(CollectionDeleteError, match="database is locked") as excinfo:
        pipeline.index_project(project, reset=True)
    assert isinstance(excinfo.value.__cause__, RuntimeError)
    assert workspace.ids() == ["old"], "the collection must be left as it was"


def test_reset_of_an_existing_collection_replaces_it(workspace, monkeypatch):
    _fake_embedder(monkeypatch)
    pipeline, project = _pipeline(workspace)
    assert pipeline.index_project(project, reset=True) == 1
    assert "old" not in workspace.ids() and len(workspace.ids()) == 1


def test_reset_of_a_missing_collection_is_not_an_error(workspace, monkeypatch):
    _fake_embedder(monkeypatch)
    chromadb.PersistentClient(path=str(workspace.data)).delete_collection("rag_demo")
    pipeline, project = _pipeline(workspace)
    assert pipeline.index_project(project, reset=True) == 1


# ---------------------------------------------------------------------------
# Inline indexer (pip / uvx installs)
# ---------------------------------------------------------------------------


def test_inline_indexer_reset_stops_on_a_failing_delete(workspace, monkeypatch, capsys):
    from rag_mcp import _indexer

    _fake_embedder(monkeypatch)
    _broken_delete(monkeypatch)
    monkeypatch.setenv("RAG_CONFIG_PATH", str(workspace.config))
    monkeypatch.setenv("RAG_OBSERVABILITY_STDERR", "0")
    monkeypatch.setattr(sys, "argv", ["rag-mcp", "--reset"])
    with pytest.raises(SystemExit) as excinfo:
        _indexer._run_inline()
    assert excinfo.value.code == 1
    out = _flat(capsys.readouterr().out)
    assert "Could not reset collection 'rag_demo': RuntimeError: database is locked." in out
    assert "Indexing finished with errors in 1 project(s): demo" in out
    assert workspace.ids() == ["old"]


# ---------------------------------------------------------------------------
# The real command, in a subprocess
# ---------------------------------------------------------------------------

_RUNNER = textwrap.dedent(
    """
    import sys
    sys.path.insert(0, {src!r})
    import chromadb.api.client
    from rag_mcp.embedding_generator import EmbeddingGenerator

    EmbeddingGenerator.load = lambda self: setattr(self, "model", object())
    EmbeddingGenerator.encode = lambda self, texts, batch_size=256: [[0.1] * {dim} for _ in texts]
    if sys.argv[1] == "delete-fails":
        def delete(self, name, *a, **k):
            raise RuntimeError("database is locked")
        chromadb.api.client.Client.delete_collection = delete

    from rag_mcp.cli import main
    sys.argv = ["rag-mcp", "index", "--reset"]
    main()
    """
)


def _run_cli(workspace, tmp_path, fault: str) -> subprocess.CompletedProcess:
    runner = tmp_path / "runner.py"
    runner.write_text(_RUNNER.format(src=str(_SRC_DIR), dim=DIM), encoding="utf-8")
    env = dict(os.environ, RAG_CONFIG_PATH=str(workspace.config), RAG_OBSERVABILITY_STDERR="0", HF_HUB_OFFLINE="1")
    return subprocess.run(
        [sys.executable, str(runner), fault],
        capture_output=True, text=True, encoding="utf-8", errors="replace", env=env, timeout=180,
    )


def test_rag_mcp_index_reset_exits_non_zero_on_a_failing_delete(workspace, tmp_path):
    proc = _run_cli(workspace, tmp_path, "delete-fails")
    assert proc.returncode == 1, proc.stdout + proc.stderr
    assert "RuntimeError: database is locked" in _flat(proc.stdout + proc.stderr)
    assert "Collection reset" not in proc.stdout + proc.stderr
    assert workspace.ids() == ["old"]


def test_rag_mcp_index_reset_works_when_the_store_is_healthy(workspace, tmp_path):
    proc = _run_cli(workspace, tmp_path, "none")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "Collection reset" in proc.stdout + proc.stderr
    assert "old" not in workspace.ids() and len(workspace.ids()) == 1
