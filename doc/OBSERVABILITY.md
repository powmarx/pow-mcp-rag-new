# Observability Guide

The server and the indexer emit **structured JSON events** for tool calls, search failures that
a tool skips, embedding failures and log-epoch backfills, and keep **in-process counters** over them. Everything is stdlib-only:
no Prometheus, no agent, no daemon — one JSON line per event on stderr, the same line appended
to a JSONL file, and a `get_metrics` MCP tool / `rag-mcp get_metrics` CLI command to read the
numbers back.

Sections: [Where the log lives](#where-the-log-lives) · [Log format](#log-format) ·
[Counters](#counters) · [`get_metrics` MCP tool](#get_metrics-mcp-tool) ·
[`rag-mcp get_metrics` CLI](#rag-mcp-get_metrics-cli) · [Privacy, retention, limitations](#privacy-retention-limitations) ·
[Recipes](#recipes)

---

## Where the log lives

Every event is written to **two sinks**:

| Sink | When | Notes |
|---|---|---|
| **stderr** | on by default (see below) | MCP clients (Kiro, VS Code) capture the server's stderr; `docker logs` shows it in Docker mode. Replaces the old free-text `[tool] ...` result lines. Other free-text diagnostics still share stderr (`[index_log_file] ...` progress, `[search_logs] Error querying collection ...`, `[startup] ...`): only lines starting with `{` are events, which is why the recipes below `grep` for `"event":`. |
| **JSONL file** | when a path is known (see below) | Append-only, one JSON object per line. Shared by the server **and** the indexer, so a `rag-mcp index` run's embedding failures land in the same file the server writes to. |

Set `RAG_OBSERVABILITY_STDERR=0` to turn the stderr sink off. `false`, `no` and `off` also work,
in any case. Unset, or any other value, keeps it on. With stderr off, events still go to the
JSONL file and to the counters, and the `[observability] WARNING` lines are not printed either.
Use it to keep stderr quiet. The events themselves no longer block when the client does not read
stderr (see below), but the free-text lines are still written directly and can still fill a pipe
that nobody reads. The switch covers only the events and those warnings. Other free-text lines
(`[startup] ...`, `[reindex] ...`, `[search_logs] ...`) are still written. They are written much
less often than the events, which come one per tool call.

Events, `[observability] WARNING` lines and tracebacks are written by a background thread through
a queue of 1,000 entries. When the client stops reading and the queue fills, new text is dropped
for stderr only and counted in `process.stderr_dropped_events` (`get_metrics`). The file and the
counters still get every event. Events can appear on stderr slightly after free-text lines written
at the same moment.

The file path is resolved once per process, highest priority first:

1. `RAG_OBSERVABILITY_LOG_PATH` — explicit file path (env var).
2. `<storage.path>/observability/events.jsonl` — next to the ChromaDB data, where
   `storage.path` is the resolved `storage.path` from `config.yaml`.
3. Nothing — file sink disabled, stderr only. (Only happens in code paths that never boot the
   server or indexer, e.g. unit tests.)

Defaults per install mode:

| Install mode | Default events file |
|---|---|
| pip / uvx / `uv tool install` (Linux, macOS) | `~/.local/share/rag-mcp/observability/events.jsonl` |
| pip / uvx / `uv tool install` (Windows) | `%LOCALAPPDATA%\rag-mcp\observability\events.jsonl` |
| Docker | `/app/data/observability/events.jsonl` (inside the data volume, survives container restarts) |
| Repo checkout (`python server.py`) | `<repo>/data/observability/events.jsonl` (or wherever `storage.path` points) |

The server prints the resolved path on startup:

```
[startup] Event log: /home/me/.local/share/rag-mcp/observability/events.jsonl
```

If the file cannot be written (read-only volume, permissions), one
`[observability] WARNING: cannot append to ...` line is printed and the process carries on with
stderr only. Logging never breaks a tool call or an indexing run.

The same applies to the other steps of writing an event: if stderr cannot be written (for
example, the client closed the pipe), the in-process counters fail, or `params` cannot be
serialised (a circular reference or a non-string key, for example), the first failure of each kind
prints one `[observability] WARNING: ...` line and the other steps carry on. A failing stderr still
updates the counters and the file. When `params` cannot be serialised, it is still written as a
JSON object: only the key or value that cannot be serialised is written as text (`"<circular>"`,
`"(1, 2)"`, ...). A value whose own text conversion fails is written as
`"<unprintable TypeName>"` without a warning; the rest of the event is unchanged. An embedding
error is always re-raised unchanged. If stderr itself is the broken sink, its warning is usually
lost too.

---

## Log format

One JSON object per line, no pretty-printing, UTF-8 written verbatim (no `\uXXXX` escapes).
Every record carries the same **envelope**:

| Field | Type | Meaning |
|---|---|---|
| `ts` | string | UTC timestamp, ISO 8601 with milliseconds: `2026-04-28T05:10:00.123Z` |
| `level` | string | `INFO`, `WARNING` or `ERROR` |
| `event` | string | Event type: `tool_call`, `search_degraded`, `embed_failure`, `log_epoch_backfill`, `index_run`, `index_file_failure` or `index_prune` |
| `pid` | int | OS process id. In Docker every process is PID 1, so `run_id` tells runs apart |
| `run_id` | string | Random 8-hex id of the process run, the same in every event of one process. The server and the indexer are separate runs writing to the same file. `rag-mcp get_metrics` counts processes by it |
| `component` | string | `server` or `indexer`, the entry point that wrote the event. Absent for events written outside them, for example by a test |
| `version` | string | `pow-rag-mcp` version of the process. Absent when the package metadata is not installed |
| `message` | string | Human-readable one-line summary. Kept so `grep`/`tail` on stderr still reads naturally. |

Event-specific fields follow the envelope. Fields of other event types never appear.

### `tool_call` (level `INFO`)

Emitted **exactly once per invocation** of every MCP tool that has its own implementation —
whether it succeeded, found nothing, or returned an error text. Three tools never appear under
their own name: `get_metrics` (deliberately not logged, see below), and `search_specs` /
`search_code`, which are thin wrappers over `search_docs` and are logged as `search_docs`
(see *Nesting* below).

| Field | Type | Meaning |
|---|---|---|
| `tool` | string | Tool name, e.g. `search_docs` |
| `params` | object | The parameters the tool received, **as received** (before trimming or clamping — a `top_k` of `500` is logged as `500` even though the tool clamps it to 20), except for length: `query` is cut to 100 characters and every other text value to 500 characters, with `"..."` appended. |
| `duration_ms` | float | Time from the tool's start to its return, one decimal, never below `0.0`. Measured with a monotonic clock, so an NTP correction or a manual clock change cannot make it negative or inflate it. Whether time the machine spends suspended is included depends on the platform |
| `result_count` | int | Results / chunks / files the tool reported (meaning is tool-specific, e.g. hits for a search, chunks for `add_file`). Always `0` when `outcome` is `error`. Two tools under-report: `compare_projects` always reports `0` (its hits are in the two nested `search_docs` events), and an `index_log_file` run that is cancelled mid-file reports only the chunks of files that *completed* — the cancelled file's stored chunks appear in the result text but not in the count. |
| `outcome` | string | `ok` — the tool returned an answer (possibly an empty one); `error` — the tool returned an error text to the client (invalid input, unknown project, ChromaDB call failed, …), or an exception escaped the tool body (see `error_type`) |
| `error` | string | **Only when `outcome` is `error`.** The exact text returned to the client, truncated to 500 characters (`"..."` appended). |
| `error_type` | string | **Only for an exception that escaped the tool body.** The exception class name, e.g. `RuntimeError`. `error` is then `<Type>: <message>`, truncated to 500 characters, and `level` is `ERROR`. |
| `degraded` | bool | **Only on an `ok` record, and only when `true`.** The answer is incomplete: the search skipped a collection or a stage that failed (see `search_degraded`), or a nested implementation returned an error (for example the `search_docs` run inside `find_function` answered `Error: Project ... not found`). `message` ends with `(degraded)`. |

Success:

```json
{"ts":"2026-10-30T18:36:46.780Z","level":"INFO","event":"tool_call","pid":1282,"message":"search_logs(project='logs', severity='ERROR', top_k=20) -> 1 results in 35ms","tool":"search_logs","params":{"query":"","project":"logs","severity":"ERROR","top_k":20},"duration_ms":34.7,"result_count":1,"outcome":"ok"}
```

Error (`message` carries the first line of `error` only, so stderr stays one line per event):

```json
{"ts":"2026-10-30T18:36:51.102Z","level":"INFO","event":"tool_call","pid":1282,"message":"search_docs(query='dispense', project='nope', top_k=5, file_type='') -> error in 0ms: Error: Project 'nope' not found. Use list_projects() to see available projects.","tool":"search_docs","params":{"query":"dispense","project":"nope","top_k":5,"file_type":""},"duration_ms":0.3,"result_count":0,"outcome":"error","error":"Error: Project 'nope' not found. Use list_projects() to see available projects."}
```

What counts as `error` is "the tool answered with an error text": every `Error: ...` return, plus
the two failure texts that don't start with that prefix (`No indexed collections found.` and
`No code or doc/spec files found in: ...` from `add_project`). What stays `ok` is every genuine
answer, including empty ones — `No results found for query`, `No files found in project`,
`Pattern saved to config (no files matched yet)`, a re-activated project, an `index_log_file`
run that was cancelled or skipped a file (the per-file problems are in the result text; the call
itself completed).

`level` stays `INFO` for returned error texts: nearly all of them are client-input errors (empty
query, unknown project), and flagging those as `ERROR` would bury the genuine server-side faults
that `embed_failure` reports. Filter on `"outcome":"error"` instead (see [Recipes](#recipes)). An
exception that escaped the tool body is different: it is a server-side fault, so its event has
level `ERROR`.

**Nesting.** Four tools delegate to the `search_docs` implementation, so a single client call
can produce more than one event:

| Client calls | Events emitted |
|---|---|
| `find_function` | two `search_docs` (headers, sources) + one `find_function` |
| `compare_projects` | two `search_docs` (one per project) + one `compare_projects` (always `result_count: 0`) |
| `search_specs` | one `search_docs` — **no** `search_specs` event (it *is* `search_docs` with `file_type="documentation"`) |
| `search_code` | one or two `search_docs` (headers and/or sources) — **no** `search_code` event |

So `tool_calls.total` counts *implementations* invoked, not client requests, and
`by_tool` never contains `search_specs` or `search_code`. Their failures are still fully
visible — an invalid query through `search_code` emits `search_docs` events with
`outcome: "error"` — just attributed to `search_docs`.

**Exceptions that escape a tool body.** Every tool implementation is wrapped, so an exception that
is not turned into an error text still emits one `tool_call` event, with `outcome` `error`,
`error_type`, `error` set to `<Type>: <message>` and level `ERROR`. Its traceback is printed to
stderr after the event, as free text that starts with
`[observability] traceback of the unhandled exception in <tool>:`, cut to its last 4,000
characters. `RAG_OBSERVABILITY_STDERR=0` silences it too. The traceback is not written to the event
file. The exception then reaches the client unchanged: the MCP SDK returns it as an error result
(`isError: true`, text `Error executing tool <name>: <message>`). With nested implementations, each
one on the way out emits its own event: a failure inside the `search_docs` run of `find_function`
emits a `search_docs` event and a `find_function` event.

### `search_degraded` (level `WARNING`)

A search tool that fails on one collection skips it and answers with the others. This event
records each failure it skipped, so a broken collection no longer looks like "no results". The
answer lists it too: a successful answer ends with `Collections skipped because the search
failed:` and one line per collection, and when every collection failed the tool answers
`Error: <tool> failed for all collections.` (see the tools guide, *When a collection fails*).

One event per tool call, stage and collection: a tool that hits the same failure several times
(the six variants of `search_hex_pattern`, the two nested `search_docs` runs of `search_code`)
emits it once. Nested implementations share one record, and the event's `tool` is the
implementation where the failure happened. The `tool_call` of that answer, and of every
implementation around it, carries `degraded: true`.

| Field | Type | Meaning |
|---|---|---|
| `tool` | string | Implementation where the failure happened, e.g. `search_docs` |
| `stage` | string | `get_collection` (opening a collection), `collection_query` (vector query), `get` (text match in `find_function`, `search_hex_pattern`, `find_variable` and filter-only `search_logs`) or `rerank`, and `stamp` (the collection stamp names another model, so the collection was not queried). |
| `collection` | string | ChromaDB collection name, e.g. `rag_logs`. Empty for `rerank`. |
| `error_type` | string | Exception class name. At stage `stamp`: `StampMismatchError` or `StoredDimUnreadableError`. |
| `error` | string | `<Type>: <message>`, truncated to 500 characters |
| `reason` | string | `dimension_mismatch` (the collection was indexed with a model of another vector size), `collection_removed` (deleted while the query ran) or `other`. At stage `stamp`: `model_id_mismatch` (the stamp names another model id), `dimension_mismatch` (same model id, another dimension) or `stored_dim_unreadable` (an unstamped collection whose stored vectors have a dimension outside 1 to 8192). |

`message` carries a readable explanation. For `dimension_mismatch` it names both vector sizes and
the command that rebuilds the collection, in the form of the installation (see `RAG_INDEX_COMMAND`
in [CLI_REFERENCE.md](CLI_REFERENCE.md)):

```json
{"ts":"2026-12-21T12:29:14.831Z","level":"WARNING","event":"search_degraded","pid":64276,"message":"search_docs: collection_query failed on rag_legacy: the collection stores 384-dimension vectors but the configured embedding model produces 1024-dimension vectors. Re-index it with `rag-mcp index --reset --project legacy`","tool":"search_docs","stage":"collection_query","collection":"rag_legacy","error_type":"InvalidArgumentError","error":"InvalidArgumentError: Collection expecting embedding with dimension of 384, got 1024","reason":"dimension_mismatch"}
```

A failure while listing the collections, and any failure in `list_projects`, is not recorded
here: it escapes the tool and is logged as a `tool_call` with `error_type`.

### `embed_failure` (level `ERROR`)

Emitted from inside `EmbeddingGenerator` whenever an embedding call raises — during indexing,
log indexing **or** query encoding at search time. The exception is then re-raised unchanged, so
the caller's own error handling (and its own stderr message, e.g.
`[reindex] proj: failed to index bad.md: RuntimeError: boom`) is untouched; you will typically
see both lines.

| Field | Type | Meaning |
|---|---|---|
| `kind` | string | `documents` (indexing, log indexing, `add_file`/`add_folder`) or `query` (search-time query encoding) |
| `batch_size` | int | Number of texts in the failed batch (`1` for queries) |
| `model` | string | Embedding model name from `config.yaml` |
| `error_type` | string | Exception class name, e.g. `RuntimeError` |
| `error` | string | Exception message, truncated to 500 characters |

Deliberately **no** file path, project name or input text: the embedding layer does not know
what it is embedding, and query text is never persisted. Correlate with the surrounding
`[reindex] ...` stderr line when you need the file.

```json
{"ts":"2026-10-30T21:49:48.921Z","level":"ERROR","event":"embed_failure","pid":1696,"message":"embedding failed (kind=documents, batch_size=3, model=BAAI/bge-m3): RuntimeError: CUDA out of memory","kind":"documents","batch_size":3,"model":"BAAI/bge-m3","error_type":"RuntimeError","error":"CUDA out of memory"}
```

### `log_epoch_backfill` (level `INFO`)

Log chunks indexed by older versions only carry ISO-string timestamps, which ChromaDB cannot
range-filter. The first time-filtered `search_logs` on such a collection backfills numeric
`ts_start_epoch` / `ts_end_epoch` fields in place (once per collection per process). This event
is emitted **only when at least one record was updated** — a check that finds nothing to do is
silent.

| Field | Type | Meaning |
|---|---|---|
| `collection` | string | ChromaDB collection name, e.g. `rag_logs` (`<collection_prefix>_<project>`) |
| `records_checked` | int | Log chunks in the collection |
| `records_missing` | int | Chunks that had no numeric epoch fields |
| `records_updated` | int | Chunks that received them. `missing − updated` = legacy chunks whose timestamps don't parse; they stay "missing" on every run and are excluded from time-range queries. |
| `duration_ms` | float | Time of the whole backfill, one decimal, monotonic clock (never below `0.0`) |

```json
{"ts":"2026-10-30T22:35:57.508Z","level":"INFO","event":"log_epoch_backfill","pid":2052,"message":"backfilled epoch timestamps on 3/3 legacy log chunks in rag_logs (3 checked) in 116ms","collection":"rag_logs","records_checked":3,"records_missing":3,"records_updated":3,"duration_ms":115.9}
```

### `index_run` (level `INFO`, `WARNING` or `ERROR`)

One event per project indexed by the indexing pipeline, written when the project ends, whatever
the outcome. The pipeline runs for `rag-mcp index` / `python indexer.py`, the server's background
reindex and the `add_project` tool. The other indexing tools (`add_file`, `add_folder`,
`add_pattern`, `index_log_file`) do not use it and are recorded by their `tool_call` only. The
existing stderr lines (`[reindex] ...`, `Done ...`) are unchanged. The level is `INFO`, `WARNING`
when a file failed, and `ERROR` when the outcome is `rejected` or `error`.

| Field | Type | Meaning |
|---|---|---|
| `project` | string | Project name from `config.yaml` |
| `collection` | string | ChromaDB collection name, e.g. `rag_docs` |
| `reset` | bool | `true` for a `--reset` run |
| `outcome` | string | `ok`, `cancelled` (the reindex was cancelled), `rejected` (the collection stamp names another model, the stamp could not be written or the reset delete failed) or `error` (another exception, or a base path that does not exist) |
| `files_matched` | int | Paths matched by the project's patterns |
| `files_processed` | int | Files read and indexed without error, unchanged files included |
| `files_skipped` | int | Paths that are not files, PDFs with an up-to-date `.md` next to them, log files over 5 MB and files that cannot be read |
| `files_failed` | int | Files that failed, one `index_file_failure` each |
| `chunks` | int | Chunks written |
| `duration_ms` | float | Time of the whole project, one decimal, monotonic clock |
| `error_type` | string | **Only when an exception ended the run.** Exception class name, e.g. `StampMismatchError` |
| `error` | string | **Only when `outcome` is `rejected` or `error`.** The error message, truncated to 500 characters |

```json
{"ts":"2026-12-22T14:02:11.350Z","level":"WARNING","event":"index_run","pid":1,"run_id":"3f9c2a1b","component":"indexer","version":"1.2.1","message":"index run of docs: 42 files matched, 40 processed, 1 skipped, 1 failed, 120 chunks in 3512ms","project":"docs","collection":"rag_docs","reset":false,"outcome":"ok","files_matched":42,"files_processed":40,"files_skipped":1,"files_failed":1,"chunks":120,"duration_ms":3511.8}
```

### `index_file_failure` (level `WARNING`)

One event per file that could not be indexed while the project went on. The file's previous
chunks, if any, are left as they were.

| Field | Type | Meaning |
|---|---|---|
| `project` | string | Project name |
| `file` | string | Path of the file, relative to the project's `base_path` |
| `stage` | string | `index` (reading, chunking, embedding or writing the file) or `offset` (storing the byte offset of a log file after its chunks were written) |
| `error_type` | string | Exception class name |
| `error` | string | Exception message, truncated to 500 characters |

```json
{"ts":"2026-12-22T14:02:10.902Z","level":"WARNING","event":"index_file_failure","pid":1,"run_id":"3f9c2a1b","component":"indexer","version":"1.2.1","message":"failed to index guide.md in docs: RuntimeError: boom","project":"docs","file":"guide.md","stage":"index","error_type":"RuntimeError","error":"boom"}
```

### `index_prune` (level `INFO` or `ERROR`)

One event per `--prune` on a project whose collection exists, also when nothing was removed. The
level is `ERROR` when the prune was rejected.

| Field | Type | Meaning |
|---|---|---|
| `project` | string | Project name |
| `collection` | string | ChromaDB collection name |
| `outcome` | string | `ok`, or `rejected` when the collection stamp names another model |
| `files_checked` | int | Indexed files compared with the disk |
| `files_pruned` | int | Files whose chunks were removed because the file no longer exists |
| `duration_ms` | float | Time of the prune, one decimal, monotonic clock |
| `error_type` | string | **Only when `outcome` is `rejected`.** Exception class name |
| `error` | string | **Only when `outcome` is `rejected`.** The error message, truncated to 500 characters |

```json
{"ts":"2026-12-22T14:01:58.114Z","level":"INFO","event":"index_prune","pid":1,"run_id":"3f9c2a1b","component":"indexer","version":"1.2.1","message":"pruned 3 of 120 indexed files from docs in 45ms","project":"docs","collection":"rag_docs","outcome":"ok","files_checked":120,"files_pruned":3,"duration_ms":45.2}
```

---

## Counters

Every emitted event is also folded into **in-process counters**. They are exact for the process
that holds them, live in memory only, and reset when the process exits.

| Section | Counter | Meaning |
|---|---|---|
| `tool_calls` | `total` | Number of `tool_call` events, `ok` or `error` (one per tool implementation run — see *Nesting* above; `get_metrics` is never counted) |
| | `errors` | Number of `tool_call` events with `outcome == "error"` |
| | `unhandled` | Number of `tool_call` events with `error_type` set, i.e. exceptions that escaped a tool body. A subset of `errors`. |
| | `degraded` | Number of `ok` `tool_call` events with `degraded: true` |
| | `by_tool.<tool>.count` | Calls per tool, `ok` and `error` alike |
| | `by_tool.<tool>.total_duration_ms` / `avg_duration_ms` / `max_duration_ms` | Duration statistics per tool, over **all** calls. Note that error returns are usually sub-millisecond and pull the average down. |
| | `by_tool.<tool>.error_calls` | Calls with `outcome == "error"` — a misbehaving client (wrong project names, empty queries) or a failing store shows up here |
| | `by_tool.<tool>.unhandled_calls` | Calls whose exception escaped the tool body. A subset of `error_calls`. A non-zero value points at a server-side fault, not at the client. |
| | `by_tool.<tool>.degraded_calls` | **Successful** calls whose answer is incomplete (`degraded: true`). Can overlap `zero_result_calls`: a degraded search may find nothing. |
| | `by_tool.<tool>.zero_result_calls` | **Successful** calls (`outcome == "ok"`) that reported `result_count == 0` — a cheap "is search returning nothing?" signal. Errors are *not* counted here; `error_calls` and `zero_result_calls` are disjoint subsets of `count`. Ignore it for `compare_projects`, which always reports `0` (see `result_count` above). |
| `search_degraded` | `total` | Number of `search_degraded` events |
| | `by_stage` / `by_reason` | The same, split by stage and by reason |
| `embed_failures` | `total` | Number of `embed_failure` events |
| | `by_kind` | Split `documents` / `query` |
| | `by_error_type` | Split by exception class |
| `indexing` | `runs` | Number of `index_run` events |
| | `by_outcome` | The same, split by `outcome` |
| | `chunks_total` | Sum of `chunks` |
| | `file_failures.total` / `.by_stage` / `.by_error_type` | Number of `index_file_failure` events, and the same split by stage and by exception class |
| | `prunes` / `files_pruned_total` | Number of `index_prune` events, and the sum of `files_pruned` |
| `log_epoch_backfills` | `events` | Number of `log_epoch_backfill` events. Because only backfills that updated something emit, this is **"backfills with updates"**, not "checks performed". |
| | `records_updated_total` | Sum of `records_updated` |
| | `by_collection.<name>.events` / `.records_updated` | The same, per collection |

There are two ways to read them, and they answer different questions:

| | `get_metrics` MCP tool | `rag-mcp get_metrics` CLI |
|---|---|---|
| Source | **Live** counters of the running server process | **Replay** of the JSONL file from disk |
| Scope | This server process, since it started | Everything in the file: server *and* indexer runs, across restarts |
| Needs | A running server (it *is* the server) | Only the file — works when no server is running |
| Misses | Anything from other processes (e.g. an `rag-mcp index` embedding failure) | Anything not written to the file (file sink disabled/unwritable) |
| Extra block | `process` — `pid`, `run_id`, `started_at`, `uptime_seconds`, `stderr_dropped_events` | `file` — `path`, `exists`, `lines_total`, `lines_parsed`, `lines_skipped`, `first_ts`, `last_ts`, `process_count` (distinct `run_id` values, and distinct `pid` values for records written before `run_id` existed) |
| `source` value | `"live"` | `"jsonl_replay"` |

Both produce the same `tool_calls` / `search_degraded` / `embed_failures` / `indexing` / `log_epoch_backfills` sections with
identical semantics — they are computed by the same code from the same events — so the two
outputs can be diffed. A difference means "events from other processes" or "events that did not
reach the file", nothing else.

---

## `get_metrics` MCP tool

Returns the live counters of the server process as a pretty-printed JSON document. Takes no
parameters. Ask the assistant things like "show me the RAG server metrics" or "how many
embedding failures since the server started?".

```json
{
  "source": "live",
  "process": {
    "pid": 2550,
    "run_id": "3f9c2a1b",
    "started_at": "2026-10-31T22:13:31Z",
    "uptime_seconds": 812.4,
    "stderr_dropped_events": 0
  },
  "tool_calls": {
    "total": 4,
    "errors": 1,
    "unhandled": 0,
    "degraded": 0,
    "by_tool": {
      "search_logs": {
        "count": 4,
        "total_duration_ms": 32.2,
        "avg_duration_ms": 8.1,
        "max_duration_ms": 26.1,
        "error_calls": 1,
        "unhandled_calls": 0,
        "zero_result_calls": 1,
        "degraded_calls": 0
      }
    }
  },
  "search_degraded": {
    "total": 0,
    "by_stage": {},
    "by_reason": {}
  },
  "embed_failures": {
    "total": 1,
    "by_kind": {"query": 1},
    "by_error_type": {"RuntimeError": 1}
  },
  "indexing": {
    "runs": 0,
    "by_outcome": {},
    "chunks_total": 0,
    "file_failures": {"total": 0, "by_stage": {}, "by_error_type": {}},
    "prunes": 0,
    "files_pruned_total": 0
  },
  "log_epoch_backfills": {
    "events": 1,
    "records_updated_total": 3,
    "by_collection": {"rag_logs": {"events": 1, "records_updated": 3}}
  }
}
```

Calling `get_metrics` is **not itself counted or logged** as a `tool_call` — metrics reads would
otherwise inflate the numbers they report and fill the file with self-observations.

---

## `rag-mcp get_metrics` CLI

Replays the JSONL file and prints a report. Does not start the server, load any model or open
ChromaDB. Exit code is `0` even when the file does not exist yet.

```bash
rag-mcp get_metrics                    # human-readable report
rag-mcp get_metrics --json             # raw JSON, same sections as the MCP tool
rag-mcp get_metrics --file PATH        # replay a specific file (a copy, a rotated file, another machine's)
```

| Flag / variable | Effect |
|---|---|
| `--json` | Print the snapshot as JSON instead of the text report. |
| `--file PATH` | Replay this file. Highest priority. |
| `RAG_OBSERVABILITY_LOG_PATH` | Used when `--file` is absent. Same variable the server/indexer honour, so setting it once keeps writer and reader in sync. |
| *(neither)* | `<storage.path>/observability/events.jsonl`, resolved from `config.yaml` the same way the server does (`RAG_CONFIG_PATH` / `RAG_DATA_PATH` are honoured). |

Text report:

```
$ rag-mcp get_metrics
Event log : /tmp/obs-demo/events.jsonl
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

(This is the same session as the MCP tool example above, plus one `rag-mcp index` run in a second
process — hence `2 process(es)` and `Embed failures: 2` vs the tool's `1`.)

When some of the errors were exceptions that escaped a tool body, the line reads
`Tool calls: 4 (2 errors, 1 unhandled)`.

When the session has `search_degraded` events, a `Search degraded:` block with the number of
events, the degraded calls and the split by stage and reason appears after the tool table.

When the file has indexing events, an `Indexing:` block with the runs, chunks, file failures and
prunes, and the split by outcome and by failure stage, appears before the log-epoch backfills.

JSON report — identical sections, `file` instead of `process`:

```json
{
  "source": "jsonl_replay",
  "file": {
    "path": "/tmp/obs-demo/events.jsonl",
    "exists": true,
    "lines_total": 7,
    "lines_parsed": 7,
    "lines_skipped": 0,
    "first_ts": "2026-10-31T22:13:31.994Z",
    "last_ts": "2026-10-31T22:13:32.353Z",
    "process_count": 2
  },
  "tool_calls": { "...": "same shape as the MCP tool" },
  "search_degraded": { "...": "..." },
  "embed_failures": { "...": "..." },
  "indexing": { "...": "..." },
  "log_epoch_backfills": { "...": "..." }
}
```

Replay rules:

- Blank lines are ignored. Lines that are not valid JSON (e.g. a line truncated by a crash
  mid-write), not a JSON object, or have an unknown `event` are **skipped and counted** in
  `lines_skipped` — never fatal, so a file from a newer version with extra event types still
  replays.
- A valid JSON line whose **counted fields** have the wrong type is also **skipped and counted** in
  `lines_skipped`; nothing from it is counted. The counted fields and their types:

  | Event | Field | Must be |
  |---|---|---|
  | `tool_call` | `tool`, `outcome` | string |
  | `tool_call` | `duration_ms` | finite number |
  | `tool_call` | `result_count` | non-negative integer |
  | `embed_failure` | `kind`, `error_type` | string |
  | `log_epoch_backfill` | `collection` | string |
  | `log_epoch_backfill` | `records_updated` | non-negative integer |

  `true` / `false` are not numbers here, numeric strings such as `"12"` are not numbers, and
  `NaN` / `Infinity` are not finite. A missing or `null` field keeps its default: `"?"` for the
  strings, `0` for `duration_ms` and `records_updated`, `"ok"` for `outcome`, and "not a
  zero-result call" for `result_count`. Other fields (`params`, `message`, `error`, ...) are not
  checked.
- A **negative** `duration_ms` is counted as `0`, not skipped: files written before durations used
  a monotonic clock can contain them (a system clock change during a call).
- `tool_call` records without an `outcome` field (written by versions that predate it) replay as
  `ok`, as do unknown `outcome` values from a newer writer — so an old file and a new binary, or
  vice versa, still agree on `count`; only `error_calls` is `0` for the old records.
- `tool_call` records without `error_type`, written before it existed, replay as handled errors,
  so `unhandled_calls` is `0` for them.
- `tool_call` records without `degraded` replay as complete answers.
- A missing file prints `(file not found — nothing has been logged yet)` and all-zero counters.
- Replaying never touches the live counters of any process.

---

## Privacy, retention, limitations

- **What is persisted.** Tool parameters (`query` cut to 100 characters, every other text value,
  such as project names, file paths and patterns, cut to 500 characters), tool error texts (`error`, truncated to 500 chars — they repeat
  the project/file names already in `params`, nothing more), embedding error messages (truncated
  to 500 chars), collection names, timings. Never document content, never query embeddings, and `embed_failure` carries no
  file/project/query context at all. Treat the file like any other application log: it lives
  next to the index data and is not redacted.
- **No rotation.** The file grows without bound. Truncate or rotate it externally
  (`logrotate`, a scheduled task, or simply delete it — the next event recreates it). Counters in
  a running server are unaffected by truncating the file.
- **No cross-process locking.** Each event is one `write()` of one line in append mode; the
  server and indexer may append concurrently. On Linux/macOS this is safe for lines well under
  the page size (ours are a few hundred bytes). A crash mid-write can leave one truncated line,
  which the replay skips.
- **Counters are not persisted.** Restarting the server resets the MCP tool's numbers; use the
  CLI for history.
- **Not a metrics endpoint.** There is no `/metrics`, no push, no sampling. If you need
  Prometheus-style scraping later, the JSONL file is the thing to feed it from.

---

## Recipes

```bash
# Follow tool calls as they happen (server stderr in Docker)
docker logs -f rag-mcp 2>&1 | grep '"event":"tool_call"'

# All embedding failures, newest first, with jq
tac ~/.local/share/rag-mcp/observability/events.jsonl | jq -c 'select(.event=="embed_failure") | {ts,kind,error_type,error}'

# Slowest 10 tool calls
jq -c 'select(.event=="tool_call") | [.duration_ms,.tool,.params]' events.jsonl | sort -rn | head

# Calls that returned nothing (successful but empty — errors are excluded)
jq -c 'select(.event=="tool_call" and .outcome=="ok" and .result_count==0) | {ts,tool,params}' events.jsonl

# Failed calls, newest first
tac events.jsonl | jq -c 'select(.event=="tool_call" and .outcome=="error") | {ts,tool,error}'

# Exceptions that escaped a tool body (server-side faults)
jq -c 'select(.event=="tool_call" and .error_type) | {ts,tool,error}' events.jsonl

# Collections a search skipped, and why
jq -c 'select(.event=="search_degraded") | {ts,tool,stage,collection,reason}' events.jsonl

# Which tools fail most, and how
jq -r 'select(.event=="tool_call" and .outcome=="error") | "\(.tool)\t\(.error)"' events.jsonl | sort | uniq -c | sort -rn | head

# Which processes wrote to the file, and how many lines each
jq -r .pid events.jsonl | sort | uniq -c

# Snapshot the counters for a bug report
rag-mcp get_metrics --json > metrics-$(date +%F).json
```
