"""index_log_file reads a log in batches of 10,000 lines. Each batch must
number its lines from the start of the file: the chunk ids are
``<file>::line_<n>``, so a batch numbered from 1 replaced the batch before
and only the last 10,000 lines stayed in the index. The tests use batches
of 1,000 lines (LOG_BATCH_LINES) to run fast."""

import pytest

from rag_mcp.config_loader import ProjectConfig, SourcePattern
from rag_mcp.tools import logs

BATCH = 1_000
LINES = 2_500  # three batches: 1,000 + 1,000 + 500


@pytest.fixture(autouse=True)
def _small_batches(monkeypatch):
    monkeypatch.setattr(logs, "LOG_BATCH_LINES", BATCH)


def _log_line(i: int) -> str:
    return f"2026-12-25T{(i // 3600) % 24:02d}:{(i // 60) % 60:02d}:{i % 60:02d}Z INFO device {i % 7} event {i}"


def _setup(env):
    base = env.tmp_path / "logs"
    base.mkdir()
    with open(base / "big.log", "w", encoding="utf-8") as f:
        for i in range(LINES):
            f.write(_log_line(i) + "\n")
    env.config.projects.append(ProjectConfig(
        name="logs", description="logs", base_path=str(base),
        sources=[SourcePattern(pattern="*.log", type="log", description="Logs")],
    ))
    env.loader.save(env.config)


def _stored(env):
    col = env.client().get_collection("rag_logs")
    got = col.get(include=["documents", "metadatas"])
    return got["ids"], got["documents"], got["metadatas"]


def test_every_batch_keeps_its_lines(env):
    _setup(env)
    out = logs._index_log_file_sync("big.log", "logs")
    assert out.startswith(f"Log indexing complete: {LINES} chunks"), out

    ids, docs, metas = _stored(env)
    assert len(ids) == LINES
    assert sorted(m["line_start"] for m in metas) == list(range(1, LINES + 1))
    by_line = {m["line_start"]: d for d, m in zip(docs, metas)}
    for line in (1, BATCH, BATCH + 1, 2 * BATCH + 1, LINES):
        assert f"event {line - 1}" in by_line[line], line


def test_running_it_again_replaces_and_does_not_duplicate(env):
    _setup(env)
    logs._index_log_file_sync("big.log", "logs")
    logs._index_log_file_sync("big.log", "logs")
    ids, _, _ = _stored(env)
    assert len(ids) == len(set(ids)) == LINES


def test_running_it_again_repairs_an_index_of_the_old_numbering(env):
    """The old numbering stored the last batch under line_1 .. line_500."""
    _setup(env)
    logs._index_log_file_sync("big.log", "logs")
    col = env.client().get_collection("rag_logs")
    wrong = col.get(ids=[f"big.log::line_{n}" for n in range(1, LINES - 2 * BATCH + 1)], include=["embeddings", "metadatas"])
    col.upsert(
        ids=wrong["ids"],
        embeddings=wrong["embeddings"],
        documents=[_log_line(2 * BATCH + n) for n in range(LINES - 2 * BATCH)],
        metadatas=wrong["metadatas"],
    )

    logs._index_log_file_sync("big.log", "logs")

    _, docs, metas = _stored(env)
    by_line = {m["line_start"]: d for d, m in zip(docs, metas)}
    assert all(f"event {line - 1}" in by_line[line] for line in range(1, LINES + 1))
