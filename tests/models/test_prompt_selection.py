"""Spec docker-deploy-hardening, tasks 13.6 and 13.7: the Prompt table, the
effective query instruction and how the Embedding_Generator applies prompts.

A stub stands in for SentenceTransformer, so no model is loaded. It declares
its own ``query`` and ``document`` prompts and a ``default_prompt_name`` and
applies them the way sentence-transformers 5.6.1 does (only when ``prompt``
is None), so a call that let a model-declared prompt through would show it.
"""

import sys
import types
from pathlib import Path

import numpy as np
import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

_REPO = Path(__file__).parent.parent.parent
sys.path.insert(0, str(_REPO / "src"))

from rag_mcp.collection_stamp import identity_of
from rag_mcp.embedding_generator import EmbeddingGenerator
from rag_mcp.model_prompts import PROMPT_TABLE, document_prompt, resolve_query_instruction

BGE_PREFIX = "Represent this sentence for searching relevant passages: "
STUB_PROMPTS = {"query": "STUB-QUERY: ", "document": "STUB-DOC: "}


class StubModel:
    """Records every encode() call and applies the model-declared default
    prompt only when ``prompt`` is None, like sentence-transformers 5.6.1
    (``base/model.py:296-305``)."""

    prompts = STUB_PROMPTS
    default_prompt_name = "query"

    def __init__(self, *args, **kwargs):
        self.calls: list[dict] = []

    def get_embedding_dimension(self):
        return 3

    def encode(self, texts, prompt=None, prompt_name=None, **kwargs):
        if prompt is None:
            prompt = self.prompts[prompt_name or self.default_prompt_name]
        embedded = [f"{prompt}{t}" if prompt else t for t in texts]
        self.calls.append({"texts": list(texts), "embedded": embedded, "prompt": prompt,
                           "prompt_name": prompt_name, **kwargs})
        return np.zeros((len(texts), 3))


def _generator(model_id: str, configured):
    gen = EmbeddingGenerator(model_id, configured)
    gen.model = StubModel()
    return gen


# ---------------------------------------------------------------------------
# Feature: docker-deploy-hardening, Property 9: Prompt applied exactly once
# ---------------------------------------------------------------------------

_TEXT = st.text(st.characters(blacklist_categories=("Cs",)), max_size=60)
_MODEL_IDS = st.one_of(st.sampled_from(sorted(PROMPT_TABLE)), st.text(min_size=1, max_size=40))
_INSTRUCTIONS = st.one_of(st.none(), st.just(""), st.just(BGE_PREFIX), _TEXT)


@settings(max_examples=200, deadline=None)
@given(model_id=_MODEL_IDS, configured=_INSTRUCTIONS, docs=st.lists(_TEXT, min_size=1, max_size=4), query=_TEXT)
def test_prompt_applied_exactly_once(model_id, configured, docs, query):
    """Validates Requirements 13.1, 13.2, 13.3, 13.4, 13.6, 13.8 and 13.11."""
    gen = _generator(model_id, configured)
    entry = PROMPT_TABLE.get(model_id)
    if configured is not None:
        effective = configured
    else:
        effective = entry.query if entry else ""
    doc_prompt = entry.document if entry else ""

    gen.encode(docs)
    gen.encode_query(query)
    doc_call, query_call = gen.model.calls
    assert doc_call["embedded"] == [f"{doc_prompt}{d}" for d in docs]
    assert query_call["embedded"] == [f"{effective}{query}"]
    for call in (doc_call, query_call):
        assert call["prompt"] == "" and call["prompt_name"] is None
        assert call["normalize_embeddings"] is True
    assert gen.query_instruction == effective
    assert identity_of(gen).query_instruction == effective, "the stamp records the effective value"


# ---------------------------------------------------------------------------
# Examples (task 13.7)
# ---------------------------------------------------------------------------


def test_the_two_required_table_entries_with_empty_document_prompts():
    assert PROMPT_TABLE["BAAI/bge-m3"].query == ""
    assert PROMPT_TABLE["BAAI/bge-small-en-v1.5"].query == BGE_PREFIX
    assert all(entry.document == "" for entry in PROMPT_TABLE.values())


@pytest.mark.parametrize(
    "model_id, configured, expected",
    [
        ("BAAI/bge-small-en-v1.5", "", ""),                   # 1. present, even empty: verbatim
        ("BAAI/bge-m3", "custom: ", "custom: "),              # 1. present: no table substitution
        ("BAAI/bge-small-en-v1.5", None, BGE_PREFIX),         # 2. absent, in table
        ("BAAI/bge-m3", None, ""),                            # 2. absent, empty table prompt
        ("my/unknown-model", None, ""),                       # 3. absent, not in table
    ],
)
def test_precedence(model_id, configured, expected):
    assert resolve_query_instruction(model_id, configured) == expected
    assert EmbeddingGenerator(model_id, configured).query_instruction == expected


def test_matching_is_by_exact_model_id():
    assert resolve_query_instruction("baai/bge-small-en-v1.5", None) == ""
    assert resolve_query_instruction("BAAI/bge-small-en-v1.5 ", None) == ""
    assert document_prompt("my/unknown-model") == ""


@pytest.fixture
def stub_loader(monkeypatch):
    """``load()`` imports SentenceTransformer lazily: give it the stub."""
    module = types.ModuleType("sentence_transformers")
    module.SentenceTransformer = StubModel
    monkeypatch.setitem(sys.modules, "sentence_transformers", module)


def _load(model_id, configured, capsys) -> list[str]:
    EmbeddingGenerator(model_id, configured).load()
    return capsys.readouterr().err.splitlines()


def test_startup_line_shows_empty_values(stub_loader, capsys):
    (line,) = _load("BAAI/bge-m3", None, capsys)
    assert line.startswith("[startup] Embedding model loaded in ")
    assert line.endswith(": BAAI/bge-m3 (query instruction '', document prompt '')")


def test_unknown_model_warns_naming_the_model_and_the_key(stub_loader, capsys):
    lines = _load("my/unknown-model", None, capsys)
    assert lines[1] == (
        "[warning] Embedding model 'my/unknown-model' has no entry in the prompt table, so no query "
        "instruction is used. Set embedding.query_instruction in config.yaml if the model needs one."
    )
    assert len(lines) == 2


def test_explicit_value_that_differs_from_the_table_warns_naming_both_values(stub_loader, capsys):
    lines = _load("BAAI/bge-small-en-v1.5", "", capsys)
    assert lines[0].endswith(": BAAI/bge-small-en-v1.5 (query instruction '', document prompt '')")
    assert lines[1] == (
        "[warning] embedding.query_instruction is set to '' for model 'BAAI/bge-small-en-v1.5', but "
        f"the prompt table value for that model is {BGE_PREFIX!r}. The configured value is used."
    )


@pytest.mark.parametrize(
    "model_id, configured",
    [("BAAI/bge-m3", None), ("BAAI/bge-m3", ""), ("BAAI/bge-small-en-v1.5", BGE_PREFIX), ("my/model", "x: ")],
)
def test_no_warning_when_nothing_differs(stub_loader, capsys, model_id, configured):
    assert len(_load(model_id, configured, capsys)) == 1


_TEMPLATES = [
    "config/config.template.yaml",
    "src/rag_mcp/data/config.template.yaml",
    "config/config.docker.example.yaml",
]


@pytest.mark.parametrize("template", _TEMPLATES)
def test_templates_omit_the_key_and_explain_the_omission(template):
    import yaml

    text = (_REPO / template).read_text(encoding="utf-8")
    assert "query_instruction" not in yaml.safe_load(text)["embedding"]
    assert "# embedding.query_instruction is left out on purpose. Without it, the query prefix comes from" in text
    assert '# A value set here, including "", is used as written.' in text
