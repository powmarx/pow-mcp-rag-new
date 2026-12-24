"""Test-wide hooks and fixtures."""

from __future__ import annotations

import pytest

from tests.runners.casepacks import validate_all_casepacks


def pytest_sessionstart(session: pytest.Session) -> None:
    """Fail early if any JSON case packs are malformed."""
    errors = validate_all_casepacks()
    if errors:
        details = "\n".join(f"- {error.format()}" for error in errors)
        raise pytest.UsageError(f"Invalid JSON case packs detected:\n{details}")


DOCKER_SKIP_REASON = "requires a Docker daemon; none available (docker version failed)"
_docker_answers: bool | None = None


def docker_available() -> bool:
    """True when ``docker version`` exits 0. Probed once per session."""
    global _docker_answers
    if _docker_answers is None:
        import shutil
        import subprocess

        if shutil.which("docker") is None:
            _docker_answers = False
        else:
            try:
                _docker_answers = subprocess.run(
                    ["docker", "version"], capture_output=True, timeout=60
                ).returncode == 0
            except (OSError, subprocess.TimeoutExpired):
                _docker_answers = False
    return _docker_answers


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    """Skip ``docker``-marked tests when no daemon answers (spec
    docker-deploy-hardening R23.18, R23.19). The probe runs only when such a
    test was collected."""
    marked = [item for item in items if item.get_closest_marker("docker")]
    if marked and not docker_available():
        skip = pytest.mark.skip(reason=DOCKER_SKIP_REASON)
        for item in marked:
            item.add_marker(skip)


@pytest.fixture(autouse=True)
def _default_index_command():
    """server.py and indexer.py record their checkout in rag_mcp.commands, which
    changes the indexer command every message shows. A server built during
    collection (tests/mcp_tools/server_app.py) or by a test must not change
    the command another test sees, so each test starts as the rag-mcp command."""
    from rag_mcp import commands

    commands.reset_entry()
    yield
    commands.reset_entry()


@pytest.fixture(autouse=True)
def _wait_for_server_threads():
    """A server built by a test (rag_mcp._server.build_server) starts threads
    named rag-mcp-* that print to stderr when they end. Wait for them before
    the next test starts, so a late line is captured with the test that
    started the thread and not in a test that checks its whole stderr."""
    import threading

    before = {t for t in threading.enumerate() if t.name.startswith("rag-mcp-")}
    yield
    for thread in threading.enumerate():
        if thread.name.startswith("rag-mcp-") and thread not in before:
            thread.join(timeout=30)


@pytest.fixture(autouse=True)
def _observability_stderr_on(monkeypatch):
    """Many tests read the JSON events from stderr right after emitting them.

    A developer shell with ``RAG_OBSERVABILITY_STDERR=0`` would silence them,
    so clear it. And stderr text normally goes through a writer thread (plan
    item P0-4(2)), so write it synchronously here. Tests of the writer thread
    turn it back on with ``observability._set_stderr_async(True)``.
    """
    from rag_mcp import observability

    monkeypatch.delenv("RAG_OBSERVABILITY_STDERR", raising=False)
    observability._set_stderr_async(False)
    yield
    observability._set_stderr_async(False)


_TOOL_MODULES = ("search", "documents", "management", "logs", "metrics")


@pytest.fixture(autouse=True)
def _restore_tool_ctx():
    """Undo any test's changes to the module-level ``_ctx`` in rag_mcp.tools.*
    and to the hook that ``guard_tool`` runs before a tool (set_before_tool).

    ``register_all_tools()`` and direct ``mod._ctx = ...`` assignments replace
    shared singletons that tests in other packages rely on.
    """
    import importlib

    from rag_mcp.tools import helpers

    mods = [importlib.import_module(f"rag_mcp.tools.{n}") for n in _TOOL_MODULES]
    saved = {m: getattr(m, "_ctx", None) for m in mods}
    saved_hook = helpers._before_tool
    yield
    for m, ctx in saved.items():
        m._ctx = ctx
    helpers.set_before_tool(saved_hook)
