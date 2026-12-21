"""Spec docker-deploy-hardening, task 2.4.

# Feature: docker-deploy-hardening, Property 2: Mismatch guard totality and agreement

Every input tuple matches exactly one write row, the verdict follows from the
row, unreadable stored dimensions are rejected on both paths, and a query
instruction difference never rejects.
"""

import sys
from pathlib import Path

from hypothesis import given, settings
from hypothesis import strategies as st

sys.path.insert(0, str(Path(__file__).parent.parent.parent / "src"))

from rag_mcp.collection_stamp import (
    MAX_DIM,
    MIN_DIM,
    CollectionStamp,
    Reason,
    Verdict,
    decide_read,
    decide_write,
)

model_ids = st.text(min_size=1, max_size=256)
dimensions = st.integers(min_value=MIN_DIM, max_value=MAX_DIM)
instructions = st.text(max_size=512)
stamps = st.builds(CollectionStamp, model_ids, dimensions, instructions)


@st.composite
def guard_inputs(draw):
    """Biased so that matching stamps and matching dimensions are drawn often:
    an unbiased generator would almost never produce the accept branches."""
    configured = draw(stamps)
    stamped = draw(st.one_of(
        st.none(),
        st.just(configured),
        stamps,
        st.builds(CollectionStamp, st.just(configured.embedding_model), dimensions, instructions),
        st.builds(CollectionStamp, model_ids, st.just(configured.embedding_dim), instructions),
        st.builds(CollectionStamp, st.just(configured.embedding_model), st.just(configured.embedding_dim), instructions),
    ))
    stored_dim = draw(st.one_of(
        st.none(),
        st.just(configured.embedding_dim),
        dimensions,
        st.integers(max_value=0),
        st.integers(min_value=MAX_DIM + 1),
    ))
    is_reset = draw(st.booleans())
    return stamped, stored_dim, configured, is_reset


def _readable(d):
    return d is not None and MIN_DIM <= d <= MAX_DIM


def _row_guards(stamped, stored, cfg, reset):
    """Each write row's guard, evaluated independently of the others."""
    s = stamped
    return {
        "W1": reset,
        "W2": not reset and s is None and stored is None,
        "W2a": not reset and s is None and stored is not None and not _readable(stored),
        "W3": not reset and s is None and _readable(stored) and stored == cfg.embedding_dim,
        "W4": not reset and s is None and _readable(stored) and stored != cfg.embedding_dim,
        "W5": not reset and s is not None and s.embedding_model != cfg.embedding_model and s.embedding_dim == cfg.embedding_dim,
        "W6": not reset and s is not None and s.embedding_model == cfg.embedding_model and s.embedding_dim != cfg.embedding_dim,
        "W7": not reset and s is not None and s.embedding_model != cfg.embedding_model and s.embedding_dim != cfg.embedding_dim,
        "W8": not reset and s is not None and s.embedding_model == cfg.embedding_model and s.embedding_dim == cfg.embedding_dim and s.query_instruction != cfg.query_instruction,
        "W9": not reset and s is not None and s == cfg,
    }


_REJECT_ROWS = {"W2a", "W4", "W5", "W6", "W7"}


@settings(max_examples=300)
@given(guard_inputs())
def test_mismatch_guard_totality(inputs):
    stamped, stored, cfg, reset = inputs
    matches = [row for row, hit in _row_guards(stamped, stored, cfg, reset).items() if hit]
    assert len(matches) == 1, matches

    decision = decide_write(stamped, stored, cfg, reset)
    assert decision.row == matches[0]
    assert (decision.verdict is Verdict.REJECT) == (decision.row in _REJECT_ROWS)

    # A query instruction difference alone never rejects, on either path.
    if stamped is not None and stamped.embedding_model == cfg.embedding_model and stamped.embedding_dim == cfg.embedding_dim:
        assert decision.verdict is not Verdict.REJECT
        assert decide_read(stamped, cfg).verdict is Verdict.ACCEPT

    # Write and read agree on an unreadable stored dimension.
    if not reset and stamped is None and stored is not None and not _readable(stored):
        assert decision.reasons == frozenset({Reason.STORED_DIM_UNREADABLE})
        assert decide_read(None, cfg, stored).verdict is Verdict.REJECT


# ---------------------------------------------------------------------------
# Task 6.7
# Feature: docker-deploy-hardening, Property 6: Invocation and report bounds
# ---------------------------------------------------------------------------

import contextlib
import io
import itertools
from unittest import mock

import chromadb

from rag_mcp import chroma_store as chroma_store_mod
from rag_mcp.chroma_store import ChromaStore
from rag_mcp.collection_stamp import StampGuardError, stamp_metadata
from rag_mcp.config_loader import StorageConfig

_BOUNDS_CLIENT = chromadb.EphemeralClient()
_BOUNDS_NAMES = itertools.count()
_BOUNDS_IDENTITY = CollectionStamp("configured/model", 4, "")
_BOUNDS_STATES = ["unstamped_empty", "unstamped_match", "stamped_match", "stamped_qi", "stamped_other"]


def _bounds_collection(project: str, state: str) -> None:
    metadata = {"description": project, "hnsw:space": "cosine"}
    if state == "stamped_match":
        metadata.update(stamp_metadata(_BOUNDS_IDENTITY))
    elif state == "stamped_qi":
        metadata.update(stamp_metadata(CollectionStamp("configured/model", 4, "query: ")))
    elif state == "stamped_other":
        metadata.update(stamp_metadata(CollectionStamp("other/model", 4, "")))
    col = _BOUNDS_CLIENT.create_collection(f"rag_{project}", metadata=metadata)
    if state != "unstamped_empty":
        col.add(ids=["chunk"], embeddings=[[0.5] * 4], documents=["chunk"])


@settings(max_examples=100, deadline=None)
@given(
    states=st.lists(st.sampled_from(_BOUNDS_STATES), min_size=1, max_size=3),
    reset_first=st.booleans(),
    ops=st.lists(st.tuples(st.sampled_from(["write", "read"]), st.integers(0, 2)), min_size=1, max_size=12),
)
def test_invocation_bounds(states, reset_first, ops):
    """Validates Requirements 2.4, 2.7, 3.7 and 4.2. However often the
    writers and searches of one run open a collection, it is compared once on
    each path, warned about at most once, and a collection reset in the run
    is never compared."""
    run = next(_BOUNDS_NAMES)
    projects = [f"b{run}_{i}" for i in range(len(states))]
    for project, state in zip(projects, states):
        _bounds_collection(project, state)
    store = ChromaStore(StorageConfig(path="unused", collection_prefix="rag"), identity_provider=lambda: _BOUNDS_IDENTITY)
    store.client = _BOUNDS_CLIENT

    current = {"name": None}
    write_calls: dict[str, int] = {}
    read_calls: dict[str, int] = {}
    real_write, real_read = chroma_store_mod.decide_write, chroma_store_mod.decide_read

    def count_write(*args, **kwargs):
        write_calls[current["name"]] = write_calls.get(current["name"], 0) + 1
        return real_write(*args, **kwargs)

    def count_read(*args, **kwargs):
        read_calls[current["name"]] = read_calls.get(current["name"], 0) + 1
        return real_read(*args, **kwargs)

    err = io.StringIO()
    try:
        with mock.patch.object(chroma_store_mod, "decide_write", count_write), \
             mock.patch.object(chroma_store_mod, "decide_read", count_read), \
             contextlib.redirect_stderr(err):
            reset_name = None
            if reset_first:
                reset_name = f"rag_{projects[0]}"
                store.reset_collection(projects[0])
                store.get_or_create_collection(projects[0], "after reset")
            for op, index in ops:
                project = projects[index % len(projects)]
                name = f"rag_{project}"
                current["name"] = name
                col = _BOUNDS_CLIENT.get_collection(name)  # a fresh handle, as every writer opens one
                if op == "write":
                    try:
                        decision = store.ensure_writable(col)
                    except StampGuardError:
                        continue
                    if name == reset_name:
                        assert decision.reasons == {Reason.RESET_RUN}
                    else:
                        assert Reason.RESET_RUN not in decision.reasons
                else:
                    store.stamp_verdict(col)
        assert all(n == 1 for n in write_calls.values()), write_calls
        assert all(n == 1 for n in read_calls.values()), read_calls
        warnings = [line for line in err.getvalue().splitlines() if line.startswith("[stamp] warning: ")]
        for project in projects:
            mine = [w for w in warnings if f"'rag_{project}'" in w]
            assert len([w for w in mine if "has no embedding stamp" in w]) <= 1
            assert len([w for w in mine if "query instruction" in w]) <= 1
        if reset_first:
            assert not [w for w in warnings if f"'rag_{projects[0]}'" in w], "a reset collection is never compared"
    finally:
        for project in projects:
            with contextlib.suppress(Exception):
                _BOUNDS_CLIENT.delete_collection(f"rag_{project}")

