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
