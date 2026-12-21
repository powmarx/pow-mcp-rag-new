"""Spec docker-deploy-hardening, task 6.6.

# Feature: docker-deploy-hardening, Property 7: Query error surfacing

For any split of the searched collections into ones that answer and ones
that fail, with error texts of any length, ``search_docs`` answers as plan
P0-3(b) items 1 and 4 define: an error naming every collection when all
failed, else the normal answer with one line per failed collection appended.
Validates Requirements 4.9, 5.1, 5.2, 5.3, 5.4, 5.6, 5.8 and 5.10.
"""

import pytest
from chromadb.api.models.Collection import Collection
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from conftest import DIM
from rag_mcp import observability
from rag_mcp.tools import search
from rag_mcp.tools.search_diagnostics import PARTIAL_HEADER

# No line breaks: one error is one line of the answer.
_TEXT = st.characters(blacklist_categories=("Cs", "Cc", "Zl", "Zp"))

_STATES = st.one_of(
    st.tuples(st.just("ok"), st.booleans()),                            # answers, with or without a match
    st.tuples(st.just("fail"), st.text(_TEXT, max_size=1500)),          # the query raises
    st.tuples(st.just("dim"), st.integers(min_value=5, max_value=64)),  # unstamped, another stored dimension
)


@pytest.fixture
def errors(monkeypatch):
    """Collection name -> exception raised by its vector query."""
    table: dict[str, BaseException] = {}
    original = Collection.query

    def query(self, *args, **kwargs):
        if self.name in table:
            raise table[self.name]
        return original(self, *args, **kwargs)

    monkeypatch.setattr(Collection, "query", query)
    return table


def _expected_line(name: str, kind: str, value) -> str:
    if kind == "fail":
        return f"{name}: " + observability._truncate(f"RuntimeError: {value}", observability.MAX_ERROR_CHARS)
    project = name[len("rag_"):]
    return (
        f"{name}: the collection stores {value}-dimension vectors but the configured embedding model "
        f"produces {DIM}-dimension vectors. Re-index it with `rag-mcp index --reset --project {project}`"
    )


@settings(max_examples=100, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow])
@given(states=st.lists(_STATES, min_size=1, max_size=4))
def test_query_error_surfacing(env, errors, states):
    client = env.client()
    for col in client.list_collections():
        client.delete_collection(col.name)
    errors.clear()
    env.reset_store()

    expected_lines, any_ok, any_match = [], False, False
    for i, (kind, value) in enumerate(states):
        project = f"c{i}"
        name = f"rag_{project}"
        if kind == "ok":
            env.add(project, file_type="documentation" if value else "source")
            any_ok, any_match = True, any_match or value
        elif kind == "fail":
            env.add(project)
            errors[name] = RuntimeError(value)
            expected_lines.append(_expected_line(name, kind, value))
        else:
            env.add(project, stamp=None, dim=value)
            expected_lines.append(_expected_line(name, kind, value))

    text = search._search_docs_sync("text", file_type="documentation")
    last_call = [e for e in env.event_list("tool_call") if e["tool"] == "search_docs"][-1]

    if not any_ok:
        lines = text.splitlines()
        assert lines[0] == "Error: search_docs failed for all collections."
        assert sorted(lines[1:]) == sorted(expected_lines)
        assert last_call["outcome"] == "error"
        return

    assert last_call["outcome"] == "ok"
    if expected_lines:
        head, block = text.split("\n\n" + PARTIAL_HEADER + "\n")
        assert sorted(block.splitlines()) == sorted(expected_lines)
        assert last_call.get("degraded") is True
    else:
        head = text
        assert PARTIAL_HEADER not in text
    if any_match:
        assert "File: " in head
    else:
        assert head == "No results found for query: 'text'"
