# CLI Reference

Full reference for the `rag-mcp` command-line tool (pip / uvx / `uv tool install` modes).
For Docker's `docker run ... indexer.py` / `server.py` equivalents, see
[DOCKER_GUIDE.md](DOCKER_GUIDE.md#cli-reference) instead — commands and flags are almost
identical, but invoked through `docker run` with volume mounts rather than directly.

```
rag-mcp <command> [options]
```

Commands: [`serve`](#serve) · [`index`](#index) · [`discover`](#discover) · [`config`](#config) · [`docs`](#docs) · [`get_metrics`](#get_metrics)

Running `rag-mcp` with no arguments is equivalent to `rag-mcp index`.

---

## `serve`

Starts the MCP server. Defaults to stdio transport (what Kiro / VS Code launch via `mcp.json`).

```bash
rag-mcp serve                  # stdio transport, no re-index at startup
rag-mcp serve --reindex        # stdio transport, re-index changed files in the background after startup
rag-mcp serve --http           # Streamable HTTP transport instead of stdio
rag-mcp serve --http --port 8080
rag-mcp serve --http --host 0.0.0.0   # listen on every interface (no authentication)
rag-mcp serve --list-tools     # print the tool list and exit (health check)
```

| Flag | Effect |
|---|---|
| `--reindex` | Re-index changed files of every project in the background after startup. Projects with `auto_reindex: false` or `removed: true` are skipped, and the server answers tool calls while it runs. Off by default because there is no lock: two servers on the same index (two MCP clients, or a server and `rag-mcp index`) would write to it at the same time. |
| `--no-reindex` | Accepted so that older `mcp.json` files keep working. It changes nothing, because the server does not re-index at startup by default. |
| `--http` | Run Streamable HTTP transport instead of stdio. For MCP clients that connect over HTTP (e.g. Odysseus) rather than launching a subprocess. |
| `--host H` | Address for `--http` mode (default: `127.0.0.1`, this machine only). The HTTP transport has no authentication, so `0.0.0.0` lets any machine that can reach the port call every tool, including `clear_project_index`. The server prints a warning for an address other than `127.0.0.1`, `localhost` or `::1`, except in the Docker image. With `127.0.0.1`, the server accepts only the host names `127.0.0.1`, `localhost` and `[::1]` (protection against DNS rebinding, from the `mcp` package), so a container that connects through `host.docker.internal` needs `--host 0.0.0.0`. |
| `--port N` | Port for `--http` mode (default: `8000`). If busy, auto-increments to the next free port in range `N`–`N+9` and logs the actual port used. |
| `--list-tools` | Print the available MCP tool list (name, params, first line of description) and exit. Useful as a health check without needing an MCP client. |

### Environment variables (serve)

| Variable | Effect |
|---|---|
| `RAG_CONFIG_PATH` | Explicit path to `config.yaml`. Overrides the default XDG location (see [`config`](#config)). Also used by Docker to point at the config seeded into the data volume. |
| `RAG_DATA_PATH` | ChromaDB storage directory. Takes precedence over `storage.path` in `config.yaml` and over the default XDG data location. The Docker image sets it to `/app/data`. |
| `RAG_INDEX_COMMAND` | The start of the indexer command that messages show (the reset after a model change, no index yet), e.g. `uvx --from pow-rag-mcp rag-mcp index`. The setup scripts write it into the MCP client entry. Without it, messages show `rag-mcp index`, the `docker run` form inside the image, or the interpreter and `indexer.py` of a checkout. |
| `RAG_OBSERVABILITY_LOG_PATH` | Explicit path of the JSONL event log (tool calls, embedding failures, log-epoch backfills). Default: `<storage.path>/observability/events.jsonl`, next to the ChromaDB data. Honoured by `serve`, `index` and `get_metrics` alike. See [OBSERVABILITY.md](OBSERVABILITY.md). |
| `RAG_OBSERVABILITY_STDERR` | Set to `0` (or `false`, `no`, `off`) to stop writing the JSON events and the `[observability] WARNING` lines to stderr. The event file and `get_metrics` are not affected. The JSON events never block on a full pipe (they are dropped and counted instead), but other free-text stderr lines are still written directly, so use it when the MCP client never reads the server's stderr. See [OBSERVABILITY.md](OBSERVABILITY.md). |
| `MCP_HTTP_HOST` | Address for `--http` mode when `--host` is not given (default: `127.0.0.1`). The Docker image sets it to `0.0.0.0`, because a published port reaches the container on its network interface. The `-p` option of `docker run` then decides who can connect. |
| `MCP_HTTP_PORT` | Overrides `--port` for `--http` mode and **disables** auto-fallback to another port — if the port is taken, startup fails immediately instead of silently binding elsewhere. Use this when something else (e.g. a container host port mapping) needs the port to match exactly. |
| `MCP_HTTP_PATH` | HTTP endpoint path for `--http` mode (default: `/mcp`). Example: `/rag-mcp`. |
| `HF_HUB_OFFLINE` | Set to `1` to suppress `sentence-transformers`'/`huggingface_hub`'s network reachability check on startup ("Warning: You are sending unauthenticated requests to the HF Hub..."). Safe once the embedding model and reranker are already cached locally (`~/.cache/huggingface/hub/`), which they are after the first successful run. `setup-pypi.bat` / `setup_mcp_config.py --uvx` / `remote_mcp_setup.py` set this by default in generated `mcp.json` entries (opt out with `remote_mcp_setup.py --no-hf-offline`). |

---

## `index`

Indexes configured projects into ChromaDB. Reads `config.yaml`, generates embeddings, stores
chunks. Safe to re-run — only changed files are re-processed (tracked via file hash). A file
whose embedding fails keeps its previously indexed chunks, is reported on stderr
(`[reindex] <project>: failed to index <path>: ...` plus a structured `embed_failure` JSON
event, also appended to the event log — see [`get_metrics`](#get_metrics)) and does not abort
the run.

```bash
rag-mcp index                             # index all configured projects
rag-mcp index --project NAME               # index only one project
rag-mcp index --reset                      # clear + full re-index (all projects)
rag-mcp index --reset --project NAME       # clear + full re-index (one project)
rag-mcp index --prune                      # remove chunks for files deleted from disk
rag-mcp index --estimate                   # dry run: estimate chunks/DB size, no writes
rag-mcp index --estimate --project NAME    # dry run for one project
rag-mcp index --list-projects                # list indexed projects and chunk counts (read-only)
rag-mcp index --convert-pdfs               # convert PDFs to Markdown for all projects
rag-mcp index --convert-pdfs --project NAME
rag-mcp index --convert-pdfs --path DIR    # convert PDFs in an arbitrary directory
rag-mcp index --add-project --name NAME --path DIR                # auto-detect + register a new project
rag-mcp index --add-folder --project NAME --path DIR [--pattern GLOB]   # add a folder to an existing project
rag-mcp index --add-pattern --project NAME --pattern GLOB [--type TYPE] [--description DESC]  # add a pattern to an existing project
```

| Flag | Effect |
|---|---|
| `--project NAME` | Restrict the operation to one project (by exact `name` in `config.yaml`). Combine with `--reset`, `--estimate`, `--convert-pdfs`, `--add-folder`, or `--add-pattern` (target project). A project marked `removed: true` still runs when named, with a warning. Without `--project`, removed projects are skipped. |
| `--reset` | Delete the project's existing ChromaDB collection before indexing (full re-index instead of incremental). |
| `--prune` | Remove indexed chunks whose source file no longer exists on disk. Does not add or update anything. |
| `--estimate` | Scan and chunk files (no embeddings, no writes) to report file count, estimated chunk count, and projected DB size per project and in total. |
| `--list-projects` | List indexed projects with description and indexed chunk count, then exit. Read-only; same output as the `list_projects` MCP tool. Loads no embedding model and ignores other flags. |
| `--convert-pdfs` | Convert PDF sources to Markdown ahead of indexing (normally done automatically, on demand, during indexing — this flag runs it standalone). Combine with `--project` to scope to one project, or `--path DIR` to convert an arbitrary directory instead of a configured project. |
| `--add-project` | Add a project entry to `config.yaml` for `--path` (or the current directory if omitted), with one `**/*.ext` pattern per configured `index_extensions` type found under it, the same patterns as the `add_project` tool and `rag-mcp discover`. Requires `--name`. Exits with status 1 and changes nothing when no such file is found. Does not index — run `rag-mcp index --project NAME` afterward. A name marked `removed: true` is re-activated instead, and its sources are kept. |
| `--add-folder` | Index all files matching `--pattern` (default `**/*`) inside `--path` into the existing project named by `--project`, and persist the resulting pattern in `config.yaml` for future re-indexing. `--path` must be inside that project's `base_path`. Indexes immediately (unlike `--add-project`). |
| `--add-pattern` | Add a glob `--pattern` (relative to the project's `base_path`) to the existing project named by `--project`, indexing any currently-matching files immediately. If no files match yet, the pattern is still persisted and picked up on a future run. Optional `--type` (`source`\|`header`\|`documentation`\|`config`, default `documentation`) and `--description`. |
| `--name NAME` | Project name — required with `--add-project`. |
| `--path DIR` | Directory path — used by `--add-project` (project root), `--add-folder` (folder to add), and `--convert-pdfs` (arbitrary directory instead of a configured project). |
| `--pattern GLOB` | Glob pattern — for `--add-folder` (relative to `--path`, default `**/*`) or `--add-pattern` (relative to the project's `base_path`, required). |
| `--type TYPE` | File type for `--add-pattern`: `auto` (default), `source`, `header`, `documentation` or `config`. `auto` takes the type of each file from its extension: `index_extensions` first, then a built-in table (`.ini`, `.json`, `.yaml`, `.yml` are `config`), else `source`. |
| `--description DESC` | Human-readable description stored alongside the new source entry (for `--add-pattern`). |

> `rag-mcp index` and `python indexer.py` of a repository checkout take the same options. They
> differ only in the config they read: the checkout's `config/config.yaml`, or the per-user
> config (see [`config`](#config)). `RAG_CONFIG_PATH` overrides both.

---

## `discover`

Adds the root folders under a directory to `config.yaml`, one project per folder, with the source
patterns detected in each folder. It does not index: run `rag-mcp index` afterwards.

```bash
rag-mcp discover D:/GitHub              # list the folders and ask which ones to add
rag-mcp discover D:/GitHub --list       # only print the numbered list
rag-mcp discover D:/GitHub --select 1,3 # add folders 1 and 3 (also: all, none)
rag-mcp discover D:/GitHub --all        # add every folder
```

| Flag | Effect |
|---|---|
| `--select S` | Comma-separated numbers from the list, `all` or `none`, with no prompt. |
| `--all` | Select every folder. |
| `--list` | Print the numbered list and exit. Nothing is written. |
| `--ignore P ...` | Hide the folders whose names start with one of these prefixes, in addition to `discovery_ignore` in `config.yaml`. |
| `--config PATH` | The `config.yaml` to change. Default: `RAG_CONFIG_PATH`, else the per-user config (see [`config`](#config)). |

Without `--select` or `--all` and without a terminal, every folder is selected. Projects added by
an earlier run (description `Auto-discovered: ...`) are replaced by the new selection. Other
projects are kept, and a selected folder that is already one of them is skipped. Folders whose
names start with `.` are not listed.

`scripts/setup_discover.py` of a repository checkout runs the same code with `config/config.yaml`
of the checkout as the default. The setup scripts use it.

---

## `config`

Shows the resolved config and data paths (no side effects beyond first-run seeding).

```bash
rag-mcp config          # print resolved config.yaml and data dir paths
rag-mcp config --init   # same as above; explicit no-op marker for scripting
```

On first run (if no config exists yet), a `config.yaml` is seeded from the bundled template at
the resolved path below. See [PIP_INSTALL_GUIDE.md](PIP_INSTALL_GUIDE.md#first-run--config-seeding)
for what happens if the bundled template can't be found (stub fallback).

| Platform | Default config path | Default data path |
|---|---|---|
| Windows | `%APPDATA%\rag-mcp\config.yaml` | `%LOCALAPPDATA%\rag-mcp\` |
| Linux / macOS | `~/.config/rag-mcp/config.yaml` | `~/.local/share/rag-mcp/` |

Both are overridable via `RAG_CONFIG_PATH` / `RAG_DATA_PATH` (see [`serve`](#serve) env vars above).

---

## `docs`

Lists or prints documentation bundled inside the installed package — works from any install
mode (pip, uvx, `uv tool install`) with no repo checkout needed.

```bash
rag-mcp docs                # list available bundled docs
rag-mcp docs tools          # print the full MCP tool reference
rag-mcp docs log-indexing   # print the log indexing usage guide
rag-mcp docs log-patterns   # print the log pattern configuration guide
rag-mcp docs observability  # print the observability guide (event log, counters, get_metrics)
```

| Name | Bundled doc | Also available at (repo) |
|---|---|---|
| `tools` | Full MCP tool reference (21 tools, usage examples) | [doc/TOOLS_GUIDE.md](TOOLS_GUIDE.md) |
| `log-indexing` | Structured log indexing usage guide | [doc/LOG_INDEXING_GUIDE.md](LOG_INDEXING_GUIDE.md) |
| `log-patterns` | How to write log pattern configs for new formats | [doc/LOG_PATTERN_CONFIGURATION.md](LOG_PATTERN_CONFIGURATION.md) |
| `observability` | Event log format, counters, `get_metrics` tool and CLI | [doc/OBSERVABILITY.md](OBSERVABILITY.md) |

Only these are bundled — setup/architecture docs (this file, `DOCKER_GUIDE.md`,
`PIP_INSTALL_GUIDE.md`, `ARCHITECTURE.md`, `TROUBLESHOOTING.md`) are repo-only, since they're
primarily useful before or during installation rather than at runtime. See the Documentation
table in [README.md](../README.md#documentation) for the full split.

Output is written as raw UTF-8 regardless of the terminal's console codepage (some docs contain
non-ASCII characters like `→`, which crash Python's default `print()` on Windows consoles using
`cp1252`).

---

## `get_metrics`

Replays the JSONL event log (tool calls with their `ok`/`error` outcome, embedding failures,
log-epoch backfills) and prints aggregate counters. Read-only: starts no server, loads no model, opens no ChromaDB. For the
**live** counters of a running server use the `get_metrics` MCP tool instead — the CLI cannot
see another process's memory, it reads what was written to disk (which also includes
`rag-mcp index` runs). Full details: [OBSERVABILITY.md](OBSERVABILITY.md) / `rag-mcp docs observability`.

```bash
rag-mcp get_metrics                 # human-readable report
rag-mcp get_metrics --json          # raw JSON (same sections as the get_metrics MCP tool)
rag-mcp get_metrics --file PATH     # replay a specific events.jsonl
```

| Flag | Effect |
|---|---|
| `--json` | Print the snapshot as JSON instead of the text report. |
| `--file PATH` | Replay this file instead of the resolved default. Exit `2` if `PATH` is missing. |

File resolution without `--file`: `RAG_OBSERVABILITY_LOG_PATH` if set, else
`<storage.path>/observability/events.jsonl` with `storage.path` resolved from `config.yaml`
exactly like `serve` does (`RAG_CONFIG_PATH` / `RAG_DATA_PATH` apply).

```
$ rag-mcp get_metrics
Event log : /home/me/.local/share/rag-mcp/observability/events.jsonl
Events    : 7 parsed, 0 skipped (malformed/unknown/wrong-typed), 2 process(es)
Span      : 2026-10-31T22:13:31.994Z -> 2026-10-31T22:13:32.353Z

Tool calls: 4 (1 error)
  tool                      calls errors    avg ms    max ms  zero-result
  search_logs                   4      1       8.1      26.1            1

Embed failures: 2
  by kind      : documents=1, query=1
  by error type: RuntimeError=1, ValueError=1

Log-epoch backfills: 1 event(s), 3 record(s) updated
  rag_logs                 1 event(s), 3 updated
```

`errors` counts calls that returned an error text to the client; `zero-result` counts
*successful* calls with nothing to report (the two never overlap). A missing file is reported
(`file not found — nothing has been logged yet`) with zero counters and exit code `0`.
Malformed or truncated lines, unknown event types and lines with a wrong-typed field are skipped
and counted, never fatal (see the replay rules in `rag-mcp docs observability`); records from
versions without an `outcome` field replay as successes.

---

## Exit codes

All commands exit `0` on success. Non-zero (`1`, typically) on: missing/invalid config, unknown
project name passed to `--project`, unknown `docs` name, or unhandled exceptions during indexing.
`get_metrics` exits `2` on a usage error (`--file` without a path) and `0` otherwise, including
when the event log does not exist yet.
`serve` runs indefinitely (exit code only applies if it fails to start).
