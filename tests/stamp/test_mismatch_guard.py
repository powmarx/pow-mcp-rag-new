"""Spec docker-deploy-hardening, tasks 2.1 and 2.3: collection stamp data layer
and one test per decision-table row (W1, W2, W2a, W3-W9, R1a, R1-R5)."""

import sys
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

sys.path.insert(0, str(Path(__file__).parent.parent.parent / "src"))

from rag_mcp.collection_stamp import (
    STAMP_DIM_KEY,
    STAMP_MODEL_KEY,
    STAMP_QI_KEY,
    STAMP_VERSION_KEY,
    CollectionStamp,
    Reason,
    Verdict,
    decide_read,
    decide_write,
    dimension_rejection,
    identity_of,
    merge_stamp,
    read_stamp,
    stamp_metadata,
)
from rag_mcp.embedding_generator import EmbeddingGenerator

CFG = CollectionStamp("BAAI/bge-m3", 1024, "")
OTHER_ID = CollectionStamp("BAAI/bge-large-en-v1.5", 1024, "")
OTHER_DIM = CollectionStamp("BAAI/bge-m3", 384, "")
OTHER_BOTH = CollectionStamp("BAAI/bge-small-en-v1.5", 384, "")
OTHER_QI = CollectionStamp("BAAI/bge-m3", 1024, "Represent this sentence: ")


def _check(decision, row, verdict, *reasons):
    assert (decision.row, decision.verdict, decision.reasons) == (row, verdict, frozenset(reasons))


# ---------------------------------------------------------------------------
# Data layer (2.1)
# ---------------------------------------------------------------------------


def test_unstamped_is_an_absent_model_key():
    assert read_stamp(None) is None
    assert read_stamp({}) is None
    assert read_stamp({"description": "x", STAMP_DIM_KEY: 1024}) is None


def test_stamp_round_trips_verbatim():
    stamp = CollectionStamp("  BAAI/BGE-m3 ", 8192, "")
    assert read_stamp(stamp_metadata(stamp)) == stamp
    assert stamp_metadata(stamp)[STAMP_QI_KEY] == ""
    assert stamp_metadata(stamp)[STAMP_VERSION_KEY] == 1


@pytest.mark.parametrize("bad", [0, -1, 8193, "1024", True, None, 1.5])
def test_a_malformed_stamped_dimension_never_matches(bad):
    stamp = read_stamp({STAMP_MODEL_KEY: "BAAI/bge-m3", STAMP_DIM_KEY: bad})
    assert stamp.embedding_dim == 0
    _check(decide_write(stamp, None, CFG, False), "W6", Verdict.REJECT, Reason.DIMENSION_MISMATCH)


def test_merge_keeps_non_hnsw_keys_and_adds_the_stamp():
    merged = merge_stamp({"description": "d", "hnsw:space": "cosine", "hnsw:M": 16, "other": 3}, CFG)
    assert merged == {"description": "d", "other": 3, **stamp_metadata(CFG)}


def _generator(model, query_instruction=""):
    gen = EmbeddingGenerator("BAAI/bge-m3", query_instruction)
    gen.model = model
    return gen


def test_identity_uses_the_model_dimension_or_one_probe():
    gen = _generator(SimpleNamespace(get_embedding_dimension=lambda: 1024))
    assert identity_of(gen) == CFG

    probe = _generator(
        SimpleNamespace(
            get_embedding_dimension=lambda: None,
            encode=lambda texts, **kwargs: np.zeros((len(texts), 7)),
        ),
        query_instruction=None,
    )
    assert identity_of(probe) == CollectionStamp("BAAI/bge-m3", 7, "")


def test_identity_needs_a_loaded_model():
    with pytest.raises(RuntimeError, match="loaded"):
        identity_of(EmbeddingGenerator("m"))

def test_dimension_rejection_reads_the_stored_dimension():
    assert dimension_rejection(ValueError("Collection expecting embedding with dimension of 384, got 1024")) == 384
    assert dimension_rejection(ValueError("Invalid where clause")) is None


# ---------------------------------------------------------------------------
# Write path (2.3)
# ---------------------------------------------------------------------------


def test_w1_reset_run_wins_over_everything():
    _check(decide_write(OTHER_BOTH, 384, CFG, True), "W1", Verdict.ACCEPT, Reason.RESET_RUN)
    _check(decide_write(None, -5, CFG, True), "W1", Verdict.ACCEPT, Reason.RESET_RUN)


def test_w2_unstamped_and_empty_is_stamped():
    _check(decide_write(None, None, CFG, False), "W2", Verdict.STAMP_THEN_ACCEPT, Reason.UNSTAMPED_EMPTY)


@pytest.mark.parametrize("stored", [0, -1, 8193, 10**6])
def test_w2a_unreadable_stored_dimension_is_rejected_before_any_comparison(stored):
    _check(decide_write(None, stored, CFG, False), "W2a", Verdict.REJECT, Reason.STORED_DIM_UNREADABLE)


def test_w2a_takes_precedence_over_w3_and_w4():
    # A configured dimension equal to the out-of-range value must not reach W3.
    weird = CollectionStamp("m", 9000, "")
    _check(decide_write(None, 9000, weird, False), "W2a", Verdict.REJECT, Reason.STORED_DIM_UNREADABLE)


def test_w3_unstamped_with_the_same_dimension_is_stamped():
    _check(decide_write(None, 1024, CFG, False), "W3", Verdict.STAMP_THEN_ACCEPT, Reason.UNSTAMPED_DIM_MATCH)


def test_w4_unstamped_with_another_dimension_is_rejected():
    _check(decide_write(None, 384, CFG, False), "W4", Verdict.REJECT, Reason.UNSTAMPED_DIM_MISMATCH)


def test_w5_same_dimension_other_model_is_rejected():
    _check(decide_write(OTHER_ID, None, CFG, False), "W5", Verdict.REJECT, Reason.MODEL_ID_MISMATCH)


def test_w6_same_model_other_dimension_is_rejected():
    _check(decide_write(OTHER_DIM, None, CFG, False), "W6", Verdict.REJECT, Reason.DIMENSION_MISMATCH)


def test_w7_both_differ_is_one_rejection_with_both_reasons():
    _check(decide_write(OTHER_BOTH, None, CFG, False), "W7", Verdict.REJECT,
           Reason.MODEL_ID_MISMATCH, Reason.DIMENSION_MISMATCH)


def test_w8_only_the_query_instruction_differs_warns():
    _check(decide_write(OTHER_QI, None, CFG, False), "W8", Verdict.ACCEPT_WITH_WARNING,
           Reason.QUERY_INSTRUCTION_MISMATCH)


def test_w9_everything_matches():
    _check(decide_write(CFG, None, CFG, False), "W9", Verdict.ACCEPT, Reason.MATCH)


def test_stored_dimension_is_ignored_for_a_stamped_collection():
    _check(decide_write(CFG, 384, CFG, False), "W9", Verdict.ACCEPT, Reason.MATCH)


# ---------------------------------------------------------------------------
# Read path (2.3)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("stored", [0, -3, 8193])
def test_r1a_unreadable_determined_dimension_excludes_the_collection(stored):
    _check(decide_read(None, CFG, stored), "R1a", Verdict.REJECT, Reason.STORED_DIM_UNREADABLE)


@pytest.mark.parametrize("stored", [None, 384, 1024])
def test_r1_unstamped_is_treated_as_matching(stored):
    _check(decide_read(None, CFG, stored), "R1", Verdict.ACCEPT, Reason.MATCH)


def test_r2_r3_r4_rejections():
    _check(decide_read(OTHER_ID, CFG), "R2", Verdict.REJECT, Reason.MODEL_ID_MISMATCH)
    _check(decide_read(OTHER_DIM, CFG), "R3", Verdict.REJECT, Reason.DIMENSION_MISMATCH)
    _check(decide_read(OTHER_BOTH, CFG), "R4", Verdict.REJECT, Reason.MODEL_ID_MISMATCH, Reason.DIMENSION_MISMATCH)


def test_r5_match_and_query_instruction_difference_both_accept():
    _check(decide_read(CFG, CFG), "R5", Verdict.ACCEPT, Reason.MATCH)
    _check(decide_read(OTHER_QI, CFG), "R5", Verdict.ACCEPT, Reason.QUERY_INSTRUCTION_MISMATCH)


def test_write_and_read_agree_on_the_unreadable_predicate():
    for stored in (0, -1, 8193):
        assert decide_write(None, stored, CFG, False).verdict is Verdict.REJECT
        assert decide_read(None, CFG, stored).verdict is Verdict.REJECT
    for stored in (1, 8192):
        assert decide_write(None, stored, CollectionStamp("m", stored, ""), False).row == "W3"
        assert decide_read(None, CFG, stored).row == "R1"
