"""Search tools: semantic search, hex pattern, variable/function lookup."""

import anyio

import math

from rag_mcp.tools import ToolContext
from rag_mcp.commands import index_command
from rag_mcp.tools.helpers import (
    ToolCall,
    accessible_collections,
    extract_snippet,
    guard_tool,
    open_project_collection,
)
from rag_mcp.tools.search_diagnostics import (
    SearchDiagnostics,
    collection_name,
    record_query_failure,
    stamp_rejected,
)

_ctx: ToolContext | None = None


def register(mcp, ctx: ToolContext) -> None:
    """Register search tools on the MCP server."""
    global _ctx
    _ctx = ctx

    mcp.tool()(search_docs)
    mcp.tool()(search_specs)
    mcp.tool()(search_code)
    mcp.tool()(search_hex_pattern)
    mcp.tool()(find_variable)
    mcp.tool()(find_function)


async def search_docs(query: str, project: str = "", top_k: int = 5, file_type: str = "") -> str:
    """
    Semantic search across indexed project documentation.

    Args:
        query: Natural language search query (e.g., "how does dispense rejection work")
        project: Optional project name to filter results. Leave empty to search all projects.
        top_k: Number of results to return (default: 5, max: 20)
        file_type: Optional filter by file type: "header", "source", "documentation", "config"

    Returns:
        Relevant document chunks with metadata (file path, project, type)
    """
    return await anyio.to_thread.run_sync(lambda: _search_docs_sync(query, project, top_k, file_type))


def _project_of(collection_name_: str) -> str:
    """Project name of a ChromaDB collection name (``<prefix>_<project>``)."""
    prefix = _ctx.config.storage.collection_prefix
    return collection_name_.replace(f"{prefix}_", "", 1)


@guard_tool
def _search_docs_sync(
    query: str,
    project: str = "",
    top_k: int = 5,
    file_type: str = "",
    diagnostics: SearchDiagnostics | None = None,
    client_tool: str = "search_docs",
) -> str:
    """Synchronous implementation of search_docs (runs in thread pool).

    ``diagnostics`` is the collector of the calling tool when this runs nested
    (search_code, find_function, compare_projects). Without one, this call is
    the outermost tool body and creates its own (plan item P0-3(a)).

    Nested, it answers for its caller (plan item P0-3(b)): it never appends
    the skipped-collection lines (the caller appends them once), and the
    caller reads ``call.outcome`` / ``result_count`` / ``all_failed`` instead
    of parsing the text. ``client_tool`` is the tool name the client called,
    used in the all-failed text only. The event stays ``search_docs``.
    """
    call = ToolCall("search_docs", {"query": query, "project": project, "top_k": top_k, "file_type": file_type})
    nested = diagnostics is not None
    diag = diagnostics if nested else SearchDiagnostics()
    diag.calls.append(call)

    # Validate query
    if not query or not query.strip():
        return call.error("Error: query must not be empty.")
    if len(query) > 1000:
        return call.error("Error: query must not exceed 1000 characters.")

    # Clamp top_k
    top_k = min(max(1, top_k), 20)

    # Generate query embedding (lazy load model on first use)
    try:
        _ctx.ensure_model_loaded()
        query_embedding = _ctx.embedding_gen.encode_query(query)
    except Exception as e:
        return call.error(f"Error encoding query: {e}")

    # When reranking is enabled, over-fetch candidates from the bi-encoder
    # vector search so the cross-encoder has a wider pool to rerank from.
    reranking_enabled = bool(_ctx.config.reranker.enabled and _ctx.reranker is not None)
    fetch_k = top_k * _ctx.config.reranker.overfetch_factor if reranking_enabled else top_k
    fetch_k = min(fetch_k, 100)

    results = []

    # Determine which collections to search. ``failed`` holds the ChromaDB
    # names of the collections that failed in this call (P0-3(b)).
    failed: list[str] = []
    if project:
        try:
            collection, access_error = open_project_collection(
                _ctx, project, f"Error: Project '{project}' not found. Use list_projects() to see available projects."
            )
        except Exception as e:
            # Not "not found": the store failed (P0-3(b)2).
            name = f"{_ctx.config.storage.collection_prefix}_{project}"
            diag.record("get_collection", name, e, project=project)
            call.all_failed, call.failed_collections = True, [name]
            return call.error(diag.all_failed_text(client_tool, [name]))
        if access_error:
            return call.error(access_error)
        collections = [collection]
    else:
        collections_meta = accessible_collections(_ctx)
        collections = []
        for col_meta in collections_meta:
            try:
                collections.append(_ctx.store.client.get_collection(name=col_meta.name))
            except Exception as e:
                diag.record("get_collection", col_meta.name, e, project=_project_of(col_meta.name))
                failed.append(col_meta.name)
                continue

    if not collections:
        if failed:
            # Collections were listed but none could be opened.
            call.all_failed, call.failed_collections = True, failed
            return call.error(diag.all_failed_text(client_tool, failed))
        return call.error(f"No indexed collections found. Run `{index_command()}` first.")

    succeeded_here = False

    for collection in collections:
        # Build where filter
        where_filter = None
        if file_type:
            where_filter = {"file_type": file_type}

        name = collection_name(collection)
        col_project = project or _project_of(name)
        # A collection indexed with another model gets no query embedding
        # (spec docker-deploy-hardening R3.5).
        if stamp_rejected(diag, _ctx.store, collection, col_project):
            failed.append(name)
            continue
        try:
            query_results = collection.query(
                query_embeddings=[query_embedding],
                n_results=fetch_k,
                where=where_filter,
                include=["documents", "metadatas", "distances"],
            )
        except Exception as e:
            record_query_failure(diag, _ctx.store, "collection_query", collection, e, col_project)
            failed.append(name)
            continue
        diag.succeeded(name)
        succeeded_here = True

        if query_results["documents"] and query_results["documents"][0]:
            for i, doc in enumerate(query_results["documents"][0]):
                meta = query_results["metadatas"][0][i]
                distance = query_results["distances"][0][i]
                results.append(
                    {
                        "content": doc,
                        "file_path": meta.get("file_path", "unknown"),
                        "project": meta.get("project", "unknown"),
                        "file_type": meta.get("file_type", "unknown"),
                        "relevance": round(max(0.0, min(1.0, 1 - distance)), 4),
                        "description": meta.get("source_description", ""),
                        "breadcrumb": meta.get("breadcrumb", ""),
                    }
                )

    if failed and not succeeded_here:
        # Every targeted collection failed: say so instead of "No results".
        call.all_failed, call.failed_collections = True, failed
        return call.error(diag.all_failed_text(client_tool, failed))
    call.failed_collections = failed
    # Lines for the collections that failed, appended once by the outermost body.
    skipped = "" if nested else diag.partial_block(failed)

    # Sort by bi-encoder relevance and cap the pool before reranking (keeps
    # cross-encoder cost bounded when many collections are searched at once).
    results.sort(key=lambda x: x["relevance"], reverse=True)
    results = results[:fetch_k]

    if reranking_enabled and results:
        try:
            _ctx.ensure_reranker_loaded()
            scores = _ctx.reranker.rerank(query, [r["content"] for r in results])
            for r, score in zip(results, scores):
                # sigmoid → [0,1]; BAAI/bge-reranker-v2-m3 and similar models
                # return unbounded logits, not probabilities.
                r["relevance"] = round(1 / (1 + math.exp(-float(score))), 4)
            results.sort(key=lambda x: x["relevance"], reverse=True)
        except Exception as e:
            # Reranking is a best-effort enhancement — fall back to bi-encoder
            # ordering (already sorted above) rather than failing the search.
            # The free-text line stays: people grep stderr for it.
            diag.record("rerank", "", e)
            print(f"[search] Reranking failed, using vector-search order: {e}", file=__import__("sys").stderr)

    results = results[:top_k]

    if not results:
        return call.ok(0, f"No results found for query: '{query}'" + skipped)

    # Format output
    output_parts = []

    # Warn if reindex is in progress
    if _ctx.reindex_in_progress():
        output_parts.append(
            "⚠️ Note: Background re-indexing is in progress. "
            "Results may not include the latest file changes.\n"
        )

    output_parts.append(f"Found {len(results)} results for: '{query}'\n")
    for i, r in enumerate(results, 1):
        section_line = f"Section: {r['breadcrumb']}\n" if r.get("breadcrumb") else ""
        output_parts.append(
            f"--- Result {i} (relevance: {r['relevance']}) ---\n"
            f"Project: {r['project']}\n"
            f"File: {r['file_path']} ({r['file_type']})\n"
            f"{section_line}"
            f"Description: {r['description']}\n"
            f"Content:\n{r['content']}\n"
        )

    return call.ok(len(results), "\n".join(output_parts) + skipped)


async def search_specs(query: str, project: str = "", top_k: int = 5) -> str:
    """
    Search only specification and documentation files (filters out source code).
    Use when you need "what does the spec say about X" without code noise.

    Args:
        query: Natural language search query
        project: Optional project name filter
        top_k: Number of results (default: 5, max: 20)

    Returns:
        Relevant documentation chunks (specs, requirements, design docs, PDFs)
    """
    return await anyio.to_thread.run_sync(
        lambda: _search_docs_sync(query, project, top_k, "documentation", client_tool="search_specs")
    )


async def search_code(query: str, project: str = "", top_k: int = 5, headers_only: bool = False) -> str:
    """
    Search only source code and header files (filters out documentation).
    Use when you need implementation details.

    Args:
        query: Natural language search query
        project: Optional project name filter
        top_k: Number of results (default: 5, max: 20)
        headers_only: If true, search only header files (API contracts)

    Returns:
        Relevant source code chunks
    """
    return await anyio.to_thread.run_sync(lambda: _search_code_sync(query, project, top_k, headers_only))


def _search_code_sync(query: str, project: str = "", top_k: int = 5, headers_only: bool = False) -> str:
    """Synchronous implementation of search_code (runs in thread pool)."""
    # One collector for both nested searches (plan item P0-3(a)). There is no
    # ToolCall here: search_code is logged as its nested search_docs calls.
    diag = SearchDiagnostics()
    if headers_only:
        text = _search_docs_sync(
            query=query, project=project, top_k=top_k, file_type="header",
            diagnostics=diag, client_tool="search_code",
        )
        hdr = diag.calls[-1]
        return text if hdr.outcome == "error" else text + diag.partial_block()

    # Search both headers and source. The nested results are read from their
    # ToolCall, not from the text (plan item P0-3(b)3).
    results_src = _search_docs_sync(
        query=query, project=project, top_k=top_k, file_type="source",
        diagnostics=diag, client_tool="search_code",
    )
    src = diag.calls[-1]
    results_hdr = _search_docs_sync(
        query=query, project=project, top_k=top_k, file_type="header",
        diagnostics=diag, client_tool="search_code",
    )
    hdr = diag.calls[-1]
    # Both runs get the same arguments except the file type, so an input error
    # (empty query, unknown project) is the same for both: answer it once.
    for run in (src, hdr):
        if run.outcome == "error" and not run.all_failed:
            return run.text
    if src.all_failed and hdr.all_failed:
        return diag.all_failed_text("search_code")
    parts = []
    if hdr.outcome == "ok" and hdr.result_count:
        parts.append(results_hdr)
    if src.outcome == "ok" and src.result_count:
        parts.append(results_src)
    text = "\n".join(parts) if parts else f"No code results found for: '{query}'"
    return text + diag.partial_block()


async def find_function(function_name: str, project: str = "") -> str:
    """
    Find where a function is defined (headers) and used (source files).

    Args:
        function_name: Name of the function to find (e.g., "StoreMoney", "CmdDispense")
        project: Optional project name filter

    Returns:
        Header declarations and source usages of the function
    """
    return await anyio.to_thread.run_sync(lambda: _find_function_sync(function_name, project))


@guard_tool
def _find_function_sync(function_name: str, project: str = "") -> str:
    """Synchronous implementation of find_function (runs in thread pool)."""
    call = ToolCall("find_function", {"function_name": function_name, "project": project})

    if not function_name or not function_name.strip():
        return call.error("Error: function_name is required.")

    results_parts = [f"Searching for function: '{function_name}'\n"]
    diag = SearchDiagnostics()

    # Search in headers (declarations) and in source (implementations/calls).
    # The nested results are read from their ToolCall, not from the text
    # (plan item P0-3(b)3).
    header_results = _search_docs_sync(
        query=f"{function_name} function declaration",
        project=project, top_k=3, file_type="header", diagnostics=diag, client_tool="find_function",
    )
    header = diag.calls[-1]
    source_results = _search_docs_sync(
        query=f"{function_name} implementation call",
        project=project, top_k=5, file_type="source", diagnostics=diag, client_tool="find_function",
    )
    source = diag.calls[-1]
    # An input error (unknown project, empty index) is the same for both runs:
    # answer it once, as an error.
    for run in (header, source):
        if run.outcome == "error" and not run.all_failed:
            return call.error(run.text)
    if header.outcome == "ok" and header.result_count:
        results_parts.append("=== Declarations (headers) ===")
        results_parts.append(header_results)
    if source.outcome == "ok" and source.result_count:
        results_parts.append("\n=== Implementations/Calls (source) ===")
        results_parts.append(source_results)

    # Also try text search for exact name matches
    all_collections = accessible_collections(_ctx)
    prefix = _ctx.config.storage.collection_prefix
    exact_matches = []

    for col_meta in all_collections:
        proj_name = col_meta.name.replace(f"{prefix}_", "", 1)
        if project and proj_name != project:
            continue
        # Opening and reading are separate stages (plan item P0-3(a)).
        try:
            col = _ctx.store.client.get_collection(name=col_meta.name)
        except Exception as e:
            diag.record("get_collection", col_meta.name, e, project=proj_name)
            continue
        try:
            text_results = col.get(
                where_document={"$contains": function_name},
                include=["metadatas"],
            )
            if text_results["ids"]:
                for meta in text_results["metadatas"]:
                    fp = meta.get("file_path", "")
                    if fp not in exact_matches:
                        exact_matches.append(fp)
        except Exception as e:
            diag.record("get", col_meta.name, e, project=proj_name)
            continue
        diag.succeeded(col_meta.name)

    # Every collection failed in every operation (vector and text): an error.
    # A collection that answered any operation counts as searched (P0-3(a)6).
    if diag.has_failures() and not diag.succeeded_collections:
        call.all_failed = True
        return call.error(diag.all_failed_text("find_function"))

    if exact_matches:
        results_parts.append(f"\n=== Files containing '{function_name}' ===")
        for fp in sorted(set(exact_matches))[:15]:
            results_parts.append(f"  {fp}")

    return call.ok(len(exact_matches), "\n".join(results_parts) + diag.partial_block())


@guard_tool
def search_hex_pattern(pattern: str, project: str = "", top_k: int = 10) -> str:
    """
    Search for hex error codes or patterns in indexed documents using text matching.
    Supports partial matches (e.g., '88a153' finds 88a15300, 88a15310, etc.)
    Use this for device error codes, packet IDs, or any hex value lookup.

    Args:
        pattern: Hex pattern to search for (e.g., "88a153", "0x0521", "ERROR_118")
        project: Optional project name to filter results. Leave empty to search all.
        top_k: Maximum results to return (default: 10)

    Returns:
        Document chunks containing the hex pattern with file and project info
    """
    call = ToolCall("search_hex_pattern", {"pattern": pattern, "project": project})
    diag = SearchDiagnostics()

    if not pattern or not pattern.strip():
        return call.error("Error: pattern is required.")

    search_term = pattern.strip().lower().replace("0x", "").replace(" ", "")
    original_pattern = pattern.strip()

    # Determine which collections to search
    failed: list[str] = []
    if project:
        try:
            collection, access_error = open_project_collection(_ctx, project, f"Error: Project '{project}' not found.")
        except Exception as e:
            # Not "not found": the store failed (P0-3(b)2).
            name = f"{_ctx.config.storage.collection_prefix}_{project}"
            diag.record("get_collection", name, e, project=project)
            return call.error(diag.all_failed_text(call.tool, [name]))
        if access_error:
            return call.error(access_error)
        collections_to_search = [(project, collection)]
    else:
        collections_meta = accessible_collections(_ctx)
        prefix = _ctx.config.storage.collection_prefix
        collections_to_search = []
        for col_meta in collections_meta:
            try:
                col = _ctx.store.client.get_collection(name=col_meta.name)
                proj_name = col_meta.name.replace(f"{prefix}_", "", 1)
                collections_to_search.append((proj_name, col))
            except Exception as e:
                diag.record("get_collection", col_meta.name, e, project=col_meta.name.replace(f"{prefix}_", "", 1))
                failed.append(col_meta.name)
                continue

    if not collections_to_search:
        if failed:
            # Collections were listed but none could be opened.
            return call.error(diag.all_failed_text(call.tool, failed))
        return call.error("No indexed collections found.")

    results = []

    for proj_name, col in collections_to_search:
        search_variants = [
            original_pattern,
            search_term,
            original_pattern.upper(),
            f"0x{search_term}",
            f"0x{search_term.upper()}",
            f"${search_term.upper()}",
        ]

        seen_ids = set()
        for variant in search_variants:
            if not variant:
                continue
            try:
                query_results = col.get(
                    where_document={"$contains": variant},
                    include=["documents", "metadatas"],
                )
            except Exception as e:
                diag.record("get", collection_name(col), e, project=proj_name)
                continue
            diag.succeeded(collection_name(col))

            if not query_results["ids"]:
                continue

            for i, doc_id in enumerate(query_results["ids"]):
                if doc_id in seen_ids:
                    continue
                seen_ids.add(doc_id)

                doc = query_results["documents"][i]
                meta = query_results["metadatas"][i]
                snippet = extract_snippet(doc, variant, context_chars=200)

                results.append({
                    "snippet": snippet,
                    "file_path": meta.get("file_path", "unknown"),
                    "project": proj_name,
                    "file_type": meta.get("file_type", "unknown"),
                    "matched_variant": variant,
                })

            if len(results) >= top_k:
                break
        if len(results) >= top_k:
            break

    if diag.has_failures() and not diag.succeeded_collections:
        return call.error(diag.all_failed_text(call.tool))
    skipped = diag.partial_block()

    results = results[:top_k]

    if not results:
        return call.ok(0, f"No matches found for pattern: '{original_pattern}'" + skipped)

    output_parts = [f"Found {len(results)} matches for: '{original_pattern}'\n"]
    for i, r in enumerate(results, 1):
        output_parts.append(
            f"--- Match {i} ---\n"
            f"Project: {r['project']}\n"
            f"File: {r['file_path']} ({r['file_type']})\n"
            f"Matched: {r['matched_variant']}\n"
            f"Context:\n{r['snippet']}\n"
        )

    return call.ok(len(results), "\n".join(output_parts) + skipped)


@guard_tool
def find_variable(variable_name: str, project: str = "") -> str:
    """
    Find where a specific variable, constant, enum value, or #define is defined and used.
    Uses text matching to find exact occurrences across indexed files.

    Args:
        variable_name: Name of the variable/constant to find 
        project: Optional project name filter

    Returns:
        Files containing the variable with context snippets
    """
    call = ToolCall("find_variable", {"variable_name": variable_name, "project": project})
    diag = SearchDiagnostics()

    if not variable_name or not variable_name.strip():
        return call.error("Error: variable_name is required.")

    name = variable_name.strip()

    # Determine which collections to search
    failed: list[str] = []
    if project:
        try:
            collection, access_error = open_project_collection(_ctx, project, f"Error: Project '{project}' not found.")
        except Exception as e:
            # Not "not found": the store failed (P0-3(b)2).
            name = f"{_ctx.config.storage.collection_prefix}_{project}"
            diag.record("get_collection", name, e, project=project)
            return call.error(diag.all_failed_text(call.tool, [name]))
        if access_error:
            return call.error(access_error)
        collections_to_search = [(project, collection)]
    else:
        collections_meta = accessible_collections(_ctx)
        prefix = _ctx.config.storage.collection_prefix
        collections_to_search = []
        for col_meta in collections_meta:
            try:
                col = _ctx.store.client.get_collection(name=col_meta.name)
                proj_name = col_meta.name.replace(f"{prefix}_", "", 1)
                collections_to_search.append((proj_name, col))
            except Exception as e:
                diag.record("get_collection", col_meta.name, e, project=col_meta.name.replace(f"{prefix}_", "", 1))
                failed.append(col_meta.name)
                continue

    if not collections_to_search:
        if failed:
            # Collections were listed but none could be opened.
            return call.error(diag.all_failed_text(call.tool, failed))
        return call.error("No indexed collections found.")

    results = []
    seen_files = set()

    for proj_name, col in collections_to_search:
        try:
            query_results = col.get(
                where_document={"$contains": name},
                include=["documents", "metadatas"],
            )
        except Exception as e:
            diag.record("get", collection_name(col), e, project=proj_name)
            continue
        diag.succeeded(collection_name(col))

        if not query_results["ids"]:
            continue

        for i, doc in enumerate(query_results["documents"]):
            meta = query_results["metadatas"][i]
            file_path = meta.get("file_path", "unknown")
            file_key = f"{proj_name}:{file_path}"

            if file_key in seen_files:
                continue
            seen_files.add(file_key)

            snippet = extract_snippet(doc, name, context_chars=150)

            results.append({
                "snippet": snippet,
                "file_path": file_path,
                "project": proj_name,
                "file_type": meta.get("file_type", "unknown"),
            })

            if len(results) >= 15:
                break
        if len(results) >= 15:
            break

    if diag.has_failures() and not diag.succeeded_collections:
        return call.error(diag.all_failed_text(call.tool))
    skipped = diag.partial_block()

    if not results:
        return call.ok(0, f"No occurrences found for: '{name}'" + skipped)

    output_parts = [f"Found '{name}' in {len(results)} file(s):\n"]
    for i, r in enumerate(results, 1):
        output_parts.append(
            f"--- {i}. {r['file_path']} ({r['file_type']}) ---\n"
            f"Project: {r['project']}\n"
            f"Context:\n{r['snippet']}\n"
        )

    return call.ok(len(results), "\n".join(output_parts) + skipped)
