"""Project discovery: the one implementation behind ``rag-mcp discover`` and
``python scripts/setup_discover.py`` (which setup.bat, setup.sh and
setup-docker.* run).

Lists the root folders under a directory, asks which ones to add and adds
each selected folder to config.yaml as one project (nested code included),
with the source patterns detected in it. It does not index.

``main(repo_root)`` runs it. ``repo_root`` is the repository root when the
scripts/setup_discover.py of a checkout calls it, and None for the rag-mcp
command. The config is --config, else RAG_CONFIG_PATH, else
<repo_root>/config/config.yaml (checkout) or the per-user config (rag-mcp).

Selection:
  - Interactive (a TTY): the user picks from a numbered list.
  - Non-interactive (no TTY): all listed folders are selected (a note is printed).
  - Scripted: pass --select "1,3,5" / --select all / --select none, or --all.
"""

from __future__ import annotations

import argparse
import os
import shutil
import sys
from pathlib import Path


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Discover and select root folders to index")
    parser.add_argument("projects_root", type=str, help="Parent directory to scan")
    parser.add_argument("--ignore", nargs="*", default=[],
                        help="Prefix patterns to hide from the list (e.g., tools- components-)")
    parser.add_argument("--select", default=None,
                        help="Non-interactive selection: comma-separated numbers, 'all', or 'none'")
    parser.add_argument("--all", action="store_true", help="Select all discovered folders")
    parser.add_argument("--list", action="store_true", dest="list_only",
                        help="Only print the numbered root-folder list and exit (no selection/write)")
    parser.add_argument(
        "--config",
        default=None,
        help="Config file to read and write (default: RAG_CONFIG_PATH, else config/config.yaml of "
             "the checkout for scripts/setup_discover.py, or the per-user config for rag-mcp "
             "discover). Created from config.template.yaml when it does not exist.",
    )
    return parser


def config_path_for(config_arg: str | None, repo_root: Path | None) -> Path:
    """The config.yaml that discovery reads and writes. Nothing is created:
    --list must not write files."""
    from rag_mcp.paths import default_config_path

    if config_arg:
        return Path(config_arg)
    env = os.environ.get("RAG_CONFIG_PATH", "").strip()
    if env:
        return Path(env)
    if repo_root is not None:
        return repo_root / "config" / "config.yaml"
    return default_config_path()


def _template_path(repo_root: Path | None) -> Path:
    """config/config.template.yaml of the checkout, else the bundled copy."""
    from rag_mcp.paths import resolve_package_data_file

    if repo_root is not None:
        checkout = repo_root / "config" / "config.template.yaml"
        if checkout.exists():
            return checkout
    return resolve_package_data_file("config.template.yaml")


def _seed(config_path: Path, template_path: Path, repo_root: Path | None) -> None:
    """Create config_path: from the checkout template, or the way rag-mcp
    serve creates the per-user config (paths._seed_config)."""
    if repo_root is None:
        from rag_mcp.paths import _seed_config

        _seed_config(config_path)
        return
    config_path.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy(template_path, config_path)
    print(f"  Created {config_path.name} from template")


def main(repo_root: Path | None = None) -> None:
    from rag_mcp.config_loader import ConfigLoader, ProjectConfig
    from rag_mcp.source_scanner import build_source_patterns

    args = _parser().parse_args()

    projects_root = Path(args.projects_root).resolve()
    if not projects_root.exists():
        print(f"Error: PROJECTS_ROOT does not exist: {projects_root}", file=sys.stderr)
        sys.exit(1)

    template_path = _template_path(repo_root)
    config_path = config_path_for(args.config, repo_root)

    # Seed the target config from the template if it doesn't exist yet
    # (skipped in --list mode: merely listing folders shouldn't create files).
    if not args.list_only and not config_path.exists():
        _seed(config_path, template_path, repo_root)

    config = None
    loader = None
    if config_path.exists():
        loader = ConfigLoader(config_path)
        try:
            config = loader.load()
        except Exception as e:
            print(f"Error loading config: {e}", file=sys.stderr)
            sys.exit(1)

    # discovery_ignore ALWAYS applies (from config). If the target config doesn't
    # exist yet — e.g. the --list step that runs before --select seeds it — read
    # the prefixes from the template so --list and --select stay consistent.
    ignore_source = config
    if ignore_source is None and template_path.exists():
        try:
            ignore_source = ConfigLoader(template_path).load()
        except Exception:
            ignore_source = None
    base_ignore = list(ignore_source.discovery_ignore) if ignore_source else []
    ignore_prefixes = list(dict.fromkeys(base_ignore + list(args.ignore)))

    # ---- Discover ALL root folders --------------------------------------
    root_dirs = []
    for item in sorted(projects_root.iterdir()):
        if not item.is_dir():
            continue
        if item.name.startswith("."):
            continue
        if ignore_prefixes and any(item.name.startswith(p) for p in ignore_prefixes):
            continue
        root_dirs.append(item)

    if not root_dirs:
        print(f"No root folders found under {projects_root}")
        return

    # Print the numbered list for --list and for the interactive prompt, but
    # skip it on scripted --select/--all runs (the caller already listed it).
    if args.list_only or (args.select is None and not args.all):
        print(f"\nRoot folders under {projects_root}:\n")
        for i, d in enumerate(root_dirs, 1):
            marker = "git" if (d / ".git").exists() else "no-git"
            print(f"  [{i}] {d.name}  ({marker})")
        print()

    # --list: print the numbered list and stop (host-side selection flows use
    # this, then re-invoke with --select).
    if args.list_only:
        return

    # ---- Resolve selection ----------------------------------------------
    selection = _resolve_selection(root_dirs, args)
    if not selection:
        print("No folders selected. Nothing to do.")
        return

    # Keep curated (non auto-discovered) projects; drop prior auto-discovered
    # entries so the config reflects the current selection.
    def is_auto(p):
        return p.description.startswith("Auto-discovered")

    kept_paths = {_safe_resolve(p.base_path) for p in config.projects if not is_auto(p)}

    # The scan runs before the config lock is taken: it can take long.
    found = []
    for d in selection:
        if _safe_resolve(str(d)) in kept_paths:
            print(f"  [skip] {d.name} (already configured as a curated project)")
            continue
        sources = build_source_patterns(d, config)
        if not sources:
            print(f"  [skip] {d.name} (no code or doc files found)")
            continue
        found.append(ProjectConfig(
            name=d.name,
            description=f"Auto-discovered: {d.name}",
            base_path=str(d).replace("\\", "/"),
            sources=sources,
        ))
        print(f"  [added] {d.name} ({len(sources)} patterns)")

    added = []

    def replace_auto_discovered(fresh):
        # Read again under the lock: another process may have changed it.
        kept = [p for p in fresh.projects if not is_auto(p)]
        paths = {_safe_resolve(p.base_path) for p in kept}
        added[:] = [p for p in found if _safe_resolve(p.base_path) not in paths]
        fresh.projects = kept + added

    loader.update(replace_auto_discovered)
    print(f"\nSaved {len(added)} selected project(s) to {config_path.as_posix()}")


def _resolve_selection(root_dirs, args):
    """Return the subset of root_dirs to index based on flags / prompt / TTY."""
    n = len(root_dirs)

    def parse_choice(choice):
        choice = choice.strip().lower()
        if choice in ("", "none"):
            return []
        if choice == "all":
            return list(root_dirs)
        selected = []
        for tok in choice.split(","):
            tok = tok.strip()
            if not tok:
                continue
            if not tok.isdigit() or not (1 <= int(tok) <= n):
                print(f"  Invalid selection: '{tok}' (must be 1-{n}, 'all', or 'none')")
                return None
            selected.append(root_dirs[int(tok) - 1])
        return selected

    if args.all:
        return list(root_dirs)
    if args.select is not None:
        result = parse_choice(args.select)
        return result or []

    if not sys.stdin.isatty():
        print("[non-interactive] No TTY detected — selecting ALL folders.")
        print("                  Use --select \"1,3\" or --all to choose explicitly.")
        return list(root_dirs)

    print("Select folders to index (comma-separated numbers, 'all', or 'none'):")
    while True:
        try:
            result = parse_choice(input("> "))
        except (EOFError, KeyboardInterrupt):
            print("\nSelection cancelled.")
            return []
        if result is not None:
            return result


def _safe_resolve(p) -> str:
    try:
        return str(Path(p).resolve())
    except Exception:
        return str(p)
