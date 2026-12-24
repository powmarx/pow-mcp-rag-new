"""The project removal rule (config_loader.project_state).

A project is accessible through the RAG MCP server when it is in config.yaml
and not removed. Removing never deletes the index: clear_project_index does.

  state            | MCP read tools            | list_projects      | indexer
  active           | yes                       | listed             | runs
  removed          | "is removed" error        | footer line        | named: runs with a warning, all: skipped
  not_configured   | "not in config.yaml" error | footer line       | named: error with the chunk count

Built on the ``env`` harness of this folder: a real ChromaDB store and an
embedder double, so no model is loaded.
"""
from __future__ import annotations

import sys
from types import SimpleNamespace

import pytest

from rag_mcp import _indexer
from rag_mcp._server import Server
from rag_mcp.config_loader import (
    PROJECT_ACTIVE,
    PROJECT_NOT_CONFIGURED,
    PROJECT_REMOVED,
    ProjectConfig,
    SourcePattern,
    project_state,
)
from rag_mcp.tools import documents, logs, management, search
from rag_mcp.tools.helpers import not_configured_project_text, removed_project_text

REMOVED = ("Error: Project 'rem' is removed (removed: true in config.yaml) and is not searchable. "
           "Re-activate it with add_project or by deleting the removed line.")
NOT_CONFIGURED = ("Error: Project 'orph' has an index but is not in config.yaml, so it is not searchable. "
                  "Add it with add_project, or delete its index with clear_project_index.")


def _flat(text: str) -> str:
    return " ".join(text.split())


def _squeezed(text: str) -> str:
    return "".join(text.split())


@pytest.fixture
def three(env):
    """Three indexed projects: ``act`` (active), ``rem`` (removed) and
    ``orph`` (its entry deleted from config.yaml, its index kept)."""
    for name in ("act", "rem", "orph"):
        env.add(name, docs=[(f"{name}.md", f"install notes of {name}")])
    next(p for p in env.config.projects if p.name == "rem").removed = True
    env.config.projects = [p for p in env.config.projects if p.name != "orph"]
    env.loader.save(env.config)
    return env


# ---------------------------------------------------------------------------
# The state function and its texts
# ---------------------------------------------------------------------------


def test_project_state():
    config = SimpleNamespace(projects=[
        SimpleNamespace(name="a", removed=False), SimpleNamespace(name="r", removed=True),
    ])
    assert project_state(config, "a") == PROJECT_ACTIVE
    assert project_state(config, "r") == PROJECT_REMOVED
    assert project_state(config, "x") == PROJECT_NOT_CONFIGURED


def test_error_texts():
    assert removed_project_text("rem") == REMOVED
    assert not_configured_project_text("orph") == NOT_CONFIGURED


# ---------------------------------------------------------------------------
# MCP read tools
# ---------------------------------------------------------------------------


def test_search_without_a_project_only_searches_active_projects(three):
    out = search._search_docs_sync("install", top_k=10)
    assert "Project: act" in out
    assert "Project: rem" not in out and "Project: orph" not in out


_NAMED = [
    ("search_docs", lambda p: search._search_docs_sync("install", project=p)),
    ("search_code", lambda p: search._search_code_sync("install", project=p)),
    ("search_hex_pattern", lambda p: search.search_hex_pattern("88a1", project=p)),
    ("find_variable", lambda p: search.find_variable("X", project=p)),
    ("get_document", lambda p: documents.get_document("x.md", project=p)),
    ("list_files", lambda p: documents.list_files(p)),
    ("get_project_summary", lambda p: documents.get_project_summary(p)),
    ("search_logs", lambda p: logs._search_logs_sync(query="install", project=p)),
]


@pytest.mark.parametrize("tool, call", _NAMED, ids=[n for n, _ in _NAMED])
@pytest.mark.parametrize("project, expected", [("rem", REMOVED), ("orph", NOT_CONFIGURED)], ids=["removed", "not_configured"])
def test_a_named_project_that_is_not_active_is_refused(three, tool, call, project, expected):
    out = call(project)
    assert expected in out, f"{tool}: {out}"


def test_a_named_active_project_still_answers(three):
    assert "Project: act" in search._search_docs_sync("install", project="act")
    assert "act.md" in documents.list_files("act")


def test_an_unknown_project_is_still_not_found(three):
    assert search._search_docs_sync("install", project="nope") == (
        "Error: Project 'nope' not found. Use list_projects() to see available projects."
    )


def test_list_projects_lists_active_projects_and_names_the_others(three):
    out = documents.list_projects()
    assert "  - act\n" in out
    assert "  - rem\n" not in out and "  - orph\n" not in out
    (footer,) = [line for line in out.splitlines() if line.startswith("Not listed:")]
    assert footer.startswith("Not listed: 2 indexed project(s) that are removed or not in config.yaml (")
    assert set(footer[footer.rindex("(") + 1:-2].split(", ")) == {"rem", "orph"}


def test_compare_projects_refuses_the_removed_side(three):
    out = documents._compare_projects_sync("install", "act", "rem")
    assert "Project: act" in out and REMOVED in out


# ---------------------------------------------------------------------------
# MCP management tools
# ---------------------------------------------------------------------------


def test_remove_project_keeps_the_index(env):
    env.add("p", docs=[("a.md", "alpha"), ("b.md", "beta")])
    out = management.remove_project("p")
    assert out == (
        "Project 'p' removed from the RAG MCP server.\n"
        "  Index kept: 2 chunks (not searchable while removed)\n"
        "  Config: marked as removed (configuration preserved)\n"
        "  To delete the index: clear_project_index('p')"
    )
    assert env.store.get_collection("p").count() == 2
    assert env.loader.load().projects[0].removed is True


def test_add_project_re_activates_and_the_index_is_searchable_again(three):
    rem = next(p for p in three.config.projects if p.name == "rem")
    rem.sources = [SourcePattern(pattern="**/*.md", type="documentation", description="Docs")]
    three.loader.save(three.config)
    out = management._add_project_sync("rem", str(three.tmp_path))
    assert out == "Project 'rem' re-activated (was marked as removed). Its sources are kept."
    rem = next(p for p in three.config.projects if p.name == "rem")
    assert rem.removed is False and rem.sources[0].pattern == "**/*.md"
    assert "Project: rem" in search._search_docs_sync("install", project="rem")


@pytest.mark.parametrize("name", ["rem", "orph", "act"])
def test_clear_project_index_deletes_the_index_in_every_state(three, name):
    out = management.clear_project_index(name)
    assert out.startswith(f"Index cleared for project '{name}'.\n  Chunks deleted: 1\n")
    assert out.endswith(
        "  The project is not in config.yaml." if name == "orph"
        else "  Project remains in config.yaml (ready for re-indexing)."
    )
    assert three.store.get_collection(name) is None


def test_clear_project_index_of_an_unknown_name(three):
    assert management.clear_project_index("nope") == "Error: Project 'nope' not found in config.yaml or in the index."


@pytest.mark.parametrize("tool", ["add_file", "add_folder"])
def test_add_file_and_add_folder_refuse_a_removed_project(three, tool):
    target = three.tmp_path / "new.md"
    target.write_text("# New\n", encoding="utf-8")
    if tool == "add_file":
        out = management._add_file_sync(str(target), "rem")
    else:
        out = management._add_folder_sync(str(three.tmp_path), "rem")
    assert out == REMOVED


# ---------------------------------------------------------------------------
# The server startup line
# ---------------------------------------------------------------------------


def test_the_server_names_the_projects_that_are_not_accessible(three, capsys):
    server = Server(config=three.config, config_path=three.tmp_path / "config.yaml", loader=three.loader,
                    store=three.store, embedding_gen=three.embedder, reranker=None)
    server.log_index_status()
    err = capsys.readouterr().err
    assert "[startup] 1 project(s) indexed, 1 total chunks available" in err
    (line,) = [ln for ln in err.splitlines() if ln.startswith("[startup] Not accessible:")]
    assert line.endswith(". Their indexes are kept.")
    assert set(line[len("[startup] Not accessible: "):-len(". Their indexes are kept.")].split(", ")) == {
        "rem (removed)", "orph (not in config.yaml)",
    }


# ---------------------------------------------------------------------------
# The indexer
# ---------------------------------------------------------------------------


def _index(monkeypatch, env, *argv):
    monkeypatch.setenv("RAG_CONFIG_PATH", str(env.tmp_path / "config.yaml"))
    monkeypatch.setattr(sys, "argv", ["rag-mcp", *argv])
    _indexer.main()


WARNING = ("Warning: Project 'rem' is marked as removed in config.yaml (removed: true). The command runs, "
           "but the RAG MCP server does not search the project. Delete the removed line to use it again.")


def test_indexer_runs_a_named_removed_project_with_a_warning(three, monkeypatch, capsys):
    _index(monkeypatch, three, "--project", "rem")
    out = _flat(capsys.readouterr().out)
    assert WARNING in out
    assert "Done rem: 0 chunks" in out


def test_indexer_skips_removed_projects_when_indexing_all(three, monkeypatch, capsys):
    _index(monkeypatch, three)
    out = _flat(capsys.readouterr().out)
    assert "Skipped 'rem': marked as removed in config.yaml" in out
    assert "Done act:" in out and "Done rem:" not in out


def test_indexer_names_the_kept_index_of_a_project_not_in_config(three, monkeypatch, capsys):
    with pytest.raises(SystemExit) as excinfo:
        _index(monkeypatch, three, "--project", "orph")
    assert excinfo.value.code == 1
    assert _squeezed(capsys.readouterr().out) == _squeezed(
        "RAG Document Indexer Config: " + str(three.tmp_path / "config.yaml")
        + " Error: Project 'orph' is not in config.yaml. Its index (1 chunks) is kept but not searchable. "
        "Add it with --add-project, or delete the index with the clear_project_index tool."
    )


def test_indexer_add_project_re_activates_and_keeps_the_sources(three, monkeypatch, capsys):
    rem = next(p for p in three.config.projects if p.name == "rem")
    rem.sources = [SourcePattern(pattern="docs/**/*.md", type="documentation", description="Docs")]
    three.loader.save(three.config)
    _index(monkeypatch, three, "--add-project", "--name", "rem", "--path", str(three.tmp_path))
    out = _flat(capsys.readouterr().out)
    assert out == ("Project 'rem' re-activated (was marked as removed). Its sources are kept. "
                   "Run rag-mcp index --project rem to index it.")
    saved = next(p for p in three.loader.load().projects if p.name == "rem")
    assert saved.removed is False and [s.pattern for s in saved.sources] == ["docs/**/*.md"]


@pytest.mark.parametrize("mode", ["--estimate", "--convert-pdfs"])
def test_estimate_and_convert_pdfs_skip_or_warn(three, monkeypatch, capsys, mode):
    _index(monkeypatch, three, mode)
    assert "Skipped 'rem': marked as removed in config.yaml" in _flat(capsys.readouterr().out)
    _index(monkeypatch, three, mode, "--project", "rem")
    assert WARNING in _flat(capsys.readouterr().out)


def test_indexer_add_pattern_runs_for_a_removed_project_with_a_warning(three, monkeypatch, capsys):
    (three.tmp_path / "docs").mkdir()
    (three.tmp_path / "docs" / "n.md").write_text("# N\n\nnotes\n", encoding="utf-8")
    _index(monkeypatch, three, "--add-pattern", "--project", "rem", "--pattern", "docs/*.md")
    out = _flat(capsys.readouterr().out)
    assert WARNING in out
    assert "Error" not in out
