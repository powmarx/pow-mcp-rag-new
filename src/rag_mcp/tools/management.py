"""Project/file/folder management tools: add, remove, clear."""

import sys
from pathlib import Path

import anyio

from rag_mcp.tools import ToolContext
from rag_mcp.commands import index_command
from rag_mcp.config_loader import (
    append_source,
    drop_project,
    put_project,
    set_project_removed,
)
from rag_mcp.source_scanner import AUTO_TYPE, file_type_for
from rag_mcp.tools.helpers import (
    ToolCall,
    guard_tool,
    removed_project_text,
    stamp_rejection,
    write_rejection,
)

_ctx: ToolContext | None = None


def register(mcp, ctx: ToolContext) -> None:
    """Register management tools on the MCP server."""
    global _ctx
    _ctx = ctx

    mcp.tool()(add_project)
    mcp.tool()(add_file)
    mcp.tool()(add_folder)
    mcp.tool()(add_pattern)
    mcp.tool()(remove_project)
    mcp.tool()(clear_project_index)
    mcp.tool()(remove_file_from_index)


async def add_project(name: str, path: str) -> str:
    """
    Add a new project to the RAG index. Auto-detects source patterns and indexes immediately.

    Args:
        name: Unique project name (e.g., "my-new-api")
        path: Absolute path to the project root directory

    Returns:
        Summary of detected patterns and indexing result
    """
    return await anyio.to_thread.run_sync(lambda: _add_project_sync(name, path))


@guard_tool
def _add_project_sync(name: str, path: str) -> str:
    """Synchronous implementation of add_project (runs in thread pool)."""
    call = ToolCall("add_project", {"name": name, "path": path})

    if not name or not name.strip():
        return call.error("Error: name is required.")
    if not path or not path.strip():
        return call.error("Error: path is required.")

    project_path = Path(path)
    if not project_path.exists():
        return call.error(f"Error: Path does not exist: {path}")
    if not project_path.is_dir():
        return call.error(f"Error: Path is not a directory: {path}")

    existing_names = {p.name for p in _ctx.config.projects}
    if name in existing_names:
        # Check if it's a removed project — re-activate it
        for p in _ctx.config.projects:
            if p.name == name and p.removed:
                _ctx.loader.update(set_project_removed(name, False), into=_ctx.config)
                return call.ok(
                    0,
                    f"Project '{name}' re-activated (was marked as removed). Its sources are kept.",
                )
        return call.error(f"Error: Project '{name}' already exists. Use a different name.")

    from rag_mcp.chunker import Chunker, chunk_metadatas
    from rag_mcp.config_loader import ProjectConfig
    from rag_mcp.file_reader import FileReader
    from rag_mcp.indexing_pipeline import IndexingPipeline
    from rag_mcp.source_scanner import build_source_patterns

    # Same config-driven file-type patterns as discovery (code + docs/specs).
    sources = build_source_patterns(project_path, _ctx.config)

    if not sources:
        return call.error(f"No code or doc/spec files found in: {path}")

    new_project = ProjectConfig(
        name=name,
        description=f"Added via MCP: {project_path.name}",
        base_path=str(project_path).replace("\\", "/"),
        sources=sources,
    )

    _ctx.loader.update(put_project(new_project), into=_ctx.config)

    class SilentConsole:
        def print(self, *args, **kwargs):
            pass

    # The embedding model is lazy-loaded in a background thread on server start;
    # block until it is ready or encode() below raises "Model not loaded".
    try:
        _ctx.ensure_model_loaded()

        file_reader = FileReader()
        chunker = Chunker(_ctx.config.chunking)
        pipeline = IndexingPipeline(
            config=_ctx.config,
            file_reader=file_reader,
            chunker=chunker,
            embedding_gen=_ctx.embedding_gen,
            store=_ctx.store,
            console=SilentConsole(),
        )

        # PDFs are converted to Markdown automatically during indexing (into the
        # configured PDF cache under storage.path), so no separate step is needed.
        chunks = pipeline.index_project(new_project)
    except Exception as e:
        # Roll back the config entry so a failed add doesn't leave a phantom
        # project in config.yaml with no collection behind it.
        try:
            _ctx.loader.update(drop_project(name), into=_ctx.config)
        except Exception as save_error:
            _ctx.config.projects = [p for p in _ctx.config.projects if p is not new_project]
            return call.error(
                f"Error: Indexing failed for project '{name}': {e}\n"
                f"  Additionally, rolling back config.yaml failed: {save_error}"
            )
        return call.error(
            f"Error: Indexing failed for project '{name}': {e}\n"
            f"  Config rolled back — project was not added."
        )

    if chunks == 0:
        return call.ok(
            0,
            f"Project '{name}' added to config but 0 chunks were indexed.\n"
            f"Path: {path}\n"
            f"Patterns detected: {len(sources)}\n"
            f"  The project was kept in config.yaml (patterns may match files later).\n"
            f"  Re-run indexing once matching content exists.",
        )

    output_parts = [
        f"Project '{name}' added and indexed successfully!\n",
        f"Path: {path}",
        f"Patterns detected: {len(sources)}",
        f"Chunks indexed: {chunks}\n",
        "Detected source patterns:",
    ]
    for s in sources:
        output_parts.append(f"  [{s.type}] {s.pattern} - {s.description}")

    return call.ok(chunks, "\n".join(output_parts))


async def add_file(file_path: str, project: str) -> str:
    """
    Index a specific file into an existing project and persist it in config.yaml
    so it gets re-indexed automatically on future runs.

    Args:
        file_path: Absolute path to the file to index
        project: Project name to add the file to (must already exist)

    Returns:
        Confirmation with chunk count, or error message
    """
    return await anyio.to_thread.run_sync(lambda: _add_file_sync(file_path, project))


@guard_tool
def _add_file_sync(file_path: str, project: str) -> str:
    """Synchronous implementation of add_file (runs in thread pool)."""
    call = ToolCall("add_file", {"file_path": file_path, "project": project})

    if not file_path or not file_path.strip():
        return call.error("Error: file_path is required.")
    if not project or not project.strip():
        return call.error("Error: project is required.")

    target = Path(file_path)
    if not target.exists():
        return call.error(f"Error: File does not exist: {file_path}")
    if not target.is_file():
        return call.error(f"Error: Path is not a file: {file_path}")

    # Find the project in config
    project_config = None
    for p in _ctx.config.projects:
        if p.name == project:
            project_config = p
            break

    if project_config is None:
        return call.error(f"Error: Project '{project}' not found. Use list_projects() to see available projects.")

    if project_config.removed:
        return call.error(removed_project_text(project))

    collection = _ctx.store.get_collection(project)
    if collection is None:
        return call.error(f"Error: Project '{project}' has no index. Run `{index_command('--project', project)}` first.")
    rejection = stamp_rejection(_ctx.store, collection)
    if rejection is not None:
        return call.error(rejection)

    # Read the file
    from rag_mcp.chunker import Chunker, chunk_metadatas
    from rag_mcp.config_loader import SourcePattern
    from rag_mcp.file_reader import FileReader

    file_reader = FileReader(pdf_cache_dir=Path(_ctx.config.storage.path) / "pdf_cache")
    base_path = Path(project_config.base_path)

    # Determine relative path
    try:
        relative = target.relative_to(base_path)
        relative_str = str(relative).replace("\\", "/")
    except ValueError:
        relative_str = target.name

    content = file_reader.read(target, base_path if target.is_relative_to(base_path) else target.parent)
    if content is None:
        return call.error(f"Error: Could not read file (binary or encoding issue): {file_path}")

    # Chunk and embed
    chunker = Chunker(_ctx.config.chunking)
    chunks = chunker.chunk(content.content)
    if not chunks:
        return call.error(f"Error: File produced no chunks (empty content): {file_path}")

    _ctx.ensure_model_loaded()

    chunk_texts = [c.content for c in chunks]
    embeddings = _ctx.embedding_gen.encode(chunk_texts)

    # Determine file type from extension
    file_type = file_type_for(target, _ctx.config)

    # Delete existing chunks for this file (if re-adding)
    _ctx.store.delete_file_chunks(collection, relative_str)

    # Store
    metadata_base = {
        "file_path": relative_str,
        "file_type": file_type,
        "file_hash": content.file_hash,
        "project": project,
        "source_description": f"Manually added: {target.name}",
    }
    try:
        _ctx.store.upsert_chunks(
            collection, relative_str, chunk_texts, embeddings, metadata_base,
            chunk_metadatas(chunks, relative_str),
        )
    except Exception as e:
        rejection = write_rejection(_ctx.store, collection, e)
        if rejection is not None:
            return call.error(rejection)
        raise

    # Persist the file pattern in config.yaml so it gets re-indexed
    pattern_str = relative_str
    existing_patterns = {s.pattern for s in project_config.sources}
    if pattern_str not in existing_patterns:
        _ctx.loader.update(append_source(project, SourcePattern(
            pattern=pattern_str,
            type=file_type,
            description=f"Manually added: {target.name}",
        )), into=_ctx.config)

    return call.ok(
        len(chunks),
        f"File indexed and saved to config!\n"
        f"  File: {relative_str}\n"
        f"  Project: {project}\n"
        f"  Type: {file_type}\n"
        f"  Chunks: {len(chunks)}\n"
        f"  Persisted: will be re-indexed automatically",
    )


async def add_folder(folder_path: str, project: str, pattern: str = "**/*") -> str:
    """
    Index all files in a folder into an existing project and persist the pattern
    in config.yaml so the folder gets re-indexed automatically on future runs.

    Args:
        folder_path: Absolute path to the folder to index
        project: Project name to add the folder to (must already exist)
        pattern: Glob pattern for files within the folder (default: "**/*" for all files)

    Returns:
        Confirmation with file/chunk counts, or error message
    """
    return await anyio.to_thread.run_sync(lambda: _add_folder_sync(folder_path, project, pattern))


@guard_tool
def _add_folder_sync(folder_path: str, project: str, pattern: str = "**/*") -> str:
    """Synchronous implementation of add_folder (runs in thread pool)."""
    call = ToolCall("add_folder", {"folder_path": folder_path, "project": project, "pattern": pattern})

    if not folder_path or not folder_path.strip():
        return call.error("Error: folder_path is required.")
    if not project or not project.strip():
        return call.error("Error: project is required.")

    target_dir = Path(folder_path)
    if not target_dir.exists():
        return call.error(f"Error: Folder does not exist: {folder_path}")
    if not target_dir.is_dir():
        return call.error(f"Error: Path is not a folder: {folder_path}")

    # Find the project in config
    project_config = None
    for p in _ctx.config.projects:
        if p.name == project:
            project_config = p
            break

    if project_config is None:
        return call.error(f"Error: Project '{project}' not found. Use list_projects() to see available projects.")

    if project_config.removed:
        return call.error(removed_project_text(project))

    collection = _ctx.store.get_collection(project)
    if collection is None:
        return call.error(f"Error: Project '{project}' has no index. Run `{index_command('--project', project)}` first.")
    rejection = stamp_rejection(_ctx.store, collection)
    if rejection is not None:
        return call.error(rejection)

    import glob as glob_mod

    from rag_mcp.chunker import Chunker, chunk_metadatas
    from rag_mcp.config_loader import SourcePattern
    from rag_mcp.file_reader import FileReader

    file_reader = FileReader(pdf_cache_dir=Path(_ctx.config.storage.path) / "pdf_cache")
    base_path = Path(project_config.base_path)

    # Determine relative folder path
    try:
        relative_dir = target_dir.relative_to(base_path)
        relative_dir_str = str(relative_dir).replace("\\", "/")
    except ValueError:
        return call.error(f"Error: Folder must be inside the project base_path ({base_path})")

    # Build the full glob pattern
    full_pattern = str(target_dir / pattern)
    files = glob_mod.glob(full_pattern, recursive=True)
    files = [f for f in files if Path(f).is_file()]

    if not files:
        return call.error(f"Error: No files found matching pattern '{pattern}' in {folder_path}")

    _ctx.ensure_model_loaded()

    chunker = Chunker(_ctx.config.chunking)
    total_chunks = 0
    indexed_files = 0

    for filepath_str in files:
        filepath = Path(filepath_str)
        content = file_reader.read(filepath, base_path)
        if content is None:
            continue

        chunks = chunker.chunk(content.content)
        if not chunks:
            continue

        chunk_texts = [c.content for c in chunks]
        embeddings = _ctx.embedding_gen.encode(chunk_texts)

        file_type = file_type_for(filepath, _ctx.config)

        _ctx.store.delete_file_chunks(collection, content.relative_path)

        metadata_base = {
            "file_path": content.relative_path,
            "file_type": file_type,
            "file_hash": content.file_hash,
            "project": project,
            "source_description": f"Manually added folder: {relative_dir_str}",
        }
        try:
            _ctx.store.upsert_chunks(
                collection, content.relative_path, chunk_texts, embeddings, metadata_base,
                chunk_metadatas(chunks, content.relative_path),
            )
        except Exception as e:
            rejection = write_rejection(_ctx.store, collection, e)
            if rejection is not None:
                return call.error(rejection)
            raise
        total_chunks += len(chunks)
        indexed_files += 1

    # Persist the folder pattern in config.yaml
    config_pattern = f"{relative_dir_str}/{pattern}"
    existing_patterns = {s.pattern for s in project_config.sources}
    if config_pattern not in existing_patterns:
        _ctx.loader.update(append_source(project, SourcePattern(
            pattern=config_pattern,
            type=AUTO_TYPE,
            description=f"Manually added folder: {relative_dir_str}",
        )), into=_ctx.config)

    return call.ok(
        total_chunks,
        f"Folder indexed and saved to config!\n"
        f"  Folder: {relative_dir_str}\n"
        f"  Pattern: {config_pattern}\n"
        f"  Project: {project}\n"
        f"  Files indexed: {indexed_files}\n"
        f"  Chunks: {total_chunks}\n"
        f"  Persisted: will be re-indexed automatically",
    )


async def add_pattern(
    project: str,
    pattern: str,
    type: str = AUTO_TYPE,
    description: str = "",
) -> str:
    """
    Add a glob pattern to an existing project and index matching files immediately.
    Persists the pattern in config.yaml so it gets re-indexed automatically on future runs.

    Use this when you want to index a specific set of files by pattern rather than
    pointing at a concrete folder path. The pattern is relative to the project base_path.

    Args:
        project: Project name to add the pattern to (must already exist)
        pattern: Glob pattern relative to project base_path (e.g., "doc/specifications/**/*.md")
        type: File type — auto (default: each file gets the type of its extension), or one of
            source, header, documentation, config, which then applies to every file of the pattern
        description: Optional human-readable description for this source entry

    Returns:
        Confirmation with file/chunk counts, or error message

    Examples:
        add_pattern("my-project", "doc/specifications/**/*.md", "documentation", "Hardware specs")
        add_pattern("my-project", "src/**/*.json", "config", "JSON config files")
    """
    return await anyio.to_thread.run_sync(lambda: _add_pattern_sync(project, pattern, type, description))


@guard_tool
def _add_pattern_sync(
    project: str,
    pattern: str,
    type: str = AUTO_TYPE,
    description: str = "",
) -> str:
    """Synchronous implementation of add_pattern (runs in thread pool)."""
    import glob as glob_mod

    call = ToolCall("add_pattern", {"project": project, "pattern": pattern, "type": type})

    # --- Validate inputs ---
    if not project or not project.strip():
        return call.error("Error: project is required.")
    if not pattern or not pattern.strip():
        return call.error("Error: pattern is required.")

    project = project.strip()
    pattern = pattern.strip()

    valid_types = {AUTO_TYPE, "source", "header", "documentation", "config"}
    if type not in valid_types:
        return call.error(f"Error: type must be one of: {', '.join(sorted(valid_types))}. Got '{type}'.")

    # --- Find the project ---
    project_config = None
    for p in _ctx.config.projects:
        if p.name == project:
            project_config = p
            break

    if project_config is None:
        return call.error(f"Error: Project '{project}' not found. Use list_projects() to see available projects.")

    if project_config.removed:
        return call.error(removed_project_text(project))

    collection = _ctx.store.get_collection(project)
    if collection is None:
        return call.error(f"Error: Project '{project}' has no index. Run `{index_command('--project', project)}` first.")
    rejection = stamp_rejection(_ctx.store, collection)
    if rejection is not None:
        return call.error(rejection)

    # --- Resolve files matching the pattern ---
    base_path = Path(project_config.base_path)
    full_pattern = str(base_path / pattern)
    matched = glob_mod.glob(full_pattern, recursive=True)
    files = [Path(f) for f in matched if Path(f).is_file()]

    if not files:
        # Pattern is valid syntax but matches nothing — still persist it (files may appear later)
        from rag_mcp.config_loader import SourcePattern
        existing_patterns = {s.pattern for s in project_config.sources}
        if pattern not in existing_patterns:
            desc = description or f"Manually added pattern: {pattern}"
            _ctx.loader.update(
                append_source(project, SourcePattern(pattern=pattern, type=type, description=desc)),
                into=_ctx.config,
            )
            return call.ok(
                0,
                f"Pattern saved to config (no files matched yet).\n"
                f"  Project: {project}\n"
                f"  Pattern: {pattern}\n"
                f"  Type: {type}\n"
                f"  Note: No files matched '{full_pattern}' right now.\n"
                f"        The pattern is persisted and will be picked up when files appear.",
            )
        else:
            return call.ok(
                0,
                f"Pattern already exists in config (no files matched).\n"
                f"  Project: {project}\n"
                f"  Pattern: {pattern}",
            )

    # --- Index matching files ---
    from rag_mcp.chunker import Chunker, chunk_metadatas
    from rag_mcp.config_loader import SourcePattern
    from rag_mcp.file_reader import FileReader

    _ctx.ensure_model_loaded()
    file_reader = FileReader(pdf_cache_dir=Path(_ctx.config.storage.path) / "pdf_cache")
    chunker = Chunker(_ctx.config.chunking)

    desc = description or f"Manually added pattern: {pattern}"
    total_chunks = 0
    indexed_files = 0
    skipped_files = []

    for filepath in files:
        content = file_reader.read(filepath, base_path)
        if content is None:
            skipped_files.append(filepath.name)
            continue

        chunks = chunker.chunk(content.content)
        if not chunks:
            skipped_files.append(filepath.name)
            continue

        chunk_texts = [c.content for c in chunks]
        embeddings = _ctx.embedding_gen.encode(chunk_texts)

        file_type_for_chunk = file_type_for(filepath, _ctx.config) if type == AUTO_TYPE else type

        _ctx.store.delete_file_chunks(collection, content.relative_path)

        metadata_base = {
            "file_path": content.relative_path,
            "file_type": file_type_for_chunk,
            "file_hash": content.file_hash,
            "project": project,
            "source_description": desc,
        }
        try:
            _ctx.store.upsert_chunks(
                collection, content.relative_path, chunk_texts, embeddings, metadata_base,
                chunk_metadatas(chunks, content.relative_path),
            )
        except Exception as e:
            rejection = write_rejection(_ctx.store, collection, e)
            if rejection is not None:
                return call.error(rejection)
            raise
        total_chunks += len(chunks)
        indexed_files += 1

    # --- Persist pattern in config.yaml ---
    existing_patterns = {s.pattern for s in project_config.sources}
    pattern_is_new = pattern not in existing_patterns
    if pattern_is_new:
        _ctx.loader.update(
            append_source(project, SourcePattern(pattern=pattern, type=type, description=desc)),
            into=_ctx.config,
        )

    lines = [
        f"Pattern indexed and saved to config!\n",
        f"  Project:  {project}",
        f"  Pattern:  {pattern}",
        f"  Type:     {type}",
        f"  Files:    {indexed_files} indexed",
        f"  Chunks:   {total_chunks}",
        f"  Config:   {'added (new)' if pattern_is_new else 'already present (updated index)'}",
    ]
    if skipped_files:
        lines.append(f"  Skipped:  {len(skipped_files)} (binary/unreadable): {', '.join(skipped_files[:5])}")
    lines.append(f"  Persisted: will be re-indexed automatically on future runs")

    return call.ok(total_chunks, "\n".join(lines))


@guard_tool
def remove_project(name: str) -> str:
    """
    Remove a project from the RAG MCP server: marks it as removed in config.yaml.
    Its configuration and its index are kept, so add_project re-activates it.
    The index is deleted only by clear_project_index.

    Args:
        name: Project name to remove (e.g., "my_logs")

    Returns:
        Confirmation of removal with the chunk count kept.
    """
    call = ToolCall("remove_project", {"name": name})

    if not name or not name.strip():
        return call.error("Error: name is required.")

    name = name.strip()

    # Find the project in config
    project_config = None
    for p in _ctx.config.projects:
        if p.name == name:
            project_config = p
            break

    if project_config is None:
        return call.error(f"Error: Project '{name}' not found. Use list_projects() to see available projects.")

    # The index is kept (config_loader.project_state): only count it.
    chunks_kept = 0
    try:
        collection = _ctx.store.get_collection(name)
        if collection is not None:
            chunks_kept = collection.count()
    except Exception as e:
        print(f"[remove_project] Could not count the chunks of the index: {e}", file=sys.stderr)

    try:
        _ctx.loader.update(set_project_removed(name, True), into=_ctx.config)
    except Exception as e:
        return call.error(f"Error: failed to update config.yaml: {e}")

    return call.ok(
        chunks_kept,
        f"Project '{name}' removed from the RAG MCP server.\n"
        f"  Index kept: {chunks_kept} chunks (not searchable while removed)\n"
        f"  Config: marked as removed (configuration preserved)\n"
        f"  To delete the index: clear_project_index('{name}')",
    )


@guard_tool
def clear_project_index(name: str) -> str:
    """
    Clear all indexed data for a project without changing config.yaml. Works
    for active and removed projects, and for an index whose project is no
    longer in config.yaml.

    Args:
        name: Project name to clear (e.g., "my_logs")

    Returns:
        Confirmation with number of chunks deleted.
    """
    call = ToolCall("clear_project_index", {"name": name})

    if not name or not name.strip():
        return call.error("Error: name is required.")

    name = name.strip()

    from rag_mcp.config_loader import PROJECT_NOT_CONFIGURED, project_state

    configured = project_state(_ctx.config, name) != PROJECT_NOT_CONFIGURED

    # Delete the ChromaDB collection
    chunks_deleted = 0
    try:
        collection = _ctx.store.get_collection(name)
        if collection is None and not configured:
            return call.error(f"Error: Project '{name}' not found in config.yaml or in the index.")
        if collection is not None:
            chunks_deleted = collection.count()
            _ctx.store.delete_collection(name)
    except Exception as e:
        return call.error(f"Error deleting collection: {e}")

    return call.ok(
        chunks_deleted,
        f"Index cleared for project '{name}'.\n"
        f"  Chunks deleted: {chunks_deleted}\n"
        + (
            "  Project remains in config.yaml (ready for re-indexing)."
            if configured else
            "  The project is not in config.yaml."
        ),
    )


@guard_tool
def remove_file_from_index(file_path: str, project: str) -> str:
    """
    Remove all indexed chunks for a specific file from a project's index.
    Useful for removing large log files or outdated files without clearing the entire project.

    Args:
        file_path: Relative file path within the project (e.g., "device-26-04-28.log")
        project: Project name (e.g., "my_logs")

    Returns:
        Confirmation with number of chunks removed.
    """
    call = ToolCall("remove_file_from_index", {"file_path": file_path, "project": project})

    if not file_path or not file_path.strip():
        return call.error("Error: file_path is required.")
    if not project or not project.strip():
        return call.error("Error: project is required.")

    file_path = file_path.strip()
    project = project.strip()

    # Get the collection
    collection = _ctx.store.get_collection(project)
    if collection is None:
        return call.error(f"Error: Project '{project}' not found or not indexed. Use list_projects() to see available projects.")

    # Find chunks matching the file path (try exact match and partial match)
    chunks_deleted = 0
    try:
        # Try exact match first
        results = collection.get(
            where={"file_path": file_path},
            include=[],
        )
        if not results["ids"]:
            # Try partial match (file name only, without path prefix)
            all_results = collection.get(include=["metadatas"])
            matching_ids = [
                id_ for id_, meta in zip(all_results["ids"], all_results["metadatas"])
                if meta.get("file_path", "").endswith(file_path)
                or file_path in meta.get("file_path", "")
            ]
            if matching_ids:
                collection.delete(ids=matching_ids)
                chunks_deleted = len(matching_ids)
        else:
            collection.delete(ids=results["ids"])
            chunks_deleted = len(results["ids"])
    except Exception as e:
        return call.error(f"Error removing chunks: {e}")

    if chunks_deleted == 0:
        return call.ok(0, f"No chunks found for file '{file_path}' in project '{project}'.")

    return call.ok(
        chunks_deleted,
        f"Removed '{file_path}' from project '{project}' index.\n"
        f"  Chunks deleted: {chunks_deleted}",
    )
