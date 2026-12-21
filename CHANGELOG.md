# Changelog

All notable changes to `pow-rag-mcp` are listed here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the project uses
[Semantic Versioning](https://semver.org/). Versions up to 1.2.1 have no entries here: see the
git tags and history.

## [Unreleased]

Changes since 1.2.1 (2026-08-13).

### Added

- Structured observability. Every MCP tool call, embedding failure and log-epoch backfill is
  written as one JSON line to stderr and appended to
  `<storage.path>/observability/events.jsonl` (override the path with
  `RAG_OBSERVABILITY_LOG_PATH`). Each tool call records its parameters, duration, result count
  and an `ok` or `error` outcome. See `rag-mcp docs observability`.
- A search that skips a failing collection records it: one `search_degraded` event per failure
  (stage, collection, reason) and `degraded: true` on the `tool_call` of the answer, counted in
  `degraded_calls`. The answer text does not change.
- An exception that escapes an MCP tool is logged as a `tool_call` event with `error_type` and
  level `ERROR`, counted in `unhandled_calls`, and its traceback is printed to stderr.
- `RAG_OBSERVABILITY_STDERR=0` turns off the JSON events and the observability warnings on
  stderr. The event file and `get_metrics` keep working. Use it with MCP clients that do not read
  the server's stderr, where a full pipe blocks tool calls.
- `get_metrics` MCP tool: live counters of the running server (tool calls, errors,
  zero-result calls, embedding failures, backfills).
- `rag-mcp get_metrics` command: the same report built from the event file, with `--json` and
  `--file PATH`. It works without a running server.
- `rag-mcp index --list-projects`: lists indexed projects and their chunk counts without
  loading the embedding model.
- Search results for `.md`, `.txt` and `.rst` files show a `Section:` line with the heading
  path of the chunk, for example `Section: Install > Quick Start`.
- `rag-mcp index --add-project` falls back to the configured `index_extensions` when
  auto-detection finds no source patterns.
- `setup-docker.bat --no-cache` builds the image without the Docker build cache.

### Changed

- Default models for new configs and for the Docker image: embedding `BAAI/bge-small-en-v1.5`
  is now `BAAI/bge-m3`, and reranker `cross-encoder/ms-marco-MiniLM-L-6-v2` is now
  `BAAI/bge-reranker-v2-m3`. Existing `config.yaml` files keep their models. See the upgrade
  notes for Docker.
- New configs set `embedding.query_instruction: ""`, so searches no longer prepend the BGE
  prefix "Represent this sentence for searching relevant passages: " (BAAI/bge-m3 does not need
  it). Docker and repo-checkout configs already did this. Existing `config.yaml` files keep
  their value.
- New Docker and repo-checkout configs no longer index `.bat`, `.sh` and `.yaml` files by
  default, which matches pip installs and the defaults listed in the README. Add them under
  `index_extensions` if you need them.
- Reranker scores are mapped to the 0 to 1 range with a sigmoid. They used to be raw model
  logits.
- Tool calls are logged on stderr as JSON lines instead of the free-text
  `[tool] name(params) -> N results in Xms` lines. Anything that parsed those lines must read
  the JSON fields instead.
- The chunker never splits a fenced code block that fits in `chunk_size`, and keeps Markdown
  (`#`) and underlined (RST and plain-text) headings with their section.
- `sentence-transformers` is capped below 6. Version 6.0 is a new major release and has not been
  tested with this project.

### Fixed

- `search_logs` ignored `time_range_start` and `time_range_end`. The filters now work, and logs
  indexed by older versions are upgraded in place on the first time-filtered search, with no
  re-index. An invalid time value, or a start after the end, returns an error instead of an
  empty result.
- `search_logs` returns an error with the cause when the search fails in every collection,
  instead of an empty result.
- Re-indexing a changed file deleted its old chunks before the new ones were embedded, so a
  failed embedding left the file with no chunks. The old chunks are now replaced only after the
  new ones are embedded. A file that fails is reported on stderr and the run continues with the
  next file.
- `docker-compose.yml`: an invalid volume name in the `server` service made every
  `docker compose` command fail.

### Upgrade notes

- **Docker volumes created by 1.2.1.** The image now contains only `BAAI/bge-m3` and
  `BAAI/bge-reranker-v2-m3` and runs offline (`HF_HUB_OFFLINE=1`), so it cannot load the models
  that a 1.2.1 `config.yaml` names. Change `embedding.model` and `reranker.model` in the
  volume's `config.yaml` to the new models, then re-index with `rag-mcp index --reset`. The old
  vectors (384 dimensions) cannot be searched with the new model (1024 dimensions).
- **Chunking.** Unchanged files are skipped on re-index, so the chunking changes and the
  `Section:` lines apply to a file when it changes, or to everything after
  `rag-mcp index --reset`.
