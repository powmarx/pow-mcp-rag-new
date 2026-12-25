# Changelog

All notable changes to `pow-rag-mcp` are listed here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the project uses
[Semantic Versioning](https://semver.org/). Versions up to 1.2.1 have no entries here: see the
git tags and history.

## [Unreleased]

## [2.0.0] - 2026-12-25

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
- Events, warnings and tracebacks are written to stderr by a background thread. When the MCP
  client does not read stderr, they are dropped for stderr instead of blocking tool calls, and
  counted in `stderr_dropped_events` of `get_metrics`.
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
- `setup-docker.bat --no-cache` builds the image without the Docker build cache.
- `doc/MODEL_CHANGE.md` (also `rag-mcp docs model-change`) describes how to change the embedding
  model for Docker, pip/uvx and repository installs, and lists what to run for each message about
  a collection built with another model.
- Indexing writes structured events: `index_run` once per project (files matched, processed,
  skipped and failed, chunks, duration, and an outcome of `ok`, `cancelled`, `rejected` or
  `error`), `index_file_failure` once per file that could not be indexed, and `index_prune` once
  per `--prune`. `get_metrics` counts them in a new `indexing` section. The existing stderr lines
  are unchanged.
- Every event carries `run_id` (one random id per process run), `component` (`server` or
  `indexer`) and `version`. `rag-mcp get_metrics` counts processes by `run_id`, so a Docker
  deployment, where every process is PID 1, no longer reports one process for any number of
  restarts. The `get_metrics` tool shows the `run_id` of the running server.
- Each collection records the embedding model that produced its vectors (model id, vector
  dimension and query instruction) in its metadata, under `rag:` keys. New collections get this
  stamp when they are created. A collection indexed by an older version gets it on its next
  index run, when its stored vectors have the dimension of the configured model.
- `--reindex` for `rag-mcp serve` and `python server.py`: re-index the changed files of every
  project in the background after startup.
- `RAG_INDEX_COMMAND`: the start of the indexer command that messages show, for example
  `uvx --from pow-rag-mcp rag-mcp index`. The setup scripts write it into the MCP client entry.
- `doc/TROUBLESHOOTING.md`, "Several MCP clients on one index": the limits of several servers on
  one local index and how to count the running servers.
  `doc/specifications/shared-store/future-options.md` describes the migration to a Chroma server.
- `rag-mcp discover ROOT`: adds the root folders under `ROOT` to `config.yaml` as projects, as
  `setup.bat` and `setup.sh` do in a checkout. It uses `RAG_CONFIG_PATH`, else the per-user config.
- `clear_project_index` also deletes the index of a removed project, and an index whose project is
  no longer in `config.yaml`.

### Changed

- Default models for new configs and for the Docker image: embedding `BAAI/bge-small-en-v1.5`
  is now `BAAI/bge-m3`, and reranker `cross-encoder/ms-marco-MiniLM-L-6-v2` is now
  `BAAI/bge-reranker-v2-m3`. Existing `config.yaml` files keep their models. See the upgrade
  notes for Docker.
- When `embedding.query_instruction` is not set, the query prefix now depends on the embedding
  model: none for `BAAI/bge-m3`, and "Represent this sentence for searching relevant passages: "
  for `BAAI/bge-small-en-v1.5`. Other models get no prefix and a warning at startup. Before, a
  missing key always meant the BGE prefix. A value set in `config.yaml`, including `""`, is still
  used as written. New configs no longer write the key, and saving `config.yaml` (for example
  with `--add-project`) no longer adds it.
- New Docker and repo-checkout configs no longer index `.bat`, `.sh` and `.yaml` files by
  default, which matches pip installs and the defaults listed in the README. Add them under
  `index_extensions` if you need them.
- Reranker scores are mapped to the 0 to 1 range with a sigmoid. They used to be raw model
  logits.
- The image, data volume and MCP server names have one source, `docker/defaults.env`
  (`rag-mcp`, `rag-mcp-data`, `rag-mcp`). `setup-docker.bat` and `setup-docker.sh` read it and
  accept `--image`, `--data-volume` and `--server-name`. `setup-docker.sh` did not accept them
  before. `docker-compose.yml` defaults to the same names and takes `IMAGE_NAME`, `IMAGE_TAG` and
  `DATA_VOLUME` from the environment. Both setup scripts exit with status 1 when a step failed.
- `config.yaml` must name its embedding model. A missing `embedding.model` is now an error that
  names the file and gives an example. Before, the server filled in `BAAI/bge-small-en-v1.5`,
  which is not the model of the config templates or the Docker image. A missing `reranker.model`
  turns the reranker off with a warning at server startup. Before, the server filled in
  `cross-encoder/ms-marco-MiniLM-L-6-v2`. An empty model id, or one with whitespace or over 200
  characters, is rejected.
- Tool-call events cut every text parameter to 500 characters, in `params` and in `message`.
  `query` is still cut to 100. Before, only `query` was cut, so a long path or pattern was
  written in full to stderr and to the event file.
- Tool calls are logged on stderr as JSON lines instead of the free-text
  `[tool] name(params) -> N results in Xms` lines. Anything that parsed those lines must read
  the JSON fields instead.
- The chunker never splits a fenced code block that fits in `chunk_size`, and keeps Markdown
  (`#`) and underlined (RST and plain-text) headings with their section.
- `sentence-transformers` must be at least 5.6.1 and below 6. 5.6.1 is the oldest version checked
  for how the server turns off model-declared prompts, and 6.0 is a new major release that has not
  been tested with this project. `transformers` (`>=4.41.0,<6`) and `torch` (`>=2.0.0,<3`) are now
  declared as direct dependencies.
- The Docker image installs the exact versions pinned in `uv.lock`, with the CPU build of `torch`,
  so two builds of the same commit install the same packages. The build fails when `uv.lock` is
  missing or does not match `pyproject.toml`.
- `requirements.txt` is now generated from `uv.lock` and lists exact versions. `setup.bat` and
  `setup.sh` install it with the PyTorch CPU index added, so they install the CPU build of
  `torch`. Before, they installed the newest versions in range, and on Linux the CUDA build of
  `torch` with its `nvidia-*` packages.
- Search tools report the collections they could not search. When every targeted collection
  fails, the tool answers `Error: <tool> failed for all collections.` with one line per
  collection, instead of `No results found` or `No indexed collections found`. When only some
  fail, the answer is followed by `Collections skipped because the search failed:` and one line
  per collection. This applies to `search_docs`, `search_specs`, `search_code`, `find_function`,
  `search_hex_pattern`, `find_variable`, `search_logs`, `compare_projects` and `list_projects`.
- A ChromaDB failure (locked, corrupt, unreachable) is no longer reported as "Project not found".
  The search tools report it as above. Other tools return the MCP error result, and the failure
  is logged as a `tool_call` with `error_type`. `clear_project_index` reports a failed delete as
  an error, and `rag-mcp index --reset` reports that project, indexes the other projects and
  exits with status 1.
- `search_logs` error lines name the ChromaDB collection (for example `rag_logs`) instead of the
  project, and each line is cut to 500 characters.
- Indexing stops for a project whose collection was built with another embedding model or
  another vector dimension, before anything is deleted or written. The error names the
  collection, both values and the command that rebuilds it (`--reset --project NAME`, in the
  form of the installation). `rag-mcp index` continues with the other projects and
  exits with status 1. The MCP indexing tools (`add_project`, `add_file`, `add_folder`,
  `add_pattern`, `index_log_file`) return the error, and the server's background reindex
  continues with the next project.
- The embedding searches (`search_docs`, `search_specs`, `search_code`, `find_function`,
  `search_logs` with a query, `compare_projects`) leave out a collection whose stamp names another
  embedding model or vector dimension, and add one line for it with both models, both dimensions
  and the reset command. Text and metadata matches still run on it.
- A collection without a stamp prints one warning on stderr, and a collection stamped with
  another query instruction prints one warning that names both values. Neither one stops
  indexing.
- The offset records of indexed log files use the vector dimension of the configured model.
  They used a fixed 384 when the dimension could not be read, which could fix the wrong
  dimension for an empty collection.
- Python 3.12 or later is required. The code already needed 3.12, so 1.2.1 is the last version
  that installs on 3.11.
- The server no longer re-indexes at startup. Pass `--reindex` to turn it on. `--no-reindex` is
  still accepted and changes nothing. Each MCP client window starts its own server, and two
  servers re-indexing the same store at once could write to it at the same time.
- Removing a project keeps its index. `remove_project` marks the project `removed: true` in
  `config.yaml` and no longer deletes its chunks. Only active projects (in `config.yaml` and not
  removed) are searched and listed. `list_projects` and the server startup name the indexes that
  are kept but not searchable. A tool called with a removed or unconfigured project answers with
  an error that says how to re-activate the project or delete its index.
- `add_project` (MCP tool and `--add-project`) re-activates a removed project and keeps its
  sources. `--add-project` used to replace the entry with newly detected sources. `add_file` and
  `add_folder` refuse a removed project, like `add_pattern`. The indexer runs a project named with
  `--project` even when it is removed, with a warning, and skips removed projects otherwise.
- `RAG_DATA_PATH` takes precedence over an absolute `storage.path` in `config.yaml`, with a
  startup line when it replaces a different one. In a repository checkout, a relative
  `storage.path` is resolved against the repository root.
- `rag-mcp serve` and `rag-mcp index` run the installed package code in a repository checkout
  too, with the per-user config. `python server.py` and `python indexer.py` of the checkout run
  the same code with `config/config.yaml`.
- Messages that tell you to run the indexer (the reset after a model change, a collection without
  a stamp, no index yet, a project with no index) show the command of the installation:
  `rag-mcp index`, `docker run ... rag-mcp:latest rag-mcp index`, or the interpreter and
  `indexer.py` of a checkout. They used to say `rag-mcp index` or `python indexer.py` in every
  installation.
- The Docker image installs the project and runs `rag-mcp serve`. The compose services run
  `rag-mcp index`, `rag-mcp serve` and `rag-mcp serve --http`. The `mcp.json` entries that the
  setup scripts write have no `--no-reindex` and set `RAG_INDEX_COMMAND`.
- `rag-mcp index --help` works without a config file.
- A running server reloads the project list from `config.yaml` before a tool call when the file
  changed, so it sees the projects that the indexer or another server added or removed. A change
  of model or storage is not applied: the server writes a line on stderr that asks for a restart.
- The wheel no longer installs a top-level `scripts` package or the `discover` command. Both came
  from the repository's `scripts/` folder, and `discover` is now `rag-mcp discover`.
- `setup.bat` and `setup.sh` stop with an error when the Python they find is older than 3.12.
  Before, the setup went on with it.
- The Docker image, `setup.bat` and `setup.sh` install newer versions from `uv.lock`, among them
  torch 2.16.0 (was 2.13.0), sentence-transformers 5.7.0 (5.6.1), transformers 5.27.1 (5.14.1),
  huggingface-hub 2.8.0 (1.26.0) and pymupdf 2.3 (1.28.0).
- The Docker image takes its models as build arguments:
  `docker build --build-arg EMBED_MODEL=<id> --build-arg RERANK_MODEL=<id>`. A new data volume
  gets a `config.yaml` that names them, and the image labels `rag-mcp.embedding-model` and
  `rag-mcp.reranker-model` show them. The `EMBED_MODEL` and `RERANK_MODEL` environment variables
  of the image are gone: no code read them.
- A code change no longer copies the models into a new layer of the Docker image, and the
  dependencies are copied again only when the builder cache no longer has them. Measured on
  Docker Desktop: a build after a code change took 4 to 8 minutes, against about 14 before.
- The Docker image no longer holds a second copy of the `BAAI/bge-m3` weights (2.1 GB), which
  transformers downloaded from a conversion pull request of the model repository. `docker images`
  shows 9.7 GB instead of 13 GB.
- `rag-mcp index --add-project` adds the same patterns as the `add_project` tool and
  `rag-mcp discover`: one `**/*.ext` pattern per configured `index_extensions` type found under the
  folder. It used rules of its own (`detection_rules.json`), which gave other patterns for the same
  folder. With no such file it exits with status 1. `ProjectAutoDetector` and
  `detection_rules.json` are removed.
- A source pattern can have `type: auto`: each file gets the type of its extension
  (`index_extensions` first, then `.ini`, `.json`, `.yaml` and `.yml` as `config`, else `source`).
  `add_folder` and `--add-folder` save `auto`, and `auto` is the default type of `add_pattern` and
  `--add-pattern`. A type given explicitly applies to every file of the pattern, when it is added
  and when it is re-indexed.
- `setup.bat` and `setup.sh` no longer write the "Re-index RAG" Kiro hook. They wrote it in the
  format of Kiro 0.x (`.kiro/hooks/re-index-rag.kiro.hook`), into the checkout, so a current Kiro
  with another folder open may not show it, and its 300-second timeout was less than a full index
  (478 s measured for one repository). Run the indexer from a terminal instead.

### Fixed

- `setup-pypi.bat` ran `uv tool install --force rag-mcp`. The local index only holds
  `pow-rag-mcp`, so uv took `rag-mcp` from PyPI, which is an unrelated project, and replaced the
  `rag-mcp` command with it. The script now installs `pow-rag-mcp`.
  `scripts/setup_mcp_config.py --uvx` and `scripts/remote_mcp_setup.py` used one `--package`
  value as both the package and the command, and defaulted to `rag-mcp-new-pip-mcp`, which does
  not exist. They now default to the package `pow-rag-mcp` and take the command from a new
  `--command` option (default `rag-mcp`).
- The command that `setup-docker.bat` printed for reindexing, `docker compose run --rm indexer`,
  indexed a different data volume (`rag-mcp-new-pip-data`) than the one the setup created and the
  server reads (`rag-mcp-data`). The summary now prints `docker run` commands with the image,
  data volume and projects folder of the run, for a reindex and for a reset reindex.
- `start-http.ps1` started the HTTP server on the `rag-mcp-new-pip-data` volume and the
  `rag-mcp-new-pip:latest` image whatever the setup used. It now takes the names from
  `docker/defaults.env` and accepts `-Image` and `-DataVolume`. `scripts/diagnose-chromadb.ps1`
  takes its defaults from the same file.
- The setup summary named `config/config.yaml` in the repository as the configuration, but the
  container reads `/app/data/config.yaml` in the data volume. The summary now names the volume
  and says that the repository files only seed a new volume. It also says "Docker setup
  incomplete" and names each step that failed, instead of "Docker setup complete!".
- `find_function` and `search_code` no longer repeat an error text (unknown project, empty query)
  inside their answer. They return it once, as an error.
- `search_code` and `find_function` no longer drop half of the answer when a result chunk
  contains the words "No results".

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
- `python indexer.py` run from another folder resolved a relative `storage.path` against that
  folder and created a second index there.
- The server and `rag-mcp index` wrote the resolved, absolute `storage.path` back to
  `config.yaml` every time they saved it. They now write the value that was read.
- `python indexer.py --add-folder` and `--add-pattern` did not write the `Section:` breadcrumbs.
- With `--reindex`, a failed model load left tool calls waiting forever. They now get the error.
- When `remove_project` could not save `config.yaml`, the running server kept the project marked
  as removed.
- `scripts/diagnose_chromadb.py` told repository checkouts to reset with `rag-mcp index`, which
  reads the per-user config.
- `DOCKER_GUIDE.md` listed a `--lock-timeout` server flag that does not exist.
- Two processes that changed `config.yaml` at about the same time (the server and the indexer, or
  two servers) could lose a change, because each one wrote the whole file from the copy it had
  read earlier. Every change now reads the file, applies the change and replaces the file
  atomically, under the lock file `config.yaml.lock`. A process waits up to 10 seconds for the
  lock and takes over a lock file older than 30 seconds. A write that fails leaves the old file.
- Since 1.2.1 or earlier, `setup.bat` and `setup.sh` saved the discovered projects to
  `src/rag_mcp/config/config.yaml`, which the server does not read, so a new setup had no projects
  to index. `scripts/setup_discover.py` without `--config` now uses `RAG_CONFIG_PATH`, else
  `config/config.yaml` of the checkout. The `discover` command of a pip or uvx install wrote to
  `rag_mcp/config/config.yaml` inside the installed package by the same rule.
- `setup.bat` and `setup.sh` ended with a connection test that always failed: it ran
  `tests/test_mcp_connection.py`, which moved to `tests/server/`, with pytest, which
  `requirements.txt` does not install. The setups now run `server.py --list-tools`, which loads
  `config/config.yaml`, opens the index and lists the tools, and show the error when it fails.
- The indexing step of `setup-docker.bat` and `setup-docker.sh` showed the indexer command in its
  messages with the default image and data volume and a `<projects folder>` placeholder. It now
  shows the command of the setup run, like the MCP entry.
- `add_pattern` did not write the `Section:` breadcrumbs.
- A folder added with `add_folder` or `--add-folder` was saved with `type: source`, so after a
  re-index its Markdown and text files were labeled `source`: `search_specs` left them out and
  `search_code` returned them. `add_pattern` and `--add-pattern` labeled each file by its
  extension when it was added and with the pattern's type after a re-index.
- Since 1.2.1 or earlier, `index_log_file` kept only the last batch of 10,000 lines of a log file.
  Each batch numbered its lines from 1, so its chunk ids (`<file>::line_<n>`) replaced the chunks
  of the batch before, and `line_start` and `line_end` were wrong. The answer still counted every
  chunk.

### Security

- `rag-mcp serve --http` listens on `127.0.0.1` by default. It listened on `0.0.0.0`, so any
  machine that could reach the port could call every tool, including `clear_project_index`, with
  no authentication. `--host` and `MCP_HTTP_HOST` choose another address, and the server prints a
  warning for one that is not a loopback address. `docker compose` and `start-http.ps1` publish
  the port on `127.0.0.1`. `MCP_HTTP_LISTEN` (compose) and `-Listen` (`start-http.ps1`) change it.

### Upgrade notes

- **Docker volumes created by 1.2.1.** The image now contains only `BAAI/bge-m3` and
  `BAAI/bge-reranker-v2-m3` and runs offline (`HF_HUB_OFFLINE=1`), so it cannot load the models
  that a 1.2.1 `config.yaml` names. Change `embedding.model` and `reranker.model` in the
  volume's `config.yaml` to the new models, then re-index with `rag-mcp index --reset`. The old
  vectors (384 dimensions) cannot be searched with the new model (1024 dimensions).
- **Chunking.** Unchanged files are skipped on re-index, so the chunking changes and the
  `Section:` lines apply to a file when it changes, or to everything after
  `rag-mcp index --reset`.
- **Local PyPI setup.** If you ran `setup-pypi.bat` before this version, check that
  `uv tool list` shows `pow-rag-mcp`. If it shows `rag-mcp`, run `uv tool uninstall rag-mcp`,
  then run `setup-pypi.bat` again. An `mcp.json` written by `remote_mcp_setup.py` may still have
  an entry named `rag-mcp-new-pip-mcp`. The script now writes `rag-mcp` and leaves the old entry
  in place, so remove it by hand.
- **Docker names.** `setup-docker.sh` and `docker-compose.yml` used `rag-mcp-new-pip:latest` and
  the `rag-mcp-new-pip-data` volume. They now use `rag-mcp:latest` and `rag-mcp-data`, like
  `setup-docker.bat`. To keep an index built in the old volume, run the setup with
  `--data-volume rag-mcp-new-pip-data`, or set `DATA_VOLUME=rag-mcp-new-pip-data` for compose.
- **Model ids.** A `config.yaml` without `embedding.model` no longer loads, and one without
  `reranker.model` runs without reranking. For a config written before this version, add the
  models it was using: `BAAI/bge-small-en-v1.5` and `cross-encoder/ms-marco-MiniLM-L-6-v2`.
  Configs created from the templates already name both models.
- **Query prefix.** A `config.yaml` without `embedding.query_instruction` that uses
  `BAAI/bge-m3`, or a model other than `BAAI/bge-m3` and `BAAI/bge-small-en-v1.5`, no longer
  sends the BGE prefix with queries. The next index run or search prints one warning per
  collection about the changed query instruction. No reindex is needed.
- **Collection stamp.** Collections created by 1.2.1 have no stamp. The first index run with
  this version stamps each collection whose vectors match the configured model, and prints one
  warning for it. When the configured model produces vectors of another size, for example an old
  384-dimension index with `BAAI/bge-m3`, indexing stops for that project and prints the reset
  command. Run it to rebuild the collection.
- **HTTP clients on other machines or in containers.** A client on another machine needs
  `--host 0.0.0.0` for `rag-mcp serve --http`, or `-Listen 0.0.0.0` with `start-http.ps1`, or
  `MCP_HTTP_LISTEN=0.0.0.0` with compose. A container that connects through
  `host.docker.internal` to `rag-mcp serve --http` running on the host, outside Docker, gets
  `421 Invalid Host header` and also needs `--host 0.0.0.0`. Clients on the same machine, and
  containers that connect to the server of `start-http.ps1` or compose, keep working.
- **Startup re-index.** The server no longer re-indexes at startup. If you relied on it, add
  `--reindex` to the server arguments in `mcp.json`, or run the indexer after your files change.
- **Removed projects.** `remove_project` no longer frees disk space. Call `clear_project_index`
  to delete the index. An index whose project is not in `config.yaml` is no longer searched: add
  the project again or delete the index with `clear_project_index`.
- **MCP entries.** Entries written before this version keep working: `--no-reindex` is accepted,
  and the image keeps `server.py` and `indexer.py`. Run the setup again so that the messages show
  your image, volume and projects folder.
- **Absolute `storage.path`.** Older versions wrote the resolved path into `config.yaml`. It stays
  as written. Change it back to `./data` by hand if you want the default location.
- **`discover` command.** Use `rag-mcp discover` instead. A pip or uvx install kept the projects it
  discovered inside the installed package, and an upgrade removes them: run `rag-mcp discover`
  again. If a checkout has `src/rag_mcp/config/config.yaml`, it holds the projects that `setup.bat`
  or `setup.sh` discovered: copy them to `config/config.yaml` or run the setup again, then delete
  the file.
- **Dependency upgrade.** Existing indexes keep working without a reindex: with the new versions,
  `BAAI/bge-m3` gives the same vectors (cosine similarity 1.000000 on sample texts). Rebuild the
  Docker image to get the new versions.
- **Folders added with `add_folder`.** Their patterns in `config.yaml` have `type: source`. Change
  it to `type: auto`, then run `rag-mcp index --reset --project <name>`: unchanged files are not
  re-indexed, so the types of their chunks change only with `--reset`.
- **Logs indexed with `index_log_file`.** Files over 10,000 lines kept only their last 10,000
  lines. Run `index_log_file` again for each of them: the new chunks replace the wrong ones.
- **Re-index hook.** A hook written by an earlier setup stays in
  `.kiro/hooks/re-index-rag.kiro.hook` of the checkout. Delete it.
