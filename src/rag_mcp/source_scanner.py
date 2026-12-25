"""
Shared source-pattern scanner.

Given a project root folder and the app config, produce the list of recursive
source patterns to index — one ``**/*.ext`` per configured file type that
actually exists under the folder. Used by rag-mcp discover, the add_project
MCP tool and rag-mcp index --add-project, so they give the same patterns.

Also the type of one file (file_type_for), used for the patterns with
``type: auto`` and by add_file, add_folder and add_pattern.
"""

import os
from pathlib import Path

from rag_mcp.config_loader import AppConfig, SourcePattern

# The type of a source pattern whose files get the type of their extension
# (file_type_for), for add_folder and add_pattern.
AUTO_TYPE = "auto"

# Types for extensions that index_extensions does not list. index_extensions
# wins for the extensions it lists.
EXTRA_FILE_TYPES = {
    ".h": "header", ".hpp": "header",
    ".c": "source", ".cpp": "source", ".cc": "source",
    ".py": "source", ".go": "source", ".cs": "source",
    ".ts": "source", ".js": "source",
    ".md": "documentation", ".txt": "documentation", ".pdf": "documentation",
    ".ini": "config", ".json": "config", ".yaml": "config", ".yml": "config",
}


def file_type_for(path: str | Path, config: AppConfig) -> str:
    """The type of one file from its extension: the configured
    index_extensions first, then EXTRA_FILE_TYPES, else ``source``. Never
    ``log``: log files are indexed by their own patterns."""
    ext = Path(path).suffix.lower()
    for ie in config.index_extensions:
        if ie.ext == ext:
            return ie.type
    return EXTRA_FILE_TYPES.get(ext, "source")


def build_index_extension_patterns(config: AppConfig) -> list[SourcePattern]:
    """
    Build one recursive ``**/*.ext`` source pattern per configured index extension.
    """
    return [
        SourcePattern(
            pattern=f"**/*{ie.ext}",
            type=ie.type,
            description=ie.description,
        )
        for ie in config.index_extensions
    ]


def build_source_patterns(root: Path, config: AppConfig) -> list[SourcePattern]:
    """
    Walk ``root`` and return recursive source patterns for the configured file
    types (config.index_extensions) that exist under it. Directories in
    config.excluded_dirs are pruned. When PDFs are present, the ``.md`` pattern
    is always included (PDFs are converted to Markdown at index time).
    """
    excluded_dirs = set(config.excluded_dirs)
    ext_meta = {ie.ext: (ie.type, ie.description) for ie in config.index_extensions}
    wanted = set(ext_meta)

    present: set[str] = set()
    for _dirpath, dirnames, filenames in os.walk(root):
        # Prune excluded directories in place so os.walk doesn't descend into them.
        dirnames[:] = [d for d in dirnames if d not in excluded_dirs]
        for fn in filenames:
            ext = os.path.splitext(fn)[1].lower()
            if ext in wanted:
                present.add(ext)
        if len(present) == len(wanted):
            break  # found everything we care about; stop walking

    # PDFs are converted to .md and indexed via the .md pattern, so ensure it's
    # present whenever PDFs exist.
    if ".pdf" in present and ".md" in wanted:
        present.add(".md")

    return [
        src
        for ie, src in zip(config.index_extensions, build_index_extension_patterns(config))
        if ie.ext in present
    ]
