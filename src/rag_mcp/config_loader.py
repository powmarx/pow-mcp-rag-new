"""
Configuration loader for the RAG MCP Server.

Reads and validates config.yaml, providing typed dataclasses for all settings.
Shared between the indexer CLI and the MCP server.
"""

from __future__ import annotations

import re
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

import yaml

from rag_mcp.config_lock import config_lock, file_stamp, write_atomic
from rag_mcp.model_defaults import RECOMMENDED_EMBEDDING_MODEL, RECOMMENDED_RERANKER_MODEL
from rag_mcp.log.parsing.config_models import (
    LogPatternConfig,
    LogSettings,
)

# Directories skipped during discovery and indexing. Overridable via the
# top-level `excluded_dirs` key in config.yaml.
DEFAULT_EXCLUDED_DIRS = [
    "node_modules", "venv", ".venv", "bin", "obj",
    "build", "dist", "__pycache__", ".vs", ".git",
]


@dataclass
class SourcePattern:
    """A file pattern to index within a project."""

    pattern: str
    type: str  # "header", "source", "documentation", "config", "log"
    description: str = ""
    log_patterns: list[LogPatternConfig] = field(default_factory=list)


@dataclass
class IndexExtension:
    """A file extension that discovery turns into a recursive source pattern."""

    ext: str  # e.g. ".cpp" (leading dot, lowercase)
    type: str  # "source", "header", "documentation"
    description: str = ""


# Default file types discovery indexes: code (C/C++, Python, React/JS/TS, C#,
# Go, Kotlin) and docs/specs (Markdown, PDF, text). Overridable via the
# top-level `index_extensions` key in config.yaml. Order is preserved.
DEFAULT_INDEX_EXTENSIONS = [
    IndexExtension(".c", "source", "C sources"),
    IndexExtension(".h", "header", "C/C++ headers"),
    IndexExtension(".cpp", "source", "C++ sources"),
    IndexExtension(".cc", "source", "C++ sources"),
    IndexExtension(".cxx", "source", "C++ sources"),
    IndexExtension(".hpp", "header", "C++ headers"),
    IndexExtension(".hh", "header", "C++ headers"),
    IndexExtension(".hxx", "header", "C++ headers"),
    IndexExtension(".py", "source", "Python sources"),
    IndexExtension(".cs", "source", "C# sources"),
    IndexExtension(".go", "source", "Go sources"),
    IndexExtension(".kt", "source", "Kotlin sources"),
    IndexExtension(".kts", "source", "Kotlin scripts"),
    IndexExtension(".js", "source", "JavaScript sources"),
    IndexExtension(".jsx", "source", "React JSX sources"),
    IndexExtension(".ts", "source", "TypeScript sources"),
    IndexExtension(".tsx", "source", "React TSX sources"),
    IndexExtension(".md", "documentation", "Markdown docs/specs"),
    IndexExtension(".pdf", "documentation", "PDF docs/specs"),
    IndexExtension(".txt", "documentation", "Text docs/specs"),
]


@dataclass
class ProjectConfig:
    """Configuration for a single project to index."""

    name: str
    description: str
    base_path: str  # Resolved absolute path
    sources: list[SourcePattern] = field(default_factory=list)
    log_settings: LogSettings | None = None
    auto_reindex: bool = True  # If False, skip this project during background reindex
    # If True, the RAG MCP server does not search or list the project. Its
    # config and its index are kept (see project_state).
    removed: bool = False


@dataclass
class ChunkingConfig:
    """Text chunking configuration."""

    chunk_size: int = 1000
    chunk_overlap: int = 200
    separators: list[str] = field(
        default_factory=lambda: ["\n## ", "\n### ", "\n\n", "\n"]
    )


@dataclass
class StorageConfig:
    """ChromaDB storage configuration."""

    path: str = "./data"
    collection_prefix: str = "rag"
    mode: str = "local"  # "local" or "remote" (Phase 2)
    url: str = ""  # Remote ChromaDB URL (Phase 2)
    # The value read from config.yaml, set by paths.apply_storage_path when it
    # replaces ``path`` with the resolved directory. save() writes it back.
    configured_path: str | None = field(default=None, compare=False, repr=False)


class ConfigValueError(ValueError):
    """A configuration value that is rejected. Names the key and what was
    wrong. A ``ValueError``, like the other config errors of this loader."""


MAX_QUERY_INSTRUCTION_CHARS = 512
MAX_MODEL_ID_CHARS = 200


@dataclass
class EmbeddingConfig:
    """Embedding model configuration."""

    # Required in config.yaml: no value is filled in when the key is missing
    # (spec docker-deploy-hardening R19.2). model_defaults.py holds the
    # recommended id that the templates write.
    model: str
    # Prefix prepended to queries only (documents are not prefixed). None
    # means the key is absent or null in config.yaml: EmbeddingGenerator then
    # takes the prompt table value for the model id (model_prompts.py). A
    # string, including "", is used as written (spec docker-deploy-hardening
    # Requirement 13).
    query_instruction: str | None = None


@dataclass
class RerankerConfig:
    """Cross-encoder reranking configuration.

    When enabled, search_docs over-fetches `top_k * overfetch_factor` candidates
    from ChromaDB's bi-encoder vector search, then reorders them using a
    cross-encoder model before truncating to top_k. This is a second-stage
    reranking pass — it requires no reindex since it operates on already
    retrieved candidates.
    """

    enabled: bool = True
    # None when config.yaml names no reranker model. The reranker is then not
    # used, and the server warns at startup (reranker_not_configured_warning).
    # No model id is filled in (spec R19.2).
    model: str | None = None
    overfetch_factor: int = 4

    @property
    def active(self) -> bool:
        """Enabled and naming a model: the server builds a reranker."""
        return bool(self.enabled) and self.model is not None


PROJECT_ACTIVE = "active"
PROJECT_REMOVED = "removed"
PROJECT_NOT_CONFIGURED = "not_configured"


def project_state(config: "AppConfig", name: str) -> str:
    """The state of a project name, which decides what the RAG MCP server does
    with it. Only an active project is searched and listed. Removing a project
    never deletes its index: clear_project_index does.

    * ``active``: in config.yaml, not removed
    * ``removed``: in config.yaml with ``removed: true`` (config kept)
    * ``not_configured``: not in config.yaml (an index may still exist)
    """
    for project in config.projects:
        if project.name == name:
            return PROJECT_REMOVED if project.removed else PROJECT_ACTIVE
    return PROJECT_NOT_CONFIGURED


# ---------------------------------------------------------------------------
# Changes for ConfigLoader.update: each one changes the config read from disk
# in place, and changes nothing when the project is gone.
# ---------------------------------------------------------------------------


def find_project(config: "AppConfig", name: str) -> "ProjectConfig | None":
    return next((p for p in config.projects if p.name == name), None)


def set_project_removed(name: str, removed: bool) -> Callable[["AppConfig"], None]:
    def change(config: "AppConfig") -> None:
        project = find_project(config, name)
        if project is not None:
            project.removed = removed
    return change


def put_project(new_project: "ProjectConfig") -> Callable[["AppConfig"], None]:
    """Add the project, or replace the entry with the same name."""
    def change(config: "AppConfig") -> None:
        config.projects = [p for p in config.projects if p.name != new_project.name]
        config.projects.append(new_project)
    return change


def drop_project(name: str) -> Callable[["AppConfig"], None]:
    def change(config: "AppConfig") -> None:
        config.projects = [p for p in config.projects if p.name != name]
    return change


def append_source(project_name: str, source: "SourcePattern") -> Callable[["AppConfig"], None]:
    """Add the source pattern unless the project already has it."""
    def change(config: "AppConfig") -> None:
        project = find_project(config, project_name)
        if project is not None and source.pattern not in {s.pattern for s in project.sources}:
            project.sources.append(source)
    return change


def restart_reason(current: "AppConfig", fresh: "AppConfig") -> str | None:
    """The sections of config.yaml that changed and that a running server
    applies only after a restart (the models and the storage), or None."""
    changed = []
    if (current.embedding.model, current.embedding.query_instruction) != (
        fresh.embedding.model, fresh.embedding.query_instruction
    ):
        changed.append("embedding")
    if (current.reranker.enabled, current.reranker.model) != (
        fresh.reranker.enabled, fresh.reranker.model
    ):
        changed.append("reranker")
    current_path = (
        current.storage.configured_path
        if current.storage.configured_path is not None
        else current.storage.path
    )
    if (current_path, current.storage.collection_prefix, current.storage.mode, current.storage.url) != (
        fresh.storage.path, fresh.storage.collection_prefix, fresh.storage.mode, fresh.storage.url
    ):
        changed.append("storage")
    return ", ".join(changed) or None


def reranker_not_configured_warning(config: "AppConfig", config_path: str | Path) -> str | None:
    """The startup warning when the reranker is enabled but names no model,
    else None. Search then keeps the vector-search order."""
    if not config.reranker.enabled or config.reranker.model is not None:
        return None
    return (
        f"reranker.model is not set in {Path(config_path).as_posix()}, so search results are not "
        f"reranked. Add the reranker model, for example:  reranker: {{model: {RECOMMENDED_RERANKER_MODEL}}}, "
        f"or set reranker.enabled: false to turn this warning off."
    )


@dataclass
class AppConfig:
    """Top-level application configuration."""

    embedding: EmbeddingConfig
    storage: StorageConfig
    chunking: ChunkingConfig
    projects: list[ProjectConfig]
    reranker: RerankerConfig = field(default_factory=RerankerConfig)
    discovery_ignore: list[str] = field(default_factory=list)
    excluded_dirs: list[str] = field(default_factory=lambda: list(DEFAULT_EXCLUDED_DIRS))
    index_extensions: list[IndexExtension] = field(
        default_factory=lambda: list(DEFAULT_INDEX_EXTENSIONS)
    )


class ConfigLoader:
    """Loads and validates config.yaml."""

    def __init__(self, config_path: Path):
        self.config_path = config_path
        # config_lock.file_stamp of the file as this loader last read or
        # wrote it. ToolContext.refresh_config compares it with the file.
        self.loaded_stamp: tuple[int, int, int] | None = None
        # Keeps the threads of one process apart: update, save and
        # ToolContext.refresh_config (config_lock keeps processes apart).
        self.mutex = threading.RLock()

    @staticmethod
    def _validate_regex(pattern: str, context: str) -> None:
        """Validate that a regex string is compilable by Python's re module.

        Args:
            pattern: The regex string to validate.
            context: A descriptive string identifying the entry (for error messages).

        Raises:
            ValueError: If the regex cannot be compiled.
        """
        try:
            re.compile(pattern)
        except re.error as e:
            raise ValueError(
                f"Invalid regex in {context}: {e}. Pattern: '{pattern}'"
            ) from e

    def load(self) -> AppConfig:
        """Load config from YAML file."""
        if not self.config_path.exists():
            raise FileNotFoundError(f"Config file not found: {self.config_path}")

        # The stamp is taken before the read: a write in between changes the
        # file again, and the next refresh reads it once more.
        stamp = file_stamp(self.config_path)
        with open(self.config_path, "r", encoding="utf-8") as f:
            raw = yaml.safe_load(f)

        if not raw:
            raise ValueError(f"Config file is empty: {self.config_path}")

        config = self._parse_config(raw)
        self.loaded_stamp = stamp
        return config

    def save(self, config: AppConfig) -> None:
        """Write the whole config to config.yaml, atomically and under the
        config lock. A config read some time ago overwrites the changes other
        processes made since: to change some entries, use ``update``."""
        with self.mutex, config_lock(self.config_path):
            self._write(config)

    def update(self, change: Callable[[AppConfig], None], into: AppConfig | None = None) -> AppConfig:
        """Read config.yaml, apply ``change`` and write the result, under the
        config lock, so the changes another rag-mcp process made since this
        one read the file are kept (config_lock). ``change`` edits the
        AppConfig it gets in place (``put_project``, ``append_source`` and the
        other changes above). The file is not written when nothing changed.

        ``into`` is the config this process works with: its project list is
        replaced by the new one. The other sections of ``into`` are kept, as
        a running server applies a change of model or storage only after a
        restart. Returns the config as read and changed.
        """
        with self.mutex, config_lock(self.config_path):
            fresh = self.load()
            before = self._serialize_config(fresh)
            change(fresh)
            if self._serialize_config(fresh) != before:
                self._write(fresh)
            # Inside the lock, so two threads set the lists in the order of
            # their writes.
            if into is not None:
                into.projects = fresh.projects
        return fresh

    def _write(self, config: AppConfig) -> None:
        data = self._serialize_config(config)
        text = yaml.dump(data, default_flow_style=False, sort_keys=False, allow_unicode=True)
        write_atomic(self.config_path, text)
        self.loaded_stamp = file_stamp(self.config_path)

    def expand_path(self, path: str) -> str:
        """Expand ~ and ${VAR_NAME} environment variables in paths. Returns resolved absolute path."""
        import os
        import re

        # Expand ${VAR_NAME} syntax
        def _replace_env(match):
            var_name = match.group(1)
            value = os.environ.get(var_name)
            if value is None:
                print(
                    f"  [warning] Environment variable not set: ${{{var_name}}}",
                    file=__import__("sys").stderr,
                )
                return match.group(0)  # Leave unexpanded
            return value

        expanded = re.sub(r"\$\{([^}]+)\}", _replace_env, path)

        # Expand ~ for home directory
        expanded_path = Path(expanded).expanduser()
        return str(expanded_path.resolve())

    def _parse_model_id(self, section_raw: dict[str, Any], section: str, required: bool) -> str | None:
        """The model id as written. An absent or null key or section is an
        error when ``required`` (the embedding model) and None otherwise (the
        reranker), and no id is filled in (R19.2). An empty value, one with
        whitespace or one over 200 characters is rejected (R19.8)."""
        value = section_raw.get("model")
        key = f"{section}.model"
        if value is None:
            if not required:
                return None
            raise ConfigValueError(
                f"embedding.model is not set in {self._shown_path()}. Add the embedding model, "
                f"for example:  embedding: {{model: {RECOMMENDED_EMBEDDING_MODEL}}}"
            )
        if not isinstance(value, str):
            raise ConfigValueError(f"{key} must be a string, got {type(value).__name__}: {value!r}")
        if not value or len(value) > MAX_MODEL_ID_CHARS or any(ch.isspace() for ch in value):
            raise ConfigValueError(
                f"{key} must be a model id of 1 to {MAX_MODEL_ID_CHARS} characters with no "
                f"whitespace, got {value!r}"
            )
        return value

    @staticmethod
    def _parse_query_instruction(embedding_raw: dict[str, Any]) -> str | None:
        """None for an absent or null key, the string verbatim otherwise
        (R13.1, R13.2). A non-string, or a string over 512 characters, is
        rejected (R13.5)."""
        value = embedding_raw.get("query_instruction")
        if value is None:
            return None
        if not isinstance(value, str):
            raise ConfigValueError(
                f"embedding.query_instruction must be a string, got {type(value).__name__}: {value!r}"
            )
        if len(value) > MAX_QUERY_INSTRUCTION_CHARS:
            raise ConfigValueError(
                f"embedding.query_instruction must be at most {MAX_QUERY_INSTRUCTION_CHARS} "
                f"characters, got {len(value)}"
            )
        return value

    def _shown_path(self) -> str:
        return Path(self.config_path).as_posix()

    def _parse_config(self, raw: dict[str, Any]) -> AppConfig:
        """Parse raw YAML dict into typed AppConfig."""
        # Embedding config
        embedding_raw = raw.get("embedding") or {}
        embedding = EmbeddingConfig(
            model=self._parse_model_id(embedding_raw, "embedding", required=True),
            query_instruction=self._parse_query_instruction(embedding_raw),
        )

        # Storage config
        storage_raw = raw.get("storage", {})
        storage = StorageConfig(
            path=storage_raw.get("path", StorageConfig.path),
            collection_prefix=storage_raw.get(
                "collection_prefix", StorageConfig.collection_prefix
            ),
            mode=storage_raw.get("mode", StorageConfig.mode),
            url=storage_raw.get("url", StorageConfig.url),
        )

        # Chunking config
        chunking_raw = raw.get("chunking", {})
        chunking = ChunkingConfig(
            chunk_size=chunking_raw.get("chunk_size", ChunkingConfig.chunk_size),
            chunk_overlap=chunking_raw.get("chunk_overlap", ChunkingConfig.chunk_overlap),
            separators=chunking_raw.get("separators", None)
            or ChunkingConfig().separators,
        )

        # Reranker config
        reranker_raw = raw.get("reranker") or {}
        reranker = RerankerConfig(
            enabled=reranker_raw.get("enabled", RerankerConfig.enabled),
            model=self._parse_model_id(reranker_raw, "reranker", required=False),
            overfetch_factor=reranker_raw.get("overfetch_factor", RerankerConfig.overfetch_factor),
        )

        # Projects
        projects_raw = raw.get("projects") or []
        projects = []
        for proj in projects_raw:
            sources = []
            for src_idx, src in enumerate(proj.get("sources") or []):
                log_patterns = []
                log_pattern_names: set[str] = set()
                raw_log_patterns = src.get("log_patterns") or []

                # Validate max 50 log_patterns per source
                if len(raw_log_patterns) > 50:
                    raise ValueError(
                        f"Project '{proj.get('name', '')}' source index {src_idx}: "
                        f"log_patterns list exceeds maximum of 50 entries "
                        f"(got {len(raw_log_patterns)})"
                    )

                for lp_idx, lp in enumerate(raw_log_patterns):
                    lp_name = lp.get("name", "")
                    lp_regex = lp.get("regex", "")

                    # Validate duplicate name within same source
                    if lp_name in log_pattern_names:
                        raise ValueError(
                            f"Project '{proj.get('name', '')}' source index {src_idx}: "
                            f"duplicate log_patterns name '{lp_name}' at index {lp_idx}"
                        )
                    log_pattern_names.add(lp_name)

                    # Validate regex compilability
                    self._validate_regex(
                        lp_regex,
                        f"project '{proj.get('name', '')}' source index {src_idx} "
                        f"log_patterns[{lp_idx}] (name='{lp_name}')"
                    )

                    log_patterns.append(
                        LogPatternConfig(
                            name=lp_name,
                            regex=lp_regex,
                            event_type=lp.get("event_type", "unknown"),
                            priority=lp.get("priority", 500),
                        )
                    )
                sources.append(
                    SourcePattern(
                        pattern=src.get("pattern", ""),
                        type=src.get("type", "source"),
                        description=src.get("description", ""),
                        log_patterns=log_patterns,
                    )
                )

            # Parse log_settings at project level
            log_settings = None
            log_settings_raw = proj.get("log_settings")
            if log_settings_raw:
                log_settings = self._parse_log_settings(log_settings_raw)

            projects.append(
                ProjectConfig(
                    name=proj.get("name", ""),
                    description=proj.get("description", ""),
                    base_path=self.expand_path(proj.get("base_path", ".")),
                    sources=sources,
                    log_settings=log_settings,
                    auto_reindex=proj.get("auto_reindex", True),
                    removed=proj.get("removed", False),
                )
            )

        # Index extensions (discovery file-type list)
        raw_exts = raw.get("index_extensions")
        if raw_exts:
            index_extensions = []
            for e in raw_exts:
                ext = str(e.get("ext", "")).strip().lower()
                if ext and not ext.startswith("."):
                    ext = "." + ext
                if not ext:
                    continue
                index_extensions.append(
                    IndexExtension(
                        ext=ext,
                        type=e.get("type", "source"),
                        description=e.get("description", ""),
                    )
                )
        else:
            index_extensions = list(DEFAULT_INDEX_EXTENSIONS)

        return AppConfig(
            embedding=embedding,
            storage=storage,
            chunking=chunking,
            projects=projects,
            reranker=reranker,
            discovery_ignore=raw.get("discovery_ignore") or [],
            excluded_dirs=raw.get("excluded_dirs") or list(DEFAULT_EXCLUDED_DIRS),
            index_extensions=index_extensions,
        )

    def _parse_log_settings(self, raw: dict[str, Any]) -> LogSettings:
        """Parse log_settings from raw YAML dict."""
        from rag_mcp.log.parsing.config_models import (
            ContentTransformConfig,
            GroupingRuleConfig,
            LineFilterConfig,
        )

        line_filters = []
        for lf_idx, lf in enumerate(raw.get("line_filters", [])):
            lf_match = lf.get("match", "")
            lf_name = lf.get("name", "")

            # Validate regex compilability for line_filters[].match
            self._validate_regex(
                lf_match,
                f"log_settings.line_filters[{lf_idx}] (name='{lf_name}')"
            )

            line_filters.append(
                LineFilterConfig(
                    name=lf_name,
                    action=lf.get("action", "include"),
                    match=lf_match,
                    priority=lf.get("priority", 500),
                )
            )

        content_transforms = []
        for ct_idx, ct in enumerate(raw.get("content_transforms", [])):
            ct_match = ct.get("match", "")
            ct_name = ct.get("name", "")

            # Validate regex compilability for content_transforms[].match
            self._validate_regex(
                ct_match,
                f"log_settings.content_transforms[{ct_idx}] (name='{ct_name}')"
            )

            content_transforms.append(
                ContentTransformConfig(
                    name=ct_name,
                    match=ct_match,
                    action=ct.get("action", "extract"),
                    priority=ct.get("priority", 500),
                    fields=ct.get("fields"),
                    replacement=ct.get("replacement"),
                    max_length=ct.get("max_length"),
                    annotation_template=ct.get("annotation_template"),
                )
            )

        grouping_rules = []
        for gr_idx, gr in enumerate(raw.get("grouping_rules", [])):
            gr_name = gr.get("name", "")
            gr_start_pattern = gr.get("start_pattern", "")
            gr_continuation_patterns = gr.get("continuation_patterns", [])

            # Validate regex compilability for grouping_rules[].start_pattern
            self._validate_regex(
                gr_start_pattern,
                f"log_settings.grouping_rules[{gr_idx}] (name='{gr_name}') start_pattern"
            )

            # Validate regex compilability for each continuation_patterns[] entry
            for cp_idx, cp in enumerate(gr_continuation_patterns):
                self._validate_regex(
                    cp,
                    f"log_settings.grouping_rules[{gr_idx}] (name='{gr_name}') "
                    f"continuation_patterns[{cp_idx}]"
                )

            grouping_rules.append(
                GroupingRuleConfig(
                    name=gr_name,
                    start_pattern=gr_start_pattern,
                    continuation_patterns=gr_continuation_patterns,
                    time_window_ms=gr.get("time_window_ms"),
                )
            )

        return LogSettings(
            group_time_window_ms=raw.get("group_time_window_ms", 500),
            max_continuation_lines=raw.get("max_continuation_lines", 500),
            max_group_lines=raw.get("max_group_lines", 500),
            dedup_threshold=raw.get("dedup_threshold", 3),
            severity_mapping=raw.get("severity_mapping", {}),
            severity_types=raw.get("severity_types", []),
            line_filters=line_filters,
            content_transforms=content_transforms,
            grouping_rules=grouping_rules,
            default_filter_action=raw.get("default_filter_action", "include"),
        )

    def _serialize_config(self, config: AppConfig) -> dict[str, Any]:
        """Serialize AppConfig back to a dict for YAML output."""
        projects_data = []
        for proj in config.projects:
            sources_data = []
            for src in proj.sources:
                source_entry: dict[str, Any] = {
                    "pattern": src.pattern,
                    "type": src.type,
                }
                if src.description:
                    source_entry["description"] = src.description
                if src.log_patterns:
                    source_entry["log_patterns"] = [
                        {
                            "name": lp.name,
                            "regex": lp.regex,
                            "event_type": lp.event_type,
                            "priority": lp.priority,
                        }
                        for lp in src.log_patterns
                    ]
                sources_data.append(source_entry)

            proj_data: dict[str, Any] = {
                "name": proj.name,
                "description": proj.description,
                "base_path": proj.base_path,
                "sources": sources_data,
            }

            if not proj.auto_reindex:
                proj_data["auto_reindex"] = False

            if proj.removed:
                proj_data["removed"] = True

            if proj.log_settings:
                proj_data["log_settings"] = self._serialize_log_settings(
                    proj.log_settings
                )

            projects_data.append(proj_data)

        embedding_data: dict[str, Any] = {"model": config.embedding.model}
        # An absent key stays absent, so a saved config.yaml keeps following
        # the prompt table (R13.14). A present value is written as loaded.
        if config.embedding.query_instruction is not None:
            embedding_data["query_instruction"] = config.embedding.query_instruction
        return {
            "embedding": embedding_data,
            "reranker": {
                "enabled": config.reranker.enabled,
                **({"model": config.reranker.model} if config.reranker.model is not None else {}),
                "overfetch_factor": config.reranker.overfetch_factor,
            },
            "storage": {
                "path": (
                    config.storage.configured_path
                    if config.storage.configured_path is not None
                    else config.storage.path
                ),
                "collection_prefix": config.storage.collection_prefix,
                "mode": config.storage.mode,
                "url": config.storage.url,
            },
            "chunking": {
                "chunk_size": config.chunking.chunk_size,
                "chunk_overlap": config.chunking.chunk_overlap,
                "separators": config.chunking.separators,
            },
            "discovery_ignore": config.discovery_ignore,
            "excluded_dirs": config.excluded_dirs,
            "index_extensions": [
                {"ext": ie.ext, "type": ie.type, "description": ie.description}
                for ie in config.index_extensions
            ],
            "projects": projects_data,
        }

    def _serialize_log_settings(self, settings: LogSettings) -> dict[str, Any]:
        """Serialize LogSettings to a dict for YAML output."""
        data: dict[str, Any] = {
            "group_time_window_ms": settings.group_time_window_ms,
            "max_continuation_lines": settings.max_continuation_lines,
            "max_group_lines": settings.max_group_lines,
            "dedup_threshold": settings.dedup_threshold,
            "default_filter_action": settings.default_filter_action,
        }
        if settings.severity_mapping:
            data["severity_mapping"] = settings.severity_mapping
        if settings.severity_types:
            data["severity_types"] = settings.severity_types
        if settings.line_filters:
            data["line_filters"] = [
                {
                    "name": lf.name,
                    "action": lf.action,
                    "match": lf.match,
                    "priority": lf.priority,
                }
                for lf in settings.line_filters
            ]
        if settings.content_transforms:
            data["content_transforms"] = []
            for ct in settings.content_transforms:
                ct_data: dict[str, Any] = {
                    "name": ct.name,
                    "match": ct.match,
                    "action": ct.action,
                    "priority": ct.priority,
                }
                if ct.fields is not None:
                    ct_data["fields"] = ct.fields
                if ct.replacement is not None:
                    ct_data["replacement"] = ct.replacement
                if ct.max_length is not None:
                    ct_data["max_length"] = ct.max_length
                if ct.annotation_template is not None:
                    ct_data["annotation_template"] = ct.annotation_template
                data["content_transforms"].append(ct_data)
        if settings.grouping_rules:
            data["grouping_rules"] = [
                {
                    "name": gr.name,
                    "start_pattern": gr.start_pattern,
                    "continuation_patterns": gr.continuation_patterns,
                    **({"time_window_ms": gr.time_window_ms} if gr.time_window_ms is not None else {}),
                }
                for gr in settings.grouping_rules
            ]
        return data
