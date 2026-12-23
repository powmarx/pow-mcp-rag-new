"""The document indexer: the one implementation behind ``rag-mcp index`` and
``python indexer.py``.

``main(repo_root)`` runs it. ``repo_root`` is the repository root when the
indexer.py of a checkout calls it, and None for the rag-mcp command:

* config: RAG_CONFIG_PATH, else <repo_root>/config/config.yaml (checkout) or
  the per-user config.yaml (rag-mcp), see paths.resolve_entry_config_path
* storage.path: paths.resolve_storage_path (RAG_DATA_PATH first)

Usage (``rag-mcp index`` takes the same options):
    python indexer.py                          # Index all projects
    python indexer.py --project NAME           # Index a specific project
    python indexer.py --reset                  # Clear and re-index everything
    python indexer.py --prune                  # Remove chunks for deleted files
    python indexer.py --list-projects          # List indexed projects and chunk counts
    python indexer.py --add-project --name NAME --path PATH        # Add a new project
    python indexer.py --add-folder --project NAME --path DIR [--pattern GLOB]  # Add a folder to an existing project
    python indexer.py --add-pattern --project NAME --pattern GLOB [--type TYPE] [--description DESC]  # Add a pattern to an existing project
    python indexer.py --convert-pdfs [--project NAME | --path DIR]  # Convert PDFs to Markdown
    python indexer.py --estimate [--project NAME]                  # Estimate chunks and DB size
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from rich.markup import escape


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Index project documents for RAG")
    parser.add_argument("--project", type=str, help="Index only a specific project by name (or target project for --add-folder/--add-pattern)")
    parser.add_argument("--reset", action="store_true", help="Clear and re-index everything")
    parser.add_argument("--prune", action="store_true", help="Remove chunks for deleted files")
    parser.add_argument("--add-project", action="store_true", help="Add a new project to config")
    parser.add_argument("--add-folder", action="store_true", help="Add a folder (with --path) to an existing project (--project)")
    parser.add_argument("--add-pattern", action="store_true", help="Add a glob pattern to an existing project (--project)")
    parser.add_argument("--convert-pdfs", action="store_true", help="Convert PDFs to Markdown before indexing")
    parser.add_argument("--estimate", action="store_true", help="Estimate chunks and DB size without indexing")
    parser.add_argument("--name", type=str, help="Project name (for --add-project)")
    parser.add_argument("--path", type=str, help="Project/folder path (for --add-project, --add-folder, or --convert-pdfs)")
    parser.add_argument("--pattern", type=str, default="**/*", help="Glob pattern (for --add-folder, relative to --path; or --add-pattern, relative to project base_path)")
    parser.add_argument("--type", type=str, default="documentation", choices=["source", "header", "documentation", "config"], help="File type classification (for --add-pattern; default: documentation)")
    parser.add_argument("--description", type=str, default="", help="Description for the new source entry (for --add-pattern)")
    parser.add_argument("--list-projects", action="store_true", help="List indexed projects and their statistics (same output as the list_projects MCP tool)")
    return parser


def index_command(repo_root: Path | None) -> str:
    """How the reader runs this indexer: python indexer.py in a checkout, else rag-mcp index."""
    return "python indexer.py" if repo_root is not None else "rag-mcp index"


def _removed_warning(name: str) -> str:
    return (
        f"[yellow]Warning: Project '{name}' is marked as removed in config.yaml (removed: true). "
        f"The command runs, but the RAG MCP server does not search the project. "
        f"Delete the removed line to use it again.[/yellow]"
    )


def _skipped_line(name: str) -> str:
    return f"[yellow]Skipped '{name}': marked as removed in config.yaml[/yellow]"


def _warn_if_removed(config, name: str, console) -> None:
    """Rule of config_loader.project_state: a command named for a removed
    project runs, with a warning."""
    from rag_mcp.config_loader import PROJECT_REMOVED, project_state

    if project_state(config, name) == PROJECT_REMOVED:
        console.print(_removed_warning(name))


def _without_removed(projects, console) -> list:
    """Every project except the removed ones, with one line per skipped project."""
    kept = []
    for project in projects:
        if project.removed:
            console.print(_skipped_line(project.name))
        else:
            kept.append(project)
    return kept


def main(repo_root: Path | None = None) -> None:
    """Run the indexer. ``repo_root``: see the module docstring."""
    from rich.console import Console

    from rag_mcp import observability
    from rag_mcp.config_loader import ConfigLoader
    from rag_mcp.paths import apply_storage_path, resolve_entry_config_path, storage_override_note

    # Arguments first, so --help works without a config.
    args = _parser().parse_args()
    # No colour codes when the output goes to a file or a pipe.
    console = Console(highlight=False, force_terminal=False)

    config_path = resolve_entry_config_path(repo_root)
    loader = ConfigLoader(config_path)
    try:
        config = loader.load()
    except (FileNotFoundError, ValueError) as e:
        console.print(f"[red]Error loading config: {escape(str(e))}[/red]")
        sys.exit(1)
    apply_storage_path(config.storage, repo_root)
    if storage_note := storage_override_note(config.storage):
        print(storage_note, file=sys.stderr)

    # Structured events (embed failures) go to stderr + the same JSONL file
    # the server uses: <storage.path>/observability/events.jsonl.
    observability.configure_from_config(config, "indexer")

    # --- --list-projects: read-only, reuses the list_projects MCP tool ---
    if args.list_projects:
        _handle_list_projects(config, loader)
        return

    # --- --add-project: just registers the project in config, no indexing ---
    if args.add_project:
        _handle_add_project(args, config, loader, console, repo_root=repo_root)
        return

    # --- --add-folder / --add-pattern: index immediately + persist pattern ---
    if args.add_folder:
        _handle_add_folder(args, config, loader, console)
        return
    if args.add_pattern:
        _handle_add_pattern(args, config, loader, console)
        return

    # --- --convert-pdfs: standalone conversion, no embeddings needed ---
    if args.convert_pdfs:
        _handle_convert_pdfs(args, config, console)
        return

    # --- --estimate: dry run, no embeddings/writes ---
    if args.estimate:
        _handle_estimate(args, config, console, config_path)
        return

    _index(args, config, console, config_path)


def _index(args, config, console, config_path: Path) -> None:
    """The normal run: index every project, or the one named by --project."""
    from rag_mcp.chroma_store import ChromaStore
    from rag_mcp.chunker import Chunker
    from rag_mcp.collection_stamp import StampGuardError, identity_of
    from rag_mcp.embedding_generator import EmbeddingGenerator
    from rag_mcp.file_reader import FileReader
    from rag_mcp.indexing_pipeline import IndexingPipeline

    from rag_mcp.config_loader import PROJECT_NOT_CONFIGURED, project_state

    console.print("[bold green]RAG Document Indexer[/bold green]")
    console.print(f"Config: {config_path}\n")

    embedding_gen = EmbeddingGenerator(config.embedding.model, config.embedding.query_instruction)
    # The identity is read at the first write, after the model is loaded below.
    store = ChromaStore(config.storage, identity_provider=lambda: identity_of(embedding_gen))
    store.connect()

    # Which projects: decided before the model is loaded, so an unknown name
    # fails fast. A removed project runs when named, and is skipped otherwise.
    if args.project:
        if project_state(config, args.project) == PROJECT_NOT_CONFIGURED:
            collection = store.get_collection(args.project)
            if collection is not None:
                console.print(
                    f"[red]Error: Project '{args.project}' is not in config.yaml. Its index "
                    f"({collection.count()} chunks) is kept but not searchable. Add it with "
                    f"--add-project, or delete the index with the clear_project_index tool.[/red]"
                )
            else:
                console.print(f"[red]Project '{args.project}' not found in config.yaml[/red]")
                console.print("Available projects:")
                for p in config.projects:
                    console.print(f"  - {p.name}")
            sys.exit(1)
        _warn_if_removed(config, args.project, console)
        projects = [p for p in config.projects if p.name == args.project]
    else:
        projects = _without_removed(config.projects, console)

    console.print("Loading embedding model...")
    try:
        embedding_gen.load()
    except Exception as e:
        console.print(f"[red]Error loading embedding model: {escape(str(e))}[/red]")
        sys.exit(1)
    console.print(f"[green]Model loaded:[/green] {config.embedding.model}\n")

    pipeline = IndexingPipeline(
        config=config,
        file_reader=FileReader(pdf_cache_dir=Path(config.storage.path) / "pdf_cache"),
        chunker=Chunker(config.chunking),
        embedding_gen=embedding_gen,
        store=store,
        console=console,
    )

    total_chunks = 0
    rejected: list[str] = []
    for project in projects:
        try:
            if args.prune:
                pipeline.prune_project(project)
            chunks = pipeline.index_project(project, reset=args.reset)
        except StampGuardError as e:
            # Stop this project, continue with the others, exit 1 at the end
            # (spec docker-deploy-hardening R2.8, R2.9).
            rejected.append(project.name)
            console.print(f"[red]Rejected[/red] {project.name}: {escape(str(e))}", highlight=False)
            continue
        total_chunks += chunks
        console.print(f"[green]Done[/green] {project.name}: {chunks} chunks")

    if rejected:
        console.print(
            f"\n[bold red]Indexing finished with errors in {len(rejected)} project(s): "
            f"{', '.join(rejected)}[/bold red]"
        )
        sys.exit(1)
    console.print(f"\n[bold green]Indexing complete! Total: {total_chunks} chunks[/bold green]")


def _ensure_writable_or_exit(store, collection, console) -> None:
    """The stamp comparison of the add-folder and add-pattern modes. A
    rejection ends the run with status 1 before anything is written."""
    from rag_mcp.collection_stamp import StampGuardError

    try:
        store.ensure_writable(collection)
    except StampGuardError as e:
        console.print(f"[red]Error:[/red] {escape(str(e))}", highlight=False)
        sys.exit(1)


def _exit_on_dimension_rejection(store, collection, exc, console) -> None:
    """chromadb's dimension rejection on a write ends the run with status 1
    and the R2.14 message. Returns for any other exception."""
    mismatch = store.as_stamp_error(collection, exc)
    if mismatch is not None:
        console.print(f"[red]Error:[/red] {escape(str(mismatch))}", highlight=False)
        sys.exit(1)


def _handle_list_projects(config, loader) -> None:
    """Print indexed projects and stats (reuses the list_projects MCP tool)."""
    from rag_mcp.chroma_store import ChromaStore
    from rag_mcp.tools import ToolContext, documents

    store = ChromaStore(config.storage)
    store.connect()

    documents._ctx = ToolContext(
        config=config,
        loader=loader,
        store=store,
        embedding_gen=None,
        ensure_model_loaded=lambda: None,
        reindex_in_progress=lambda: False,
        indexing_cancelled=lambda: False,
        set_indexing_cancelled=lambda v: None,
    )
    print(documents.list_projects())


def _handle_add_project(args, config, loader, console, *, repo_root: Path | None = None) -> None:
    """Auto-detect a project's structure and register it in config.yaml
    (does not index). ``repo_root`` picks the command the last line suggests."""
    from rag_mcp.auto_detector import ProjectAutoDetector
    from rag_mcp.config_loader import ProjectConfig, SourcePattern
    from rag_mcp.source_scanner import build_index_extension_patterns

    if not args.name:
        console.print("[red]Error: --name is required with --add-project[/red]")
        sys.exit(1)

    project_path = Path(args.path) if args.path else Path.cwd()
    project_path = project_path.resolve()
    if not project_path.exists():
        console.print(f"[red]Error: Path does not exist: {project_path}[/red]")
        sys.exit(1)

    removed = next((p for p in config.projects if p.name == args.name and p.removed), None)
    if removed is not None:
        removed.removed = False
        loader.save(config)
        console.print(f"[green]Project '{args.name}' re-activated (was marked as removed). Its sources are kept.[/green]")
        console.print(f"Run [cyan]{index_command(repo_root)} --project {args.name}[/cyan] to index it.")
        return

    console.print(f"[bold green]Auto-detecting project structure[/bold green]")
    console.print(f"  Name: {args.name}")
    console.print(f"  Path: {project_path}\n")

    detector = ProjectAutoDetector()
    detected = detector.detect(project_path)
    sources = [SourcePattern(pattern=d.pattern, type=d.type, description=d.description) for d in detected]
    if not sources:
        console.print(
            "[yellow]No recognizable patterns detected. Falling back to configured index_extensions.[/yellow]"
        )
        sources = build_index_extension_patterns(config)
    new_project = ProjectConfig(
        name=args.name,
        description=f"Auto-detected project at {project_path.name}",
        base_path=str(project_path).replace("\\", "/"),
        sources=sources,
    )

    console.print("[cyan]Detected source patterns:[/cyan]")
    for src in sources:
        console.print(f"  [{src.type}] {src.pattern} — {src.description}")

    existing_names = {p.name for p in config.projects}
    if args.name in existing_names:
        console.print(f"\n[yellow]Warning: Project '{args.name}' already exists in config.yaml[/yellow]")
        console.print("The existing entry will be replaced.")
        config.projects = [p for p in config.projects if p.name != args.name]

    config.projects.append(new_project)
    loader.save(config)

    console.print(f"\n[green]Project '{args.name}' added to config.yaml[/green]")
    console.print(f"Run [cyan]{index_command(repo_root)} --project {args.name}[/cyan] to index it.")


def _handle_add_folder(args, config, loader, console) -> None:
    """Index a folder into an existing project and persist the pattern
    (mirrors the add_folder MCP tool)."""
    import glob as glob_mod
    from rag_mcp.chroma_store import ChromaStore
    from rag_mcp.collection_stamp import identity_of
    from rag_mcp.chunker import Chunker, chunk_metadatas
    from rag_mcp.config_loader import SourcePattern
    from rag_mcp.embedding_generator import EmbeddingGenerator
    from rag_mcp.file_reader import FileReader
    from rag_mcp.tools.helpers import FILE_TYPE_MAP

    if not args.project:
        console.print("[red]Error: --project is required with --add-folder (target project name)[/red]")
        sys.exit(1)
    if not args.path:
        console.print("[red]Error: --path is required with --add-folder (folder to add)[/red]")
        sys.exit(1)

    target_dir = Path(args.path).resolve()
    if not target_dir.exists():
        console.print(f"[red]Error: Folder does not exist: {target_dir}[/red]")
        sys.exit(1)
    if not target_dir.is_dir():
        console.print(f"[red]Error: Path is not a folder: {target_dir}[/red]")
        sys.exit(1)

    project_config = next((p for p in config.projects if p.name == args.project), None)
    if project_config is None:
        console.print(f"[red]Error: Project '{args.project}' not found in config.yaml[/red]")
        console.print("Available projects:")
        for p in config.projects:
            console.print(f"  - {p.name}")
        sys.exit(1)
    _warn_if_removed(config, args.project, console)

    base_path = Path(project_config.base_path)
    try:
        relative_dir = target_dir.relative_to(base_path)
        relative_dir_str = str(relative_dir).replace("\\", "/")
    except ValueError:
        console.print(f"[red]Error: Folder must be inside the project base_path ({base_path})[/red]")
        sys.exit(1)

    full_pattern = str(target_dir / args.pattern)
    files = [f for f in glob_mod.glob(full_pattern, recursive=True) if Path(f).is_file()]
    if not files:
        console.print(f"[red]Error: No files found matching pattern '{args.pattern}' in {target_dir}[/red]")
        sys.exit(1)

    embedding_gen = EmbeddingGenerator(config.embedding.model, config.embedding.query_instruction)
    console.print("Loading embedding model...")
    embedding_gen.load()

    store = ChromaStore(config.storage, identity_provider=lambda: identity_of(embedding_gen))
    store.connect()
    collection = store.get_collection(args.project)
    if collection is None:
        console.print(f"[red]Error: Project '{args.project}' has no index. Run the indexer for it first.[/red]")
        sys.exit(1)
    _ensure_writable_or_exit(store, collection, console)

    file_reader = FileReader(pdf_cache_dir=Path(config.storage.path) / "pdf_cache")
    chunker = Chunker(config.chunking)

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
        embeddings = embedding_gen.encode(chunk_texts)
        file_type = FILE_TYPE_MAP.get(filepath.suffix.lower(), "source")

        store.delete_file_chunks(collection, content.relative_path)
        metadata_base = {
            "file_path": content.relative_path,
            "file_type": file_type,
            "file_hash": content.file_hash,
            "project": args.project,
            "source_description": f"Manually added folder: {relative_dir_str}",
        }
        try:
            store.upsert_chunks(
                collection, content.relative_path, chunk_texts, embeddings, metadata_base,
                chunk_metadatas(chunks, content.relative_path),
            )
        except Exception as e:
            _exit_on_dimension_rejection(store, collection, e, console)
            raise
        total_chunks += len(chunks)
        indexed_files += 1

    config_pattern = f"{relative_dir_str}/{args.pattern}"
    existing_patterns = {s.pattern for s in project_config.sources}
    if config_pattern not in existing_patterns:
        project_config.sources.append(SourcePattern(
            pattern=config_pattern,
            type="source",
            description=f"Manually added folder: {relative_dir_str}",
        ))
        loader.save(config)

    console.print(f"\n[green]Folder indexed and saved to config![/green]")
    console.print(f"  Folder: {relative_dir_str}")
    console.print(f"  Pattern: {config_pattern}")
    console.print(f"  Project: {args.project}")
    console.print(f"  Files indexed: {indexed_files}")
    console.print(f"  Chunks: {total_chunks}")


def _handle_add_pattern(args, config, loader, console) -> None:
    """Add a glob pattern to an existing project and index matching files
    (mirrors the add_pattern MCP tool)."""
    import glob as glob_mod
    from rag_mcp.chroma_store import ChromaStore
    from rag_mcp.collection_stamp import identity_of
    from rag_mcp.chunker import Chunker, chunk_metadatas
    from rag_mcp.config_loader import SourcePattern
    from rag_mcp.embedding_generator import EmbeddingGenerator
    from rag_mcp.file_reader import FileReader
    from rag_mcp.tools.helpers import FILE_TYPE_MAP

    if not args.project:
        console.print("[red]Error: --project is required with --add-pattern (target project name)[/red]")
        sys.exit(1)
    if not args.pattern or args.pattern == "**/*":
        console.print("[red]Error: --pattern is required with --add-pattern (e.g. 'doc/specs/**/*.md')[/red]")
        sys.exit(1)

    project_config = next((p for p in config.projects if p.name == args.project), None)
    if project_config is None:
        console.print(f"[red]Error: Project '{args.project}' not found in config.yaml[/red]")
        console.print("Available projects:")
        for p in config.projects:
            console.print(f"  - {p.name}")
        sys.exit(1)
    _warn_if_removed(config, args.project, console)

    base_path = Path(project_config.base_path)
    full_pattern = str(base_path / args.pattern)
    matched = glob_mod.glob(full_pattern, recursive=True)
    files = [Path(f) for f in matched if Path(f).is_file()]

    desc = args.description or f"Manually added pattern: {args.pattern}"
    existing_patterns = {s.pattern for s in project_config.sources}
    pattern_is_new = args.pattern not in existing_patterns

    if not files:
        if pattern_is_new:
            project_config.sources.append(SourcePattern(pattern=args.pattern, type=args.type, description=desc))
            loader.save(config)
        console.print(f"\n[yellow]Pattern saved to config (no files matched yet).[/yellow]")
        console.print(f"  Project: {args.project}")
        console.print(f"  Pattern: {args.pattern}")
        console.print(f"  Type: {args.type}")
        console.print(f"  Note: No files matched '{full_pattern}' right now.")
        return

    embedding_gen = EmbeddingGenerator(config.embedding.model, config.embedding.query_instruction)
    console.print("Loading embedding model...")
    embedding_gen.load()

    store = ChromaStore(config.storage, identity_provider=lambda: identity_of(embedding_gen))
    store.connect()
    collection = store.get_collection(args.project)
    if collection is None:
        console.print(f"[red]Error: Project '{args.project}' has no index. Run the indexer for it first.[/red]")
        sys.exit(1)
    _ensure_writable_or_exit(store, collection, console)

    file_reader = FileReader(pdf_cache_dir=Path(config.storage.path) / "pdf_cache")
    chunker = Chunker(config.chunking)

    total_chunks = 0
    indexed_files = 0
    for filepath in files:
        content = file_reader.read(filepath, base_path)
        if content is None:
            continue
        chunks = chunker.chunk(content.content)
        if not chunks:
            continue
        chunk_texts = [c.content for c in chunks]
        embeddings = embedding_gen.encode(chunk_texts)
        file_type = FILE_TYPE_MAP.get(filepath.suffix.lower(), args.type)

        store.delete_file_chunks(collection, content.relative_path)
        metadata_base = {
            "file_path": content.relative_path,
            "file_type": file_type,
            "file_hash": content.file_hash,
            "project": args.project,
            "source_description": desc,
        }
        try:
            store.upsert_chunks(
                collection, content.relative_path, chunk_texts, embeddings, metadata_base,
                chunk_metadatas(chunks, content.relative_path),
            )
        except Exception as e:
            _exit_on_dimension_rejection(store, collection, e, console)
            raise
        total_chunks += len(chunks)
        indexed_files += 1

    if pattern_is_new:
        project_config.sources.append(SourcePattern(pattern=args.pattern, type=args.type, description=desc))
        loader.save(config)

    console.print(f"\n[green]Pattern indexed and saved to config![/green]")
    console.print(f"  Project: {args.project}")
    console.print(f"  Pattern: {args.pattern}")
    console.print(f"  Type: {args.type}")
    console.print(f"  Files indexed: {indexed_files}")
    console.print(f"  Chunks: {total_chunks}")
    console.print(f"  Config: {'added (new)' if pattern_is_new else 'already present (updated index)'}")


def _handle_convert_pdfs(args, config, console) -> None:
    """Convert PDF sources to Markdown: under --path, or of the projects in config.yaml."""
    import glob as glob_mod
    from rag_mcp.pdf_converter import PDFConverter

    converter = PDFConverter()

    if args.path:
        target_path = Path(args.path).resolve()
        if not target_path.exists():
            console.print(f"[red]Error: Path does not exist: {target_path}[/red]")
            sys.exit(1)
        console.print(f"[bold green]Converting PDFs in: {target_path}[/bold green]")
        converted = converter.convert_directory(target_path)
        console.print(f"[green]Converted {len(converted)} PDF(s) to Markdown[/green]")
        return

    if args.project:
        projects = [p for p in config.projects if p.name == args.project]
        if not projects:
            console.print(f"[red]Project '{args.project}' not found[/red]")
            sys.exit(1)
        _warn_if_removed(config, args.project, console)
        target_projects = projects
    else:
        target_projects = _without_removed(config.projects, console)

    total_converted = 0
    for project in target_projects:
        base_path = Path(project.base_path)
        if not base_path.exists():
            continue
        console.print(f"[bold green]Converting PDFs for: {project.name}[/bold green]")
        console.print(f"  Path: {base_path}")
        for source in project.sources:
            if "*.pdf" not in source.pattern:
                continue
            pattern = str(base_path / source.pattern)
            for pdf_file in glob_mod.glob(pattern, recursive=True):
                result = converter.convert(Path(pdf_file))
                if result:
                    console.print(f"  [green]{Path(pdf_file).name} -> {result.name}[/green]")
                    total_converted += 1

    console.print(f"\n[green]Converted {total_converted} PDF(s) to Markdown[/green]")


def _handle_estimate(args, config, console, config_path: Path) -> None:
    """Dry-run chunk/size estimate: reads and chunks the files, embeds and writes nothing."""
    import glob as glob_mod
    from rag_mcp.chunker import Chunker
    from rag_mcp.file_reader import FileReader

    console.print("[bold green]RAG Index Estimate[/bold green]")
    console.print(f"Config: {config_path}\n")

    file_reader = FileReader(pdf_cache_dir=Path(config.storage.path) / "pdf_cache")
    chunker = Chunker(config.chunking)

    if args.project:
        projects = [p for p in config.projects if p.name == args.project]
        if not projects:
            console.print(f"[red]Project '{args.project}' not found[/red]")
            sys.exit(1)
        _warn_if_removed(config, args.project, console)
    else:
        projects = _without_removed(config.projects, console)

    KB_PER_CHUNK = 10.0  # empirical: ~10 KB per chunk on disk (including indexes)
    grand_total_files = 0
    grand_total_chunks = 0

    for project in projects:
        base_path = Path(project.base_path)
        if not base_path.exists():
            console.print(f"  [yellow]{project.name}: path not found, skipping[/yellow]")
            continue

        project_files = 0
        project_chunks = 0
        console.print(f"[bold blue]{project.name}[/bold blue]")
        console.print(f"  Path: {base_path}")

        for source in project.sources:
            pattern = str(base_path / source.pattern)
            files = [f for f in glob_mod.glob(pattern, recursive=True) if Path(f).is_file()]
            if not files:
                continue

            source_chunks = 0
            for filepath_str in files:
                content = file_reader.read(Path(filepath_str), base_path)
                if content is None:
                    continue
                source_chunks += len(chunker.chunk(content.content))

            project_files += len(files)
            project_chunks += source_chunks
            console.print(f"  {source.pattern}: {len(files)} files -> ~{source_chunks} chunks")

        console.print(
            f"  [cyan]Subtotal: {project_files} files, ~{project_chunks} chunks, "
            f"~{project_chunks * KB_PER_CHUNK / 1024:.1f} MB on disk[/cyan]\n"
        )
        grand_total_files += project_files
        grand_total_chunks += project_chunks

    estimated_mb = grand_total_chunks * KB_PER_CHUNK / 1024
    console.print(f"[bold green]Total estimate:[/bold green]")
    console.print(f"  Files: {grand_total_files}")
    console.print(f"  Chunks: ~{grand_total_chunks}")
    console.print(f"  DB size: ~{estimated_mb:.0f} MB")
    console.print(f"\n  (Based on ~{KB_PER_CHUNK:.0f} KB per chunk including ChromaDB indexes)")
