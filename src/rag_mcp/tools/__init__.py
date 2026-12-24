"""
MCP tool implementations for the RAG server.

Tools are organized by function:
- search.py:     Semantic search, hex pattern, variable/function lookup
- documents.py:  Document retrieval, project listing, summaries
- management.py: Project/file/folder addition and removal
- logs.py:       Log search, indexing, cancellation
- metrics.py:    Live observability counters (get_metrics)
"""

import sys
from dataclasses import dataclass, field
from typing import Any

from rag_mcp.chroma_store import ChromaStore
from rag_mcp.config_lock import file_stamp
from rag_mcp.config_loader import AppConfig, ConfigLoader, restart_reason
from rag_mcp.embedding_generator import EmbeddingGenerator
from rag_mcp.reranker import Reranker


@dataclass
class ToolContext:
    """Shared context passed to all tool modules at registration time."""

    config: AppConfig
    loader: ConfigLoader
    store: ChromaStore
    embedding_gen: EmbeddingGenerator
    ensure_model_loaded: Any  # Callable[[], None]
    reindex_in_progress: Any  # Callable[[], bool]
    indexing_cancelled: Any   # Callable[[], bool]
    set_indexing_cancelled: Any  # Callable[[bool], None]
    reranker: Reranker | None = None
    ensure_reranker_loaded: Any = None  # Callable[[], None]

    def refresh_config(self) -> None:
        """Reload the project list when config.yaml changed since this process
        last read or wrote it, for example after the indexer or another server
        added a project. A change of model or storage is not applied: a
        message on stderr asks for a restart. Runs before every tool
        (helpers.guard_tool)."""
        loader = self.loader
        stamp = file_stamp(loader.config_path)
        if stamp is None or stamp == loader.loaded_stamp:
            return
        # The loader's mutex: an update in another thread sets the project
        # list too, and the last file read must be the one kept.
        with loader.mutex:
            stamp = file_stamp(loader.config_path)
            if stamp is None or stamp == loader.loaded_stamp:
                return
            try:
                fresh = loader.load()
            except Exception as exc:
                # Not read again until the file changes once more.
                loader.loaded_stamp = stamp
                print(
                    f"[config] {loader.config_path} changed but could not be read, so the "
                    f"project list was not reloaded: {exc}",
                    file=sys.stderr,
                )
                return
            reason = restart_reason(self.config, fresh)
            if reason is not None:
                print(
                    f"[config] {loader.config_path} changed ({reason}). Restart the server to "
                    f"use the change. The project list was not reloaded.",
                    file=sys.stderr,
                )
                return
            self.config.projects = fresh.projects
            print(
                f"[config] {loader.config_path} changed: project list reloaded "
                f"({len(fresh.projects)} projects).",
                file=sys.stderr,
            )


def register_all_tools(mcp, ctx: ToolContext) -> None:
    """Register all MCP tools from submodules."""
    from rag_mcp.tools import search, documents, management, logs, metrics
    from rag_mcp.tools.helpers import set_before_tool

    set_before_tool(ctx.refresh_config)
    search.register(mcp, ctx)
    documents.register(mcp, ctx)
    management.register(mcp, ctx)
    logs.register(mcp, ctx)
    metrics.register(mcp, ctx)
