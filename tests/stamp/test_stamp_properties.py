"""Spec docker-deploy-hardening, tasks 3.7 and 3.8: property tests of the
stamp write and of the reset path, against a real (in-memory) ChromaDB."""

import itertools
import sys
from pathlib import Path

import chromadb
import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

sys.path.insert(0, str(Path(__file__).parent.parent.parent / "src"))

from rag_mcp.chroma_store import ChromaStore
from rag_mcp.collection_stamp import CollectionStamp, Reason, read_stamp, stamp_metadata
from rag_mcp.config_loader import StorageConfig

_CLIENT = chromadb.EphemeralClient()
_NAMES = itertools.count()

# Printable text, no surrogates or control characters, with spaces and
# letters in both cases so the verbatim (no trim, no case change) clause is
# exercised.
_CHARS = st.characters(blacklist_categories=("Cs", "Cc"))
_PADDING = st.sampled_from(["", " ", "  ", "\u00a0", " \u3000"])


@st.composite
def _model_ids(draw):
    core = draw(st.text(_CHARS, min_size=1, max_size=200))
    core = draw(st.sampled_from([core, core.upper(), core.lower(), core.swapcase()]))
    value = draw(_PADDING) + core + draw(_PADDING)
    return value[:256]


_dims = st.one_of(st.sampled_from([1, 8192]), st.integers(min_value=1, max_value=8192))
_instructions = st.one_of(st.just(""), st.text(_CHARS, max_size=512))
_extra_keys = st.text(st.sampled_from("abcdefghijklmnopqrstuvwxyz_0123456789"), min_size=1, max_size=20).filter(
    lambda k: k != "description"
)
_extra_meta = st.dictionaries(_extra_keys, st.one_of(st.text(_CHARS, max_size=40), st.integers(-1000, 1000)), max_size=5)


def _store(identity: CollectionStamp | None = None) -> ChromaStore:
    store = ChromaStore(
        StorageConfig(path="unused", collection_prefix="rag"),
        identity_provider=(lambda: identity) if identity else None,
    )
    store.client = _CLIENT
    return store


def _new_name() -> str:
    return f"rag_p{next(_NAMES)}"


# Feature: docker-deploy-hardening, Property 1: Stamp round-trip
@settings(max_examples=100, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(model=_model_ids(), dim=_dims, instruction=_instructions, extra=_extra_meta, description=st.text(_CHARS, max_size=40))
def test_stamp_round_trip(model, dim, instruction, extra, description):
    """Validates Requirements 1.1, 1.2, 1.3, 1.4, 1.8 and 23.12."""
    stamp = CollectionStamp(model, dim, instruction)
    name = _new_name()
    legacy = _CLIENT.create_collection(
        name, metadata={"description": description, "hnsw:space": "cosine", **extra}
    )
    try:
        _store().write_stamp(legacy, stamp)
        fresh = _CLIENT.get_collection(name)
        read = read_stamp(fresh.metadata)
        assert read == stamp
        assert read.embedding_model == model, "no trimming, case change or normalization"
        assert read.query_instruction == instruction, "an empty instruction reads back as ''"
        for key, value in {"description": description, **extra}.items():
            assert fresh.metadata[key] == value
        assert fresh.configuration_json["hnsw"]["space"] == "cosine"
    finally:
        _CLIENT.delete_collection(name)


@st.composite
def _prior_states(draw):
    """The shapes a collection can have before a reset."""
    kind = draw(st.sampled_from(["absent", "unstamped", "stamped_other", "log_with_offsets"]))
    return kind, draw(st.integers(min_value=1, max_value=64)), draw(st.integers(min_value=0, max_value=3))


def _prepare(name: str, kind: str, dim: int, records: int) -> None:
    if kind == "absent":
        return
    metadata = {"description": "before", "hnsw:space": "cosine"}
    if kind == "stamped_other":
        metadata.update(stamp_metadata(CollectionStamp("previous/model", dim, "old: ")))
    col = _CLIENT.create_collection(name, metadata=metadata)
    ids = [f"chunk-{i}" for i in range(records)]
    metadatas = [{"file_path": f"f{i}.md"} for i in range(records)]
    if kind == "log_with_offsets":
        ids.append("__offset__app.log")
        metadatas.append({"file_path": "app.log", "byte_offset": 10, "record_type": "offset_tracker"})
    if ids:
        col.add(ids=ids, embeddings=[[0.5] * dim for _ in ids], metadatas=metadatas)


def _reset_run(project: str, identity: CollectionStamp):
    store = _store(identity)
    store.reset_collection(project)
    col = store.get_or_create_collection(project, "after")
    decision = store.ensure_writable(col)
    return decision, _CLIENT.get_collection(f"rag_{project}")


# Feature: docker-deploy-hardening, Property 3: Reset idempotence
@settings(max_examples=100, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(prior=_prior_states(), dim=st.integers(min_value=1, max_value=64), instruction=_instructions)
def test_reset_idempotence(prior, dim, instruction):
    """Validates Requirements 1.5, 2.3 and 2.4. Whatever the collection held
    before (absent, unstamped, stamped with another model, a log collection
    with offset tracker records), a reset run leaves an empty collection
    stamped with the configured identity, and a second reset run leaves the
    same state."""
    kind, prior_dim, records = prior
    project = f"p{next(_NAMES)}"
    name = f"rag_{project}"
    identity = CollectionStamp("configured/model", dim, instruction)
    _prepare(name, kind, prior_dim, records)
    try:
        states = []
        for _ in range(2):
            decision, fresh = _reset_run(project, identity)
            assert decision.reasons == {Reason.RESET_RUN}
            assert read_stamp(fresh.metadata) == identity
            assert fresh.metadata["description"] == "after"
            assert fresh.get()["ids"] == []
            assert fresh.configuration_json["hnsw"]["space"] == "cosine"
            states.append(dict(fresh.metadata))
        assert states[0] == states[1]
    finally:
        try:
            _CLIENT.delete_collection(name)
        except Exception:
            pass


def test_reset_of_a_collection_that_survives_the_delete_is_an_error(monkeypatch):
    from rag_mcp.collection_stamp import CollectionDeleteError

    store = _store(CollectionStamp("m", 3, ""))
    name = _new_name()
    _CLIENT.create_collection(name)
    monkeypatch.setattr(store, "delete_collection", lambda project: None)  # deletes nothing
    try:
        with pytest.raises(CollectionDeleteError, match="still exists after the delete"):
            store.reset_collection(name[len("rag_"):])
        assert name not in store._reset_this_run
    finally:
        _CLIENT.delete_collection(name)
