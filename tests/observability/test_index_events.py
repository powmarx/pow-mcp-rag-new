"""Plan item P2-2: indexing writes structured events.

``index_run`` once per ``index_project`` call whatever the outcome,
``index_file_failure`` once per file that failed while the run went on, and
``index_prune`` once per ``prune_project`` on an existing collection. A real
store in a temporary folder and an embedder double, so no model is loaded.
"""

import json
import sys
from pathlib import Path
from unittest.mock import MagicMock

import chromadb
import numpy as np
import pytest

_REPO = Path(__file__).parent.parent.parent
sys.path.insert(0, str(_REPO / "src"))

from rag_mcp import observability
from rag_mcp.chroma_store import ChromaStore
from rag_mcp.chunker import Chunker
from rag_mcp.collection_stamp import CollectionStamp, StampMismatchError, identity_of, stamp_metadata
from rag_mcp.config_loader import ConfigLoader
from rag_mcp.embedding_generator import EmbeddingGenerator
from rag_mcp.file_reader import FileReader
from rag_mcp.indexing_pipeline import IndexingPipeline
from rag_mcp.log.log_indexer import LogIndexer

DIM = 4


class FakeModel:
    """Fails on any text containing BAD, like a tokenizer error would."""

    def get_embedding_dimension(self):
        return DIM

    def encode(self, texts, **kwargs):
        if any("BAD" in t for t in texts):
            raise RuntimeError("boom")
        return np.full((len(texts), DIM), 0.1)


@pytest.fixture
def ws(tmp_path, monkeypatch):
    for name in ("RAG_CONFIG_PATH", observability.ENV_LOG_PATH):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv(observability.ENV_STDERR, "0")
    monkeypatch.setattr(EmbeddingGenerator, "load", lambda gen: setattr(gen, "model", FakeModel()))
    base = tmp_path / "docs"
    base.mkdir()
    (base / "good.md").write_text("# Good\n\nText that indexes.\n", encoding="utf-8")
    (base / "bad.md").write_text("# Bad\n\nBAD text that fails.\n", encoding="utf-8")
    (base / "folder.md").mkdir()  # matches the pattern, is not a file: skipped
    (base / "manual.pdf").write_bytes(b"%PDF-1.4")
    (base / "manual.md").write_text("# Manual\n\nConverted text.\n", encoding="utf-8")  # newer: the PDF is skipped
    (base / "app.log").write_text("12:00:00 INFO device started\n", encoding="utf-8")
    config = tmp_path / "config.yaml"
    config.write_text(
        "\n".join([
            "embedding:", '  model: "fake-model"', "reranker:", "  enabled: false",
            "storage:", f'  path: "{(tmp_path / "data").as_posix()}"', '  collection_prefix: "rag"',
            "projects:", '  - name: "docs"', '    description: "d"', f'    base_path: "{base.as_posix()}"',
            "    sources:",
            '      - pattern: "**/*.md"', "        type: documentation", '        description: "md"',
            '      - pattern: "**/*.pdf"', "        type: documentation", '        description: "pdf"',
            '      - pattern: "**/*.log"', "        type: log", '        description: "log"',
        ]) + "\n",
        encoding="utf-8",
    )
    events = tmp_path / "events.jsonl"
    observability.configure(events)
    observability.reset_counters()
    yield type("WS", (), {"config": config, "data": tmp_path / "data", "base": base, "events": events})
    observability.configure(None)
    observability.reset_counters()


def _pipeline(ws):
    config = ConfigLoader(ws.config).load()
    embedder = EmbeddingGenerator("fake-model")
    embedder.load()
    store = ChromaStore(config.storage, identity_provider=lambda: identity_of(embedder))
    store.connect()
    pipeline = IndexingPipeline(
        config=config, file_reader=FileReader(), chunker=Chunker(config.chunking),
        embedding_gen=embedder, store=store, console=MagicMock(),
    )
    return pipeline, config.projects[0]


def _events(ws, name):
    lines = ws.events.read_text(encoding="utf-8").splitlines() if ws.events.exists() else []
    return [r for r in map(json.loads, lines) if r["event"] == name]


@pytest.fixture
def log_ok(monkeypatch):
    """The log file indexes one chunk, and its offset is stored."""
    monkeypatch.setattr(LogIndexer, "index_file", lambda self, **kw: (1, 30))


def test_a_run_reports_matched_processed_skipped_failed_and_chunks(ws, log_ok):
    pipeline, project = _pipeline(ws)
    chunks = pipeline.index_project(project)
    (run,) = _events(ws, "index_run")
    # matched: good, bad, folder, manual (md), manual (pdf), app.log
    assert {k: run[k] for k in ("project", "collection", "reset", "outcome", "files_matched",
                                "files_processed", "files_skipped", "files_failed", "chunks")} == {
        "project": "docs", "collection": "rag_docs", "reset": False, "outcome": "ok",
        "files_matched": 6, "files_processed": 3, "files_skipped": 2, "files_failed": 1, "chunks": chunks,
    }
    assert run["level"] == "WARNING", "a run with a failed file is a warning"
    assert run["message"].startswith("index run of docs: 6 files matched, 3 processed, 2 skipped, 1 failed, ")
    assert "error" not in run and "error_type" not in run
    (failure,) = _events(ws, "index_file_failure")
    assert {k: failure[k] for k in ("level", "project", "file", "stage", "error_type", "error")} == {
        "level": "WARNING", "project": "docs", "file": "bad.md", "stage": "index",
        "error_type": "RuntimeError", "error": "boom",
    }
    assert failure["message"] == "failed to index bad.md in docs: RuntimeError: boom"


def test_a_clean_run_is_info(ws, log_ok):
    (ws.base / "bad.md").unlink()
    pipeline, project = _pipeline(ws)
    pipeline.index_project(project, reset=True)
    (run,) = _events(ws, "index_run")
    assert (run["level"], run["outcome"], run["files_failed"], run["reset"]) == ("INFO", "ok", 0, True)
    assert _events(ws, "index_file_failure") == []


def test_log_indexing_and_offset_failures_are_file_failures(ws, monkeypatch):
    (ws.base / "bad.md").unlink()
    (ws.base / "second.log").write_text("12:00:01 INFO more\n", encoding="utf-8")

    def index_file(self, file_path, **kw):
        if file_path == "app.log":
            raise ValueError("cannot parse")
        return 1, 20

    monkeypatch.setattr(LogIndexer, "index_file", index_file)
    monkeypatch.setattr(LogIndexer, "_store_offset", lambda self, *a: (_ for _ in ()).throw(OSError("disk full")))
    pipeline, project = _pipeline(ws)
    pipeline.index_project(project)
    failures = sorted((f["file"], f["stage"], f["error_type"]) for f in _events(ws, "index_file_failure"))
    assert failures == [("app.log", "index", "ValueError"), ("second.log", "offset", "OSError")]
    offset = [f for f in _events(ws, "index_file_failure") if f["stage"] == "offset"][0]
    assert offset["message"] == "failed to store the log offset of second.log in docs: OSError: disk full"
    (run,) = _events(ws, "index_run")
    assert run["files_failed"] == 2


def test_a_cancelled_run(ws):
    pipeline, project = _pipeline(ws)
    pipeline.index_project(project, is_cancelled=lambda: True)
    (run,) = _events(ws, "index_run")
    assert (run["outcome"], run["files_processed"], run["level"]) == ("cancelled", 0, "INFO")
    assert run["message"].endswith(" (cancelled)")


def test_a_rejected_run_names_the_error_and_still_raises(ws):
    chromadb.PersistentClient(path=str(ws.data)).create_collection(
        "rag_docs", metadata={"description": "d", **stamp_metadata(CollectionStamp("old-model", DIM, ""))}
    )
    pipeline, project = _pipeline(ws)
    with pytest.raises(StampMismatchError) as excinfo:
        pipeline.index_project(project)
    (run,) = _events(ws, "index_run")
    assert (run["level"], run["outcome"], run["error_type"]) == ("ERROR", "rejected", "StampMismatchError")
    assert run["error"] == str(excinfo.value)[:500]
    assert run["message"].startswith("index run of docs rejected: Collection 'rag_docs' was indexed with embedding model 'old-model'")


def test_another_exception_is_an_error_run(ws, monkeypatch):
    pipeline, project = _pipeline(ws)
    monkeypatch.setattr(pipeline.store, "get_or_create_collection", lambda *a: (_ for _ in ()).throw(RuntimeError("database is locked")))
    with pytest.raises(RuntimeError):
        pipeline.index_project(project)
    (run,) = _events(ws, "index_run")
    assert (run["outcome"], run["error_type"], run["error"]) == ("error", "RuntimeError", "database is locked")
    assert run["message"] == "index run of docs failed: RuntimeError: database is locked"


def test_a_missing_base_path_is_an_error_run(ws):
    pipeline, project = _pipeline(ws)
    project.base_path = str(ws.base / "gone")
    assert pipeline.index_project(project) == 0
    (run,) = _events(ws, "index_run")
    assert run["outcome"] == "error" and "error_type" not in run
    assert run["error"] == f"base path does not exist: {project.base_path}"


def test_prune_reports_checked_and_pruned_files(ws, log_ok):
    pipeline, project = _pipeline(ws)
    pipeline.index_project(project)
    (ws.base / "good.md").unlink()
    assert pipeline.prune_project(project) == 1
    (prune,) = _events(ws, "index_prune")
    assert {k: prune[k] for k in ("level", "project", "collection", "outcome", "files_pruned")} == {
        "level": "INFO", "project": "docs", "collection": "rag_docs", "outcome": "ok", "files_pruned": 1,
    }
    assert prune["message"].startswith(f"pruned 1 of {prune['files_checked']} indexed files from docs in ")


def test_a_rejected_prune(ws):
    chromadb.PersistentClient(path=str(ws.data)).create_collection(
        "rag_docs", metadata={"description": "d", **stamp_metadata(CollectionStamp("old-model", DIM, ""))}
    )
    pipeline, project = _pipeline(ws)
    with pytest.raises(StampMismatchError):
        pipeline.prune_project(project)
    (prune,) = _events(ws, "index_prune")
    assert (prune["level"], prune["outcome"], prune["files_pruned"]) == ("ERROR", "rejected", 0)
    assert prune["message"].startswith("prune of docs rejected: Collection 'rag_docs'")


def test_live_counters_and_replay_agree(ws, log_ok):
    pipeline, project = _pipeline(ws)
    pipeline.index_project(project)
    pipeline.index_project(project, is_cancelled=lambda: True)
    (ws.base / "good.md").unlink()
    pipeline.prune_project(project)
    live = observability.get_metrics_snapshot()["indexing"]
    replay = observability.aggregate_events_from_log(ws.events)
    assert replay["indexing"] == live
    assert replay["file"]["lines_skipped"] == 0, "the indexing events are counted, not skipped"
    assert live["runs"] == 2 and live["by_outcome"] == {"cancelled": 1, "ok": 1}
    assert live["file_failures"] == {"total": 1, "by_stage": {"index": 1}, "by_error_type": {"RuntimeError": 1}}
    assert (live["prunes"], live["files_pruned_total"]) == (1, 1)
    text = observability.format_metrics_text(replay)
    assert f"Indexing: 2 run(s), {live['chunks_total']} chunk(s), 1 file failure(s), 1 prune(s) (1 file(s) pruned)" in text
    assert "  by outcome       : cancelled=1, ok=1" in text
    assert "  failures by stage: index=1" in text


def test_no_indexing_line_without_indexing_events():
    observability.reset_counters()
    assert "Indexing:" not in observability.format_metrics_text(observability.get_metrics_snapshot())
