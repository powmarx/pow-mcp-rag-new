"""The MCP server: the one implementation behind ``rag-mcp serve`` and
``python server.py``.

``main(repo_root)`` runs it. ``repo_root`` is the repository root when the
server.py of a checkout calls it, and None for the rag-mcp command:

* config: RAG_CONFIG_PATH, else <repo_root>/config/config.yaml (checkout) or
  the per-user config.yaml (rag-mcp), see paths.resolve_entry_config_path
* storage.path: paths.resolve_storage_path (RAG_DATA_PATH first)

Flags:
    --reindex     Re-index changed files of every project in the background after startup
    --no-reindex  Accepted for older configs. The server does not re-index by default.
    --http        Streamable HTTP transport (--host H, MCP_HTTP_HOST, --port N, MCP_HTTP_PORT, MCP_HTTP_PATH)
    --list-tools  Print the tools and exit

``build_server`` does the startup and returns a ``Server`` without running the
event loop, so tests build a server without side effects at import time.

The embedding model is loaded before ``mcp.run()`` starts the event loop.
Loading it lazily from inside a tool call (an anyio worker thread) can hang
the first call (the "httpx/anyio deadlock"). With --reindex it loads in a
background thread that starts before the event loop. That thread holds the
model lock and always signals when it ends, so a failed load cannot leave a
caller waiting.
"""

from __future__ import annotations

import json
import os
import sys
import threading
import time
import warnings
from pathlib import Path
from typing import Any

REINDEX_FLAG = "--reindex"
NO_REINDEX_FLAG = "--no-reindex"


def _suppress_fastmcp_lifespan_warning() -> None:
    """Suppress known upstream pydantic-settings warning from FastMCP internals."""
    warnings.filterwarnings(
        "ignore",
        message=r".*lifespan.*incomplete definition.*",
        module=r"pydantic_settings\.sources\.utils",
    )
    try:
        from pydantic_settings.sources.utils import IncompleteFieldDefinitionWarning
    except ImportError:
        return
    warnings.filterwarnings(
        "ignore",
        message=r".*lifespan.*incomplete definition.*",
        category=IncompleteFieldDefinitionWarning,
    )


def _log(message: str) -> None:
    print(message, file=sys.stderr)


def _fatal(message: str) -> None:
    _log(f"[fatal] {message}")
    sys.exit(1)


class Server:
    """The pieces of a running server and the state the tools share."""

    def __init__(self, *, config, config_path: Path, loader, store, embedding_gen, reranker) -> None:
        self.config = config
        self.config_path = config_path
        self.loader = loader
        self.store = store
        self.embedding_gen = embedding_gen
        self.reranker = reranker
        self.mcp: Any = None
        self.ctx: Any = None
        self.reindex_in_progress = False
        self.indexing_cancelled = False
        self.model_error: BaseException | None = None
        self.model_ready = threading.Event()
        # Background threads are named rag-mcp-* (tests wait for them).
        self.status_thread: threading.Thread | None = None
        self.reindex_thread: threading.Thread | None = None  # set with --reindex
        self._embedding_lock = threading.Lock()
        self._reranker_lock = threading.Lock()

    # -- models ---------------------------------------------------------------

    def load_model(self) -> bool:
        """Load the embedding model once, under the lock. Always sets
        ``model_ready`` when it returns. False (and ``model_error``) on failure."""
        try:
            with self._embedding_lock:
                if self.embedding_gen.model is None:
                    self.embedding_gen.load()
            self.model_error = None
            return True
        except Exception as exc:
            self.model_error = exc
            _log(f"[fatal] Embedding model {self.config.embedding.model} failed to load: {exc}")
            return False
        finally:
            self.model_ready.set()

    def ensure_model_loaded(self) -> None:
        """Called by every tool that embeds text. Waits for a background load,
        then loads under the lock if the model is still missing, so a failed
        load is retried and raises its own error to the tool."""
        if self.embedding_gen.model is not None:
            return
        self.model_ready.wait()
        with self._embedding_lock:
            if self.embedding_gen.model is None:
                self.embedding_gen.load()

    def ensure_reranker_loaded(self) -> None:
        """Lazily load the cross-encoder reranker on first search. No-op if disabled."""
        if self.reranker is None or self.reranker.model is not None:
            return
        with self._reranker_lock:
            if self.reranker.model is None:
                _log("[search] Loading reranker model...")
                load_start = time.time()
                self.reranker.load()
                _log(f"[search] Reranker model loaded in {(time.time() - load_start) * 1000:.0f}ms")

    def set_indexing_cancelled(self, value: bool) -> None:
        self.indexing_cancelled = value

    # -- background work ------------------------------------------------------

    def log_index_status(self) -> None:
        from rag_mcp.config_loader import PROJECT_REMOVED
        from rag_mcp.tools.helpers import split_accessible

        try:
            collections, hidden = split_accessible(self.config, self.store.list_collections())
            if not collections:
                from rag_mcp.commands import index_command

                _log(
                    "[startup] WARNING: No projects indexed yet. "
                    f"Run `{index_command()}` to index your projects before searching."
                )
            else:
                total_chunks = sum(
                    self.store.client.get_collection(name=c.name).count() for c in collections
                )
                _log(f"[startup] {len(collections)} project(s) indexed, {total_chunks} total chunks available")
            if hidden:
                names = ", ".join(
                    f"{name} ({'removed' if state == PROJECT_REMOVED else 'not in config.yaml'})"
                    for name, state in hidden
                )
                _log(f"[startup] Not accessible: {names}. Their indexes are kept.")
        except Exception as e:
            _log(f"[startup] Could not check index status: {e}")

    def background_reindex(self) -> None:
        """Re-index every eligible project. Runs in a thread after the model loaded."""
        from rag_mcp.chunker import Chunker
        from rag_mcp.collection_stamp import StampGuardError
        from rag_mcp.file_reader import FileReader
        from rag_mcp.indexing_pipeline import IndexingPipeline

        self.reindex_in_progress = True
        self.indexing_cancelled = False
        try:
            class SilentConsole:
                def print(self, *args, **kwargs):
                    pass

            pipeline = IndexingPipeline(
                config=self.config,
                file_reader=FileReader(),
                chunker=Chunker(self.config.chunking),
                embedding_gen=self.embedding_gen,
                store=self.store,
                console=SilentConsole(),
            )

            total_new_chunks = 0
            reindex_start = time.time()
            projects = self.config.projects
            eligible = [p for p in projects if p.auto_reindex and not p.removed and Path(p.base_path).exists()]
            skipped = [p for p in projects if not p.auto_reindex or p.removed]
            _log(
                f"[reindex] {len(eligible)} project(s) to index"
                + (f", {len(skipped)} skipped (auto_reindex=false or removed)" if skipped else "")
            )

            for idx, project in enumerate(eligible, 1):
                if self.indexing_cancelled:
                    _log(f"[reindex] Cancelled after {idx - 1}/{len(eligible)} projects")
                    break
                project_start = time.time()
                _log(f"[reindex] [{idx}/{len(eligible)}] {project.name}...")
                try:
                    chunks = pipeline.index_project(project, is_cancelled=lambda: self.indexing_cancelled)
                except StampGuardError as e:
                    # A rejected project does not end the reindex (R2.12).
                    _log(f"[reindex] [{idx}/{len(eligible)}] {project.name}: rejected: {e}")
                    continue
                project_ms = (time.time() - project_start) * 1000
                if chunks > 0:
                    _log(f"[reindex] [{idx}/{len(eligible)}] {project.name}: {chunks} chunks ({project_ms:.0f}ms)")
                else:
                    _log(f"[reindex] [{idx}/{len(eligible)}] {project.name}: up to date ({project_ms:.0f}ms)")
                total_new_chunks += chunks

            reindex_ms = (time.time() - reindex_start) * 1000
            if self.indexing_cancelled:
                _log(f"[reindex] Stopped (cancelled): {total_new_chunks} chunks in {reindex_ms:.0f}ms")
            elif total_new_chunks > 0:
                _log(f"[reindex] Done: {total_new_chunks} chunks in {reindex_ms:.0f}ms")
            else:
                _log(f"[reindex] Done: up to date ({reindex_ms:.0f}ms)")
        except Exception as e:
            _log(f"[reindex] Failed: {e}")
        finally:
            self.reindex_in_progress = False

    def start_background_model_load_and_reindex(self) -> threading.Thread:
        def run() -> None:
            _log("[startup] Loading embedding model (background)...")
            load_start = time.time()
            if not self.load_model():
                return
            _log(f"[startup] Embedding model loaded in {(time.time() - load_start) * 1000:.0f}ms")
            self.background_reindex()

        thread = threading.Thread(target=run, daemon=True, name="rag-mcp-reindex")
        thread.start()
        return thread


def _server_info(repo_root: Path | None) -> dict:
    """config/server_info.json of the checkout, else the bundled copy."""
    from rag_mcp.paths import resolve_package_data_file

    candidates = [repo_root / "config" / "server_info.json"] if repo_root is not None else []
    candidates.append(resolve_package_data_file("server_info.json"))
    for path in candidates:
        if path.exists():
            return json.loads(path.read_text(encoding="utf-8"))
    return {"name": "rag-mcp", "version": "1.0.0"}


LOOPBACK_HOSTS = ("127.0.0.1", "localhost", "::1")


def _flag_value(argv: list[str], flag: str) -> str | None:
    """The value after ``flag`` in argv, or None when the flag or its value is missing."""
    if flag in argv:
        idx = argv.index(flag)
        if idx + 1 < len(argv):
            return argv[idx + 1]
    return None


def _warn_if_exposed(host: str, port: int) -> None:
    """Warn when the HTTP transport accepts connections from other machines.
    Not in the Docker image, where the published port (docker run -p)
    decides who can connect."""
    if host in LOOPBACK_HOSTS or os.environ.get("RAG_RUNTIME") == "docker":
        return
    _log(
        f"[warning] The HTTP transport listens on {host}:{port} with no authentication: "
        f"any machine that can reach this port can call every tool, including "
        f"clear_project_index. Use --host 127.0.0.1 unless the network is trusted."
    )


def _http_settings(argv: list[str]) -> tuple[str, int, str]:
    """Host, port and path of the HTTP transport.

    The host is --host H, else MCP_HTTP_HOST, else 127.0.0.1. The flag wins
    over the variable because the Docker image sets MCP_HTTP_HOST=0.0.0.0 as
    its default. MCP_HTTP_PORT is used as given. Otherwise --port N (default
    8000) is the first port tried, and the next free one is taken when it is
    in use."""
    import socket

    host = _flag_value(argv, "--host") or os.environ.get("MCP_HTTP_HOST", "").strip() or "127.0.0.1"
    path = os.environ.get("MCP_HTTP_PATH", "/mcp")
    env_port = os.environ.get("MCP_HTTP_PORT")
    if env_port:
        port = int(env_port)
        _log(f"[startup] HTTP transport on {host}:{port}{path} (MCP_HTTP_PORT)")
        _warn_if_exposed(host, port)
        return host, port, path

    requested = int(_flag_value(argv, "--port") or 8000)
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    max_tries = 10
    for port in range(requested, requested + max_tries):
        with socket.socket(family, socket.SOCK_STREAM) as s:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                s.bind((host, port))
            except OSError:
                continue
        if port != requested:
            _log(f"[startup] Port {requested} in use — using {port} instead")
        _log(f"[startup] HTTP transport on {host}:{port}{path}")
        _warn_if_exposed(host, port)
        return host, port, path
    raise OSError(
        f"No free port found in range {requested}–{requested + max_tries - 1}. "
        f"Set MCP_HTTP_PORT to an explicit free port."
    )


def build_server(argv: list[str], repo_root: Path | None = None, *, load_model: bool = True) -> Server:
    """Load the config, connect ChromaDB, prepare the models and register the
    tools. With --reindex, start the background model load and re-index;
    otherwise load the model now (``load_model=False`` skips it, for
    --list-tools). Exits with a ``[fatal]`` line on a startup error."""
    from rag_mcp import commands

    commands.set_entry(repo_root)
    _suppress_fastmcp_lifespan_warning()

    from mcp.server.fastmcp import FastMCP

    from rag_mcp import observability
    from rag_mcp.chroma_store import ChromaStore
    from rag_mcp.collection_stamp import identity_of
    from rag_mcp.config_loader import ConfigLoader, reranker_not_configured_warning
    from rag_mcp.embedding_generator import EmbeddingGenerator
    from rag_mcp.paths import apply_storage_path, resolve_entry_config_path, storage_override_note
    from rag_mcp.reranker import Reranker
    from rag_mcp.tools import ToolContext, register_all_tools

    startup_start = time.time()
    reindex = REINDEX_FLAG in argv

    config_path = resolve_entry_config_path(repo_root)
    try:
        loader = ConfigLoader(config_path)
        config = loader.load()
    except Exception as e:
        _fatal(f"Failed to load config: {e}")

    embedding_gen = EmbeddingGenerator(config.embedding.model, config.embedding.query_instruction)
    _log(f"[startup] Embedding model configured: {config.embedding.model} (lazy load)")

    reranker = Reranker(config.reranker.model) if config.reranker.active else None
    if reranker:
        _log(f"[startup] Reranker configured: {config.reranker.model} (lazy load)")
    else:
        _rerank_warning = reranker_not_configured_warning(config, config_path)
        print(f"[warning] {_rerank_warning}" if _rerank_warning else "[startup] Reranker disabled", file=sys.stderr)

    server: Server | None = None
    try:
        apply_storage_path(config.storage, repo_root)
        if storage_note := storage_override_note(config.storage):
            _log(storage_note)

        def _embedding_identity():
            # The identity needs the loaded model (spec docker-deploy-hardening R1.9).
            server.ensure_model_loaded()
            return identity_of(embedding_gen)

        store = ChromaStore(config.storage, identity_provider=_embedding_identity)
        store.connect()
    except Exception as e:
        _fatal(f"Failed to connect to ChromaDB: {e}")

    server = Server(
        config=config, config_path=config_path, loader=loader, store=store,
        embedding_gen=embedding_gen, reranker=reranker,
    )

    # Structured tool-call events: stderr + <storage.path>/observability/events.jsonl
    # (RAG_OBSERVABILITY_LOG_PATH overrides the file location).
    event_log = observability.configure_from_config(config, "server")
    _log(f"[startup] Event log: {event_log}")
    _log(f"[startup] Core ready in {(time.time() - startup_start) * 1000:.0f}ms")

    if load_model:
        server.status_thread = threading.Thread(
            target=server.log_index_status, daemon=True, name="rag-mcp-index-status"
        )
        server.status_thread.start()
        if reindex:
            server.reindex_thread = server.start_background_model_load_and_reindex()
            _log("[startup] Background reindex scheduled (waiting for model)")
        else:
            _log("[startup] Auto-reindex off (pass --reindex to re-index changed files at startup)")
            _log("[startup] Loading embedding model (required before event loop)...")
            if not server.load_model():
                sys.exit(1)
            _log("[startup] Model ready")
    else:
        # Nothing loads it now (--list-tools): a tool call loads it on demand.
        server.model_ready.set()

    info = _server_info(repo_root)
    if "--http" in argv:
        host, port, path = _http_settings(argv)
        mcp = FastMCP(info["name"], host=host, port=port, streamable_http_path=path)
    else:
        mcp = FastMCP(info["name"])

    ctx = ToolContext(
        config=config,
        loader=loader,
        store=store,
        embedding_gen=embedding_gen,
        ensure_model_loaded=server.ensure_model_loaded,
        reindex_in_progress=lambda: server.reindex_in_progress,
        indexing_cancelled=lambda: server.indexing_cancelled,
        set_indexing_cancelled=server.set_indexing_cancelled,
        reranker=reranker,
        ensure_reranker_loaded=server.ensure_reranker_loaded,
    )
    register_all_tools(mcp, ctx)
    server.mcp = mcp
    server.ctx = ctx
    return server


def _print_tools(mcp) -> None:
    print("Available tools:")
    for tool in sorted(mcp._tool_manager._tools.values(), key=lambda t: t.name):
        params = []
        if hasattr(tool, "parameters") and tool.parameters:
            schema = tool.parameters.get("properties", {})
            required = tool.parameters.get("required", [])
            for pname in schema:
                suffix = "" if pname in required else "?"
                params.append(f"{pname}{suffix}")
        print(f"  - {tool.name}({', '.join(params)})")
        if tool.description:
            print(f"      {tool.description.strip().splitlines()[0]}")


def main(repo_root: Path | None = None) -> None:
    """Run the MCP server. ``repo_root``: see the module docstring."""
    # Line-buffered stderr so background thread logs reach MCP clients
    # (Kiro, VS Code) that read stderr through a pipe.
    sys.stderr.reconfigure(line_buffering=True)
    argv = sys.argv[1:]
    list_tools = "--list-tools" in argv
    server = build_server(argv, repo_root, load_model=not list_tools)
    if list_tools:
        _print_tools(server.mcp)
    elif "--http" in argv:
        server.mcp.run(transport="streamable-http")
    else:
        server.mcp.run()
