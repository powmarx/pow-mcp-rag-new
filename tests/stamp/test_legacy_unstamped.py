"""Spec docker-deploy-hardening, task 3.9: legacy unstamped collections and the
stamp guard at every Collection_Writer.

Rows W2, W2a, W3 and W4 of the write table and R1a and R1 of the read table,
against a real ChromaDB store. Then every writer is run against a collection
stamped with another model, and each must leave the stored chunks untouched.
The search-side exclusion of rows R1a and R2-R4 belongs to task 6.

An embedder double replaces the model, so nothing is loaded or downloaded.
"""

import argparse
import ast
import importlib.util
import os
import subprocess
import sys
import textwrap
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import chromadb
import numpy as np
import pytest
from chromadb.errors import InvalidArgumentError

_REPO = Path(__file__).parent.parent.parent
_SRC_DIR = _REPO / "src"
sys.path.insert(0, str(_SRC_DIR))

from rag_mcp.chroma_store import ChromaStore
from rag_mcp.chunker import Chunker
from rag_mcp.collection_stamp import (
    STAMP_MODEL_KEY,
    CollectionStamp,
    Reason,
    StampMismatchError,
    StoredDimUnreadableError,
    Verdict,
    describe_unreadable_dim,
    format_reset_command,
    read_stamp,
    stamp_metadata,
)
from rag_mcp.config_loader import ConfigLoader
from rag_mcp.embedding_generator import EmbeddingGenerator
from rag_mcp.file_reader import FileReader
from rag_mcp.indexing_pipeline import IndexingPipeline

DIM = 4
MODEL = "fake-model"
CONFIGURED = CollectionStamp(MODEL, DIM, "")
OLD = CollectionStamp("old-model", DIM, "")


def _flat(text: str) -> str:
    """rich wraps lines at 80 columns without a terminal."""
    return " ".join(text.split())


class _FakeModel:
    """Stands in for a SentenceTransformer: fixed dimension, constant vectors."""

    def __init__(self, dim: int):
        self.dim = dim

    def get_embedding_dimension(self):
        return self.dim

    def encode(self, texts, **kwargs):
        return np.full((len(texts), self.dim), 0.1)


def _fake_embedder(monkeypatch, dim: int = DIM):
    monkeypatch.setattr(EmbeddingGenerator, "load", lambda self: setattr(self, "model", _FakeModel(dim)))


class Workspace:
    """A config with two projects (``demo`` and ``other``) and a data dir."""

    def __init__(self, tmp_path: Path):
        self.root = tmp_path
        self.data = tmp_path / "data"
        self.config = tmp_path / "config.yaml"
        self.demo = tmp_path / "demo"
        self.other = tmp_path / "other"
        for base in (self.demo, self.other):
            (base / "docs").mkdir(parents=True)
            (base / "docs" / "guide.md").write_text("# Guide\n\nSome text for one chunk.\n", encoding="utf-8")
        (self.demo / "app.log").write_text("12:00:00 INFO started\n", encoding="utf-8")
        self.config.write_text(
            textwrap.dedent(
                f"""
                embedding:
                  model: "{MODEL}"
                  query_instruction: ""
                reranker:
                  enabled: false
                storage:
                  path: "{self.data.as_posix()}"
                  collection_prefix: "rag"
                projects:
                  - name: "demo"
                    description: "stamp guard"
                    base_path: "{self.demo.as_posix()}"
                    sources:
                      - pattern: "**/*.md"
                        type: documentation
                        description: "docs"
                      - pattern: "**/*.log"
                        type: log
                        description: "logs"
                  - name: "other"
                    description: "healthy project"
                    base_path: "{self.other.as_posix()}"
                    sources:
                      - pattern: "**/*.md"
                        type: documentation
                        description: "docs"
                """
            ),
            encoding="utf-8",
        )

    def client(self):
        return chromadb.PersistentClient(path=str(self.data))

    def collection(self, project: str = "demo"):
        return self.client().get_collection(f"rag_{project}")

    def make_collection(
        self,
        project: str = "demo",
        dim: int = DIM,
        stamp: CollectionStamp | None = None,
        records: int = 1,
        file_path: str = "docs/guide.md",
    ):
        """A legacy collection (``hnsw:space`` in the metadata), optionally
        stamped, holding ``records`` chunks of length ``dim``."""
        metadata = {"description": "legacy", "hnsw:space": "cosine"}
        if stamp is not None:
            metadata.update(stamp_metadata(stamp))
        col = self.client().get_or_create_collection(f"rag_{project}", metadata=metadata)
        if records:
            col.add(
                ids=[f"keep-{i}" for i in range(records)],
                embeddings=[[0.5] * dim for _ in range(records)],
                documents=[f"stored chunk {i}" for i in range(records)],
                metadatas=[{"file_path": file_path, "file_hash": "old"} for _ in range(records)],
            )
        return col

    def ids(self, project: str = "demo") -> list[str]:
        return sorted(self.collection(project).get()["ids"])

    def metadata(self, project: str = "demo") -> dict:
        return dict(self.collection(project).metadata or {})


@pytest.fixture
def ws(tmp_path, monkeypatch):
    for name in ("RAG_CONFIG_PATH", "HF_HUB_OFFLINE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("RAG_OBSERVABILITY_STDERR", "0")
    return Workspace(tmp_path)


def _store(ws: Workspace, identity: CollectionStamp = CONFIGURED) -> ChromaStore:
    config = ConfigLoader(ws.config).load()
    store = ChromaStore(config.storage, identity_provider=lambda: identity)
    store.connect()
    return store


def _pipeline(ws: Workspace, monkeypatch, dim: int = DIM) -> tuple[IndexingPipeline, object]:
    from rag_mcp.collection_stamp import identity_of

    _fake_embedder(monkeypatch, dim)
    config = ConfigLoader(ws.config).load()
    embedder = EmbeddingGenerator(MODEL)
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
    return pipeline, config


def _warnings(err: str) -> list[str]:
    return [line for line in err.splitlines() if line.startswith("[stamp] warning: ")]


# ---------------------------------------------------------------------------
# Write path: rows W2, W2a, W3, W4
# ---------------------------------------------------------------------------


def test_w2_empty_unstamped_collection_is_stamped_without_a_warning(ws, capsys):
    ws.make_collection(records=0)
    store = _store(ws)
    decision = store.ensure_writable(ws.collection())
    assert decision.row == "W2" and decision.verdict is Verdict.STAMP_THEN_ACCEPT
    assert read_stamp(ws.metadata()) == CONFIGURED
    assert ws.metadata()["description"] == "legacy"
    assert _warnings(capsys.readouterr().err) == []


def test_w3_matching_unstamped_collection_is_stamped_with_one_warning(ws, capsys):
    ws.make_collection(records=2)
    store = _store(ws)
    decision = store.ensure_writable(ws.collection())
    assert decision.row == "W3"
    assert read_stamp(ws.metadata()) == CONFIGURED
    assert ws.metadata()["description"] == "legacy"
    assert ws.collection().configuration_json["hnsw"]["space"] == "cosine"
    assert ws.ids() == ["keep-0", "keep-1"]
    # Memoized for the run, and the read path now sees a stamped collection.
    assert store.ensure_writable(ws.collection()) is decision
    assert store.stamp_verdict(ws.collection()).reasons == {Reason.MATCH}
    warnings = _warnings(capsys.readouterr().err)
    assert warnings == [
        "[stamp] warning: Collection 'rag_demo' has no embedding stamp, so the model that "
        "produced its vectors is not recorded. This index run records it now."
    ]


def test_w4_unstamped_384_stored_and_1024_configured_is_rejected(ws):
    ws.make_collection(dim=384, records=2)
    store = _store(ws, CollectionStamp("BAAI/bge-m3", 1024, ""))
    before = ws.metadata()
    with pytest.raises(StampMismatchError) as excinfo:
        store.ensure_writable(ws.collection())
    message = str(excinfo.value)
    assert message == (
        "Collection 'rag_demo' has no embedding stamp and its stored vectors have dimension 384, "
        "but the configured model 'BAAI/bge-m3' produces dimension 1024. Nothing was written to it. "
        "To rebuild it with the configured model, run: rag-mcp index --reset --project demo"
    )
    assert excinfo.value.reset_command == format_reset_command("demo")
    assert ws.metadata() == before, "no stamp is written on a rejection"
    assert ws.ids() == ["keep-0", "keep-1"]


def test_w2a_unreadable_stored_dimension_is_rejected_without_a_reset_command(ws):
    ws.make_collection(dim=9000, records=1)
    store = _store(ws)
    before = ws.metadata()
    with pytest.raises(StoredDimUnreadableError) as excinfo:
        store.ensure_writable(ws.collection())
    message = str(excinfo.value)
    assert "'rag_demo'" in message and "9000" in message
    assert "rag-mcp" not in message and "--reset" not in message
    assert STAMP_MODEL_KEY not in ws.metadata() and ws.metadata() == before
    assert ws.ids() == ["keep-0"]
    with pytest.raises(RuntimeError, match="before ensure_writable"):
        store.upsert_chunks(ws.collection(), "x.md", ["x"], [[0.1] * DIM], {})


# ---------------------------------------------------------------------------
# Read path: rows R1a and R1
# ---------------------------------------------------------------------------


def test_r1a_unreadable_dimension_on_the_read_path_names_the_value_and_no_command(ws):
    ws.make_collection(dim=9000, records=1)
    store = _store(ws)
    before = ws.metadata()
    decision = store.stamp_verdict(ws.collection(), stored_dim=9000)
    assert decision.row == "R1a" and decision.verdict is Verdict.REJECT
    message = describe_unreadable_dim("rag_demo", 9000)
    assert "'rag_demo'" in message and "9000" in message and "rag-mcp" not in message
    assert ws.metadata() == before


def test_r1_unstamped_read_accepts_leaves_metadata_and_warns_once(ws, capsys):
    ws.make_collection(records=1)
    store = _store(ws)
    before = ws.metadata()
    for _ in range(2):
        decision = store.stamp_verdict(ws.collection())  # a fresh handle each time
        assert decision.row == "R1" and decision.verdict is Verdict.ACCEPT
    assert ws.metadata() == before, "the read path never writes a stamp (R1.7)"
    assert _warnings(capsys.readouterr().err) == [
        "[stamp] warning: Collection 'rag_demo' has no embedding stamp, so the model that "
        "produced its vectors is not recorded. An index run of project 'demo' records it: "
        "rag-mcp index --project demo"
    ]


def test_query_instruction_difference_warns_once_and_keeps_the_stamp(ws, capsys):
    ws.make_collection(stamp=CollectionStamp(MODEL, DIM, "query: "), records=1)
    store = _store(ws)
    assert store.ensure_writable(ws.collection()).row == "W8"
    assert store.stamp_verdict(ws.collection()).reasons == {Reason.QUERY_INSTRUCTION_MISMATCH}
    assert read_stamp(ws.metadata()).query_instruction == "query: "
    assert _warnings(capsys.readouterr().err) == [
        "[stamp] warning: Collection 'rag_demo' was indexed with query instruction 'query: ', "
        "but the configured query instruction is ''. Searches use the configured one. "
        "No reindex is needed."
    ]


# ---------------------------------------------------------------------------
# Writes without ensure_writable()
# ---------------------------------------------------------------------------


def test_chunk_writes_need_an_accepted_collection(ws):
    from rag_mcp.log.log_indexer import LogIndexer

    ws.make_collection(records=1)
    store = _store(ws)
    col = ws.collection()
    with pytest.raises(RuntimeError, match="before ensure_writable"):
        store.upsert_chunks(col, "x.md", ["x"], [[0.1] * DIM], {})
    with pytest.raises(RuntimeError, match="before ensure_writable"):
        store.delete_file_chunks(col, "docs/guide.md")
    log_indexer = LogIndexer(MagicMock(), MagicMock(), MagicMock(), MagicMock(), store)
    with pytest.raises(RuntimeError, match="before ensure_writable"):
        log_indexer._store_offset(col, "app.log", 10)
    assert ws.ids() == ["keep-0"]


def test_offset_tracker_vector_takes_the_identity_dimension(ws):
    from rag_mcp.log.log_indexer import LogIndexer

    ws.make_collection(records=0)
    store = _store(ws, CollectionStamp(MODEL, 7, ""))
    col = ws.collection()
    store.ensure_writable(col)
    LogIndexer(MagicMock(), MagicMock(), MagicMock(), MagicMock(), store)._store_offset(col, "app.log", 10)
    assert store.stored_dim(ws.collection()) == 7


_WRITE_CALLS = {"upsert", "upsert_chunks", "delete_file_chunks"}

# Module -> the guard it must call, and how many times (one per writer that
# opens a collection). chroma_store and log_indexer check per write.
_GUARDS = {
    "src/rag_mcp/chroma_store.py": ("require_accepted", 2),
    "src/rag_mcp/log/log_indexer.py": ("require_accepted", 2),
    "src/rag_mcp/indexing_pipeline.py": ("ensure_writable", 2),
    "src/rag_mcp/tools/management.py": ("stamp_rejection", 3),
    "src/rag_mcp/tools/logs.py": ("stamp_rejection", 1),
    "src/rag_mcp/_indexer.py": ("_ensure_writable_or_exit", 2),
    "indexer.py": ("_ensure_writable_or_exit", 2),
}


def _calls(tree: ast.AST, names: set[str]) -> list[str]:
    found = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            func = node.func
            name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", None)
            if name in names:
                found.append(name)
    return found


def test_every_module_that_writes_chunks_runs_the_stamp_guard():
    """A new writer that calls upsert/upsert_chunks/delete_file_chunks without
    the guard fails here, and so does a removed guard call."""
    sources = list((_REPO / "src" / "rag_mcp").rglob("*.py")) + [_REPO / "indexer.py", _REPO / "server.py"]
    writers = {}
    for path in sources:
        tree = ast.parse(path.read_text(encoding="utf-8"))
        if _calls(tree, _WRITE_CALLS):
            writers[path.relative_to(_REPO).as_posix()] = tree
    assert set(writers) == set(_GUARDS), "a module writes chunks without a registered stamp guard"
    for module, (guard, expected) in _GUARDS.items():
        count = len(_calls(writers[module], {guard}))
        assert count == expected, f"{module}: {guard} called {count} times, expected {expected}"


# ---------------------------------------------------------------------------
# Every Collection_Writer keeps the chunks of a rejected collection
# ---------------------------------------------------------------------------

_REJECTED = "Error: Collection 'rag_demo' was indexed with embedding model 'old-model', but the configured model is 'fake-model'."


def test_pipeline_index_project_rejects_before_any_write(ws, monkeypatch):
    ws.make_collection(stamp=OLD, records=1)
    pipeline, config = _pipeline(ws, monkeypatch)
    with pytest.raises(StampMismatchError, match="old-model"):
        pipeline.index_project(config.projects[0])
    assert ws.ids() == ["keep-0"]
    assert read_stamp(ws.metadata()) == OLD


def test_pipeline_prune_rejects_before_any_delete(ws, monkeypatch):
    ws.make_collection(stamp=OLD, records=1, file_path="docs/deleted.md")
    pipeline, config = _pipeline(ws, monkeypatch)
    with pytest.raises(StampMismatchError):
        pipeline.prune_project(config.projects[0])
    assert ws.ids() == ["keep-0"]


@pytest.fixture
def tool_ctx(ws, monkeypatch):
    from rag_mcp.tools import ToolContext, logs, management
    from rag_mcp.collection_stamp import identity_of

    _fake_embedder(monkeypatch)
    loader = ConfigLoader(ws.config)
    config = loader.load()
    embedder = EmbeddingGenerator(MODEL)

    def ensure_loaded():
        if embedder.model is None:
            embedder.load()

    def identity():
        # Like the Server's provider: load the model first (R1.9).
        ensure_loaded()
        return identity_of(embedder)

    store = ChromaStore(config.storage, identity_provider=identity)
    store.connect()
    ctx = ToolContext(
        config=config,
        loader=loader,
        store=store,
        embedding_gen=embedder,
        ensure_model_loaded=ensure_loaded,
        reindex_in_progress=lambda: False,
        indexing_cancelled=lambda: False,
        set_indexing_cancelled=lambda v: None,
    )
    monkeypatch.setattr(management, "_ctx", ctx)
    monkeypatch.setattr(logs, "_ctx", ctx)
    monkeypatch.setattr(loader, "save", lambda cfg: None)
    return SimpleNamespace(management=management, logs=logs)


def test_mcp_indexing_tools_return_the_rejection_and_write_nothing(ws, tool_ctx):
    ws.make_collection(stamp=OLD, records=1)
    m = tool_ctx.management
    results = {
        "add_file": m._add_file_sync(str(ws.demo / "docs" / "guide.md"), "demo"),
        "add_folder": m._add_folder_sync(str(ws.demo / "docs"), "demo"),
        "add_pattern": m._add_pattern_sync("demo", "docs/*.md"),
        "index_log_file": tool_ctx.logs._index_log_file_sync("app.log", "demo"),
    }
    for tool, text in results.items():
        assert text.startswith(_REJECTED), f"{tool}: {text}"
        assert "rag-mcp index --reset --project demo" in text, tool
    assert ws.ids() == ["keep-0"]
    assert read_stamp(ws.metadata()) == OLD


@pytest.mark.parametrize("mode", ["--add-folder", "--add-pattern"])
def test_inline_indexer_add_modes_exit_1_and_write_nothing(ws, monkeypatch, capsys, mode):
    from rag_mcp import _indexer

    _fake_embedder(monkeypatch)
    ws.make_collection(stamp=OLD, records=1)
    monkeypatch.setenv("RAG_CONFIG_PATH", str(ws.config))
    extra = ["--path", str(ws.demo / "docs")] if mode == "--add-folder" else ["--pattern", "docs/*.md"]
    monkeypatch.setattr(sys, "argv", ["rag-mcp", mode, "--project", "demo", *extra])
    with pytest.raises(SystemExit) as excinfo:
        _indexer._run_inline()
    assert excinfo.value.code == 1
    assert _REJECTED[len("Error: "):] in _flat(capsys.readouterr().out)
    assert ws.ids() == ["keep-0"]


def _root_indexer(ws, monkeypatch):
    monkeypatch.setenv("RAG_CONFIG_PATH", str(ws.config))
    spec = importlib.util.spec_from_file_location("root_indexer_under_test", _REPO / "indexer.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("handler", ["handle_add_folder", "handle_add_pattern"])
def test_root_indexer_add_modes_exit_1_and_write_nothing(ws, monkeypatch, capsys, handler):
    _fake_embedder(monkeypatch)
    ws.make_collection(stamp=OLD, records=1)
    module = _root_indexer(ws, monkeypatch)
    args = argparse.Namespace(
        project="demo",
        path=str(ws.demo / "docs") if handler == "handle_add_folder" else None,
        pattern="**/*" if handler == "handle_add_folder" else "docs/*.md",
        type="documentation",
        description="",
    )
    with pytest.raises(SystemExit) as excinfo:
        getattr(module, handler)(args)
    assert excinfo.value.code == 1
    assert _REJECTED[len("Error: "):] in _flat(capsys.readouterr().out)
    assert ws.ids() == ["keep-0"]


# ---------------------------------------------------------------------------
# Propagation: per-file handlers, Indexer exit status, Server reindex
# ---------------------------------------------------------------------------


def test_chroma_dimension_rejection_inside_the_pipeline_is_not_swallowed(ws, monkeypatch):
    """A collection whose records were all deleted keeps its dimension (8). It
    is unstamped and empty, so W2 stamps it with the configured dimension (4)
    and the first upsert is refused by ChromaDB (R2.14)."""
    col = ws.make_collection(dim=8, records=1)
    col.delete(ids=["keep-0"])
    pipeline, config = _pipeline(ws, monkeypatch, dim=DIM)
    with pytest.raises(StampMismatchError) as excinfo:
        pipeline.index_project(config.projects[0])
    assert isinstance(excinfo.value.__cause__, InvalidArgumentError)
    assert str(excinfo.value) == (
        "ChromaDB rejected a write to collection 'rag_demo': its stored vectors have dimension 8, "
        "but the configured model 'fake-model' produces dimension 4. To rebuild it with the "
        "configured model, run: rag-mcp index --reset --project demo"
    )
    assert ws.ids() == []


def test_indexer_continues_after_a_rejected_project_and_exits_1(ws, monkeypatch, capsys):
    from rag_mcp import _indexer

    _fake_embedder(monkeypatch)
    ws.make_collection(stamp=OLD, records=1)
    monkeypatch.setenv("RAG_CONFIG_PATH", str(ws.config))
    monkeypatch.setattr(sys, "argv", ["rag-mcp"])
    with pytest.raises(SystemExit) as excinfo:
        _indexer._run_inline()
    assert excinfo.value.code == 1
    out = _flat(capsys.readouterr().out)
    assert "Rejected demo: Collection 'rag_demo' was indexed with embedding model 'old-model'" in out
    assert "Indexing finished with errors in 1 project(s): demo" in out
    assert ws.ids() == ["keep-0"]
    assert len(ws.ids("other")) == 1, "the healthy project after the rejected one is indexed"
    assert read_stamp(ws.metadata("other")) == CONFIGURED


_SERVER_RUNNER = textwrap.dedent(
    """
    import runpy, sys
    import numpy as np
    sys.path.insert(0, {src!r})
    from rag_mcp.embedding_generator import EmbeddingGenerator

    class FakeModel:
        def get_embedding_dimension(self):
            return {dim}
        def encode(self, texts, **kwargs):
            return np.full((len(texts), {dim}), 0.1)

    EmbeddingGenerator.load = lambda self: setattr(self, "model", FakeModel())
    sys.argv = [{server!r}, "--reindex"]
    runpy.run_path({server!r}, run_name="__main__")
    """
)


def test_server_background_reindex_continues_after_a_rejected_project(ws, tmp_path):
    ws.make_collection(stamp=OLD, records=1)
    runner = tmp_path / "server_runner.py"
    runner.write_text(
        _SERVER_RUNNER.format(src=str(_SRC_DIR), dim=DIM, server=str(_REPO / "server.py")),
        encoding="utf-8",
    )
    env = dict(os.environ, RAG_CONFIG_PATH=str(ws.config), RAG_OBSERVABILITY_STDERR="0", HF_HUB_OFFLINE="1")
    proc = subprocess.Popen(
        [sys.executable, str(runner)],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, encoding="utf-8", errors="replace", env=env,
    )
    lines: list[str] = []
    deadline = time.monotonic() + 120
    try:
        while time.monotonic() < deadline:
            line = proc.stderr.readline()
            if not line:
                break
            lines.append(line.rstrip("\n"))
            if line.startswith("[reindex] Done") or line.startswith("[reindex] Failed"):
                break
    finally:
        proc.kill()
        proc.communicate(timeout=30)
    err = "\n".join(lines)
    assert "[reindex] [1/2] demo: rejected: Collection 'rag_demo' was indexed with embedding model 'old-model'" in err, err
    assert "[reindex] [2/2] other: 1 chunks" in err, err
    assert "[reindex] Done: 1 chunks" in err, err
    assert ws.ids() == ["keep-0"]


# ---------------------------------------------------------------------------
# Task 4.1: the existing deployment (3 unstamped projects, one of them logs)
# ---------------------------------------------------------------------------


class LegacyDeployment:
    """Three projects indexed by 1.2.1: collections created with
    ``metadata={"description": ..., "hnsw:space": "cosine"}`` and no stamp,
    holding chunks of the configured dimension in the shape the 1.2.1
    pipeline wrote them. ``logs`` also holds a log chunk and an offset
    tracker record."""

    PROJECTS = {
        "docs": ("documentation", "**/*.md", {"guide.md": "# Guide\n\nInstall the server.\n"}),
        "code": ("source", "**/*.py", {"app.py": "def main():\n    return 'hello'\n"}),
        "logs": ("documentation", "**/*.md", {"notes.md": "# Notes\n\nLog notes.\n"}),
    }
    LOG_TEXT = "12:00:00 INFO device started\n"

    def __init__(self, tmp_path: Path):
        self.data = tmp_path / "data"
        self.config = tmp_path / "config.yaml"
        self.bases = {name: tmp_path / name for name in self.PROJECTS}
        lines = [
            "embedding:",
            f'  model: "{MODEL}"',
            '  query_instruction: ""',
            "reranker:",
            "  enabled: false",
            "storage:",
            f'  path: "{self.data.as_posix()}"',
            '  collection_prefix: "rag"',
            "projects:",
        ]
        for name, (ftype, pattern, files) in self.PROJECTS.items():
            base = self.bases[name]
            base.mkdir()
            for fname, text in files.items():
                (base / fname).write_text(text, encoding="utf-8")
            lines += [
                f'  - name: "{name}"',
                f'    description: "{name} project"',
                f'    base_path: "{base.as_posix()}"',
                "    sources:",
                f'      - pattern: "{pattern}"',
                f"        type: {ftype}",
                f'        description: "{name} files"',
            ]
            if name == "logs":
                (base / "app.log").write_text(self.LOG_TEXT, encoding="utf-8")
                lines += [
                    '      - pattern: "**/*.log"',
                    "        type: log",
                    '        description: "device logs"',
                ]
        self.config.write_text("\n".join(lines) + "\n", encoding="utf-8")
        self._build()

    def client(self):
        return chromadb.PersistentClient(path=str(self.data))

    def _build(self):
        reader = FileReader()
        client = self.client()
        for name, (ftype, pattern, files) in self.PROJECTS.items():
            col = client.get_or_create_collection(
                f"rag_{name}", metadata={"description": f"{name} project", "hnsw:space": "cosine"}
            )
            for fname in files:
                content = reader.read(self.bases[name] / fname, self.bases[name])
                col.add(
                    ids=[f"{content.relative_path}::chunk_0"],
                    embeddings=[[0.5] * DIM],
                    documents=[f"legacy chunk of {content.relative_path}"],
                    metadatas=[{
                        "file_path": content.relative_path,
                        "file_type": ftype,
                        "file_hash": content.file_hash,
                        "project": name,
                        "source_description": f"{name} files",
                        "chunk_index": 0,
                        "total_chunks": 1,
                    }],
                )
            if name == "logs":
                size = len(self.LOG_TEXT.encode("utf-8"))
                col.add(
                    ids=["__offset__app.log", "app.log::log_chunk_0_0"],
                    embeddings=[[0.0] * DIM, [0.5] * DIM],
                    documents=["", "legacy chunk of app.log"],
                    metadatas=[
                        {"file_path": "app.log", "byte_offset": size, "record_type": "offset_tracker",
                         "last_indexed_at": "2026-01-01T00:00:00Z"},
                        {"file_path": "app.log", "file_type": "log", "project": "logs",
                         "source_description": "device logs", "record_type": "log_event",
                         "chunk_index": 0, "total_chunks": 0},
                    ],
                )

    def snapshot(self) -> dict[str, dict[str, str]]:
        """Every record id and its document, per collection."""
        out = {}
        for name in self.PROJECTS:
            got = self.client().get_collection(f"rag_{name}").get(include=["documents"])
            out[name] = dict(zip(got["ids"], got["documents"]))
        return out


def _search(deployment: LegacyDeployment, monkeypatch, query: str) -> tuple[str, ChromaStore]:
    """search_docs over every project, through a store of its own (one
    process), as the Server runs it."""
    from rag_mcp.collection_stamp import identity_of
    from rag_mcp.tools import ToolContext, search

    loader = ConfigLoader(deployment.config)
    config = loader.load()
    embedder = EmbeddingGenerator(MODEL)
    embedder.load()
    store = ChromaStore(config.storage, identity_provider=lambda: identity_of(embedder))
    store.connect()
    ctx = ToolContext(
        config=config, loader=loader, store=store, embedding_gen=embedder,
        ensure_model_loaded=lambda: None, reindex_in_progress=lambda: False,
        indexing_cancelled=lambda: False, set_indexing_cancelled=lambda v: None,
        reranker=None, ensure_reranker_loaded=lambda: None,
    )
    monkeypatch.setattr(search, "_ctx", ctx)
    return search._search_docs_sync(query, top_k=10), store


def test_existing_deployment_stamps_in_place(tmp_path, monkeypatch, capsys):
    """Row W3 for the live store: three unstamped projects whose stored
    dimension matches the configured model are stamped in place by the next
    index run. Nothing is re-embedded, one warning per collection, and
    search works before and after (rows R1 and R5). Requirements 1.3, 4.2,
    4.3, 4.7, 4.8, 4.11 and 23.18."""
    from rag_mcp import _indexer

    for name in ("RAG_CONFIG_PATH", "HF_HUB_OFFLINE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("RAG_OBSERVABILITY_STDERR", "0")
    _fake_embedder(monkeypatch)
    deployment = LegacyDeployment(tmp_path)
    before = deployment.snapshot()
    names = list(LegacyDeployment.PROJECTS)

    # Before the upgrade: every collection is unstamped and searchable (R1).
    answer, store = _search(deployment, monkeypatch, "install")
    for name in names:
        col = deployment.client().get_collection(f"rag_{name}")
        assert store.stamp_verdict(col).row == "R1"
    assert "legacy chunk of guide.md" in answer and "legacy chunk of app.py" in answer
    capsys.readouterr()

    # The index run: one store, one process.
    monkeypatch.setenv("RAG_CONFIG_PATH", str(deployment.config))
    monkeypatch.setattr(sys, "argv", ["rag-mcp"])
    _indexer._run_inline()  # no SystemExit: nothing was rejected
    captured = capsys.readouterr()
    out = _flat(captured.out)
    assert "Indexing complete! Total: 0 chunks" in out, "unchanged files are not re-embedded"
    assert _warnings(captured.err) == [
        f"[stamp] warning: Collection 'rag_{name}' has no embedding stamp, so the model that "
        f"produced its vectors is not recorded. This index run records it now."
        for name in names
    ]

    # Stamped in place: same records, description kept, hnsw:space key gone,
    # cosine still the distance function.
    assert deployment.snapshot() == before, "no reindex: every stored record is unchanged"
    for name in names:
        fresh = deployment.client().get_collection(f"rag_{name}")
        assert read_stamp(fresh.metadata) == CONFIGURED
        assert fresh.metadata["description"] == f"{name} project"
        assert "hnsw:space" not in fresh.metadata
        assert fresh.configuration_json["hnsw"]["space"] == "cosine"

    # A second run sees stamped collections: no warning, nothing rewritten.
    _indexer._run_inline()
    assert _warnings(capsys.readouterr().err) == []
    assert deployment.snapshot() == before

    # After the upgrade: searches still work and the read path takes row R5.
    answer, store = _search(deployment, monkeypatch, "install")
    for name in names:
        col = deployment.client().get_collection(f"rag_{name}")
        decision = store.stamp_verdict(col)
        assert decision.row == "R5" and decision.reasons == {Reason.MATCH}
    assert "legacy chunk of guide.md" in answer and "legacy chunk of app.py" in answer
    assert _warnings(capsys.readouterr().err) == []

