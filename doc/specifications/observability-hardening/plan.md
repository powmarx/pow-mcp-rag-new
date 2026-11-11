# Plan: observability hardening

Status: **proposed, nothing implemented.** Assessment of the observability layer on 2026-11-06,
revised the same day after a second, deeper review (see [Review log](#review-log) at the end for
what changed and why). Items are ordered by priority. IDs (`P0-1`, `P1-2`, ...) are what commits
and PRs should reference.

## Scope assessed

| Area | Files |
|---|---|
| Core | `src/rag_mcp/observability.py` (events, counters, replay, text report) |
| Emitters | `tools/helpers.py` (`ToolCall`), `embedding_generator.py`, `chroma_store.py` (`backfill_log_epochs`) |
| Readers | `tools/metrics.py` (`get_metrics`), `cli.py` (`rag-mcp get_metrics`) |
| Wiring | `server.py`, `_server.py`, `indexer.py`, `_indexer.py`, `Dockerfile`, `docker/entrypoint.sh`, `docker-compose.yml` |
| Not instrumented but relevant | `tools/search.py`, `reranker.py`, `indexing_pipeline.py`, `log/log_indexer.py`, `file_reader.py`, `pdf_*.py` |
| Docs / tests | `doc/OBSERVABILITY.md`, `tests/observability/*`, `doc/specifications/tool-call-outcome/plan.md` |

## How findings were checked

| Mark | Meaning |
|---|---|
| **[reproduced]** | A script ran against the code in `.venv` and showed the behaviour. |
| **[confirmed]** | Established from library source or deployment files, not from this repo's logic alone. |
| **[read]** | From reading the code only. Not run. |
| **[not reproduced]** | A script tried to show it and could not. Kept only as a low-priority hardening. |

Baseline: `python -m pytest tests/observability -q` gives **242 passed** (6 s). The full suite
(`tests/mcp_tools`, `tests/packaging`, `tests/server`, `tests/log`) was **not** run.

## Summary

The design is sound: stdlib only, one JSON line per event, one counter class shared by the live
and replay paths, and a `ToolCall` helper plus a static guard test that make "every return emits
exactly once" checkable. The main problems are that the layer can break the code it observes
(P0-1), cannot see the failures that matter most (P0-2, P0-3), and reports a few wrong or
misleading numbers (P1). Enhancements (P2, P3) are mostly about attributing latency and covering
indexing.

| Priority | Meaning | Items |
|---|---|---|
| **P0** | Observability breaks behaviour, or hides real failures. | 3 |
| **P1** | Wrong or misleading data in events and counters. | 4 |
| **P2** | Missing signals that make diagnosis slow. | 8 |
| **P3** | Hardening and deployment-specific extras. | 7 |

Items that change something a client or an existing test can see are flagged **[contract
change]**. They need an explicit yes before implementation.

---

## P0 — fix first

### P0-1. `emit()` can raise into the caller [reproduced]

- **Where:** `observability.emit()`. Only the file write is wrapped (`except OSError`).
  `_counters.ingest(record)` and `print(line, file=sys.stderr)` are not.
- **Evidence:** with a `sys.stderr` whose `write` raises `BrokenPipeError`,
  `log_tool_call_event(...)` raises `BrokenPipeError`. `ToolCall.ok/error` log before
  `return text`, so the tool call fails. FastMCP turns that into an error result whose text is
  just `[Errno 32] Broken pipe`, which tells the client nothing about the cause.
- **Second effect:** `EmbeddingGenerator._encode` calls `log_embed_failure_event` inside its
  `except` block before `raise`. If logging raises, the original embedding exception is
  replaced by the logging exception.
- **Related risk [read, unproven]:** a blocked stderr (client does not drain the pipe, pipe
  full) makes `print` block rather than raise, which would hang the tool call. This is the
  more plausible real-world form of the same problem and is not covered by a try/except.
  P2-7 (a stderr off-switch) is the mitigation; confirm with a test that fills a pipe before
  deciding whether it needs more.
- **Fix:** in `emit()`, wrap the stderr write and the counter ingest in
  `try/except Exception`. On the first stderr failure, stop writing to stderr for the rest of
  the process and record one `WARNING`-style line in the file sink (stderr cannot report its
  own failure). An ingest failure is swallowed and counted in an internal `dropped_events`
  field of the snapshot.
- **Done when:** (a) a test with a raising `sys.stderr` shows the tool still returns its text;
  (b) a test with a raising `ingest` shows the same; (c) a test shows `_encode` re-raises the
  original exception when logging fails; (d) the file sink still receives the event in (a).
- **Effort:** S.

### P0-2. Exceptions that escape a tool body leave no trace [confirmed]

- **What happens today:** `ToolCall` emits only from `.ok()` / `.error()`. In `mcp` 1.29.0,
  `FastMCP` wraps a tool exception in `ToolError("Error executing tool X: ...")` and the
  low-level `call_tool` handler converts any exception into a `CallToolResult(isError=True)`
  carrying `str(e)`. Neither layer logs. So the client sees an error result, and on the server
  there is **no event, no counter, and no traceback anywhere**.
  (The earlier `tool-call-outcome` plan and `doc/OBSERVABILITY.md` call this an "MCP protocol
  error". That is inaccurate; fix the wording when the docs are touched.)
- **Example:** `search_docs` calls `_ctx.store.list_collections()` outside any `try`
  (`ChromaStore.list_collections` has none either). A ChromaDB failure there is invisible.
- **Why P0:** these are the genuine server faults. Everything the layer reports today is
  mostly client-input errors, so the most important failure class is the one not counted.
- **A design already exists:** `tool-call-outcome/plan.md` "Part 4" proposes a
  `guard_tool(tool_name)` decorator that binds arguments with `inspect.signature` and re-raises.
  This plan builds on it rather than replacing it, with two corrections:
  1. *"No double-emission risk" is not fully right.* Nested implementations
     (`find_function`, `compare_projects` call `_search_docs_sync`) would each emit when the
     inner one raises. That matches how nested calls already behave on success (each
     implementation emits), so keep it, but state it and test it.
  2. *Params from the bound arguments and `call` from the body are two sources of truth.*
     Instead, have `ToolCall.__init__` register itself in a `contextvars.ContextVar`
     (current call) with an `emitted` flag set by `.ok()` / `.error()`. The decorator, on an
     exception, reads the current call, skips if `emitted`, otherwise emits the error with
     the call's own `params` and `start_time`, then resets the context var in `finally`.
     This also removes the need for `test_guard_does_not_emit_when_body_already_did` to rely
     on argument binding, and it is the same mechanism P2-4 (parent/child call ids) needs, so
     build it once.
- **Event change:** add `error_type` to `tool_call` (only on `outcome="error"` from an escaped
  exception, absent for returned error texts) and an `unhandled_calls` counter per tool and in
  `tool_calls`, so returned error texts and escaped exceptions can be told apart.
- **Also:** log the traceback to stderr once per event (truncated), since nothing else will.
- **Done when:** a test makes `store.list_collections` raise and asserts (a) the exception
  still propagates, (b) exactly one `tool_call` with `outcome="error"` and
  `error_type="RuntimeError"`; a test for a nested raise asserts one event per implementation;
  the static guard test (`test_tool_call_outcomes.py`, requires `call = ToolCall(...)` as the
  first statement and every `return` through `call.ok/error`) stays green.
- **Effort:** M.

### P0-3. Failures are reported as empty or client-error results [read]

Split in two on purpose: (a) adds visibility and changes nothing a client sees; (b) changes
returned text and needs a decision.

**What is wrong**

- `search_docs`: `except Exception: continue` around `client.get_collection(...)` and around
  `collection.query(...)`. If every collection fails, the result is `No results found for
  query`, `outcome="ok"`, `result_count=0`. That lands in `zero_result_calls`, the metric
  documented as "is search returning nothing?". The same pattern exists in
  `search_hex_pattern` and `find_variable`.
- `ChromaStore.get_collection` is `except (ValueError, Exception): return None`. Any ChromaDB
  failure (locked, corrupt, unreachable remote) is returned as "not found", so
  `search_docs(project="x")` answers `Error: Project 'x' not found` and the event is a
  client-input error. This also weakens decision D2 of `tool-call-outcome` (errors are
  "nearly all client-input errors"): part of why that holds is this masking.
  In chromadb 1.5.9 a missing collection raises `chromadb.errors.NotFoundError`, which is
  **not** a `ValueError` [reproduced], so the code can catch exactly that and let the rest
  through.
- Reranker failure: `print(..., file=__import__("sys").stderr)`. Free text, not counted. A
  permanently broken reranker silently degrades ranking for every query.
- `search_logs` already collects per-collection errors into `errors` — a local precedent.

**(a) Visibility, no client-visible change**

1. New event `search_degraded` (level `WARNING`, see P2-7): `tool`, `stage`
   (`get_collection` | `collection_query` | `rerank`), `collection`, `error_type`, `error`.
   Emit it from each swallowed `except` (the `continue` / fallback behaviour stays).
2. `degraded_calls` counter per tool: calls that finished `ok` but had at least one failed
   stage. Needs the `ToolCall` to carry a `degraded` flag set by the event helper, via the
   same context var as P0-2.
3. `ChromaStore.get_collection`: narrow to `NotFoundError`; other exceptions propagate to the
   P0-2 guard. This does change behaviour only for a broken ChromaDB, which today is already
   wrong.

**(b) Behaviour change [contract change]**

If **all** targeted collections failed, return `call.error(...)` instead of
`No results found`. The tool-call-outcome plan states "tool return texts unchanged
byte-for-byte (casepack suite enforces)", and `tests/mcp_tools` is casepack-driven, so this
needs an explicit decision and a new error text. Recommended: do it, but as a separate PR from
(a).

- **Done when (a):** one of two collections raising yields `ok` plus one `search_degraded`
  event and `degraded_calls == 1`; a raising `rerank` yields `search_degraded(stage="rerank")`
  and the original ordering; a ChromaDB error other than `NotFoundError` in `get_collection`
  is no longer reported as "not found".
- **Done when (b):** all collections raising yields `outcome="error"` with the new text.
- **Effort:** (a) M, (b) S.

---

## P1 — wrong or misleading data

### P1-1. Durations use the wall clock [reproduced]

- **Where:** `ToolCall.__init__` stores `time.time()`; `log_tool_call_event` and
  `log_log_epoch_backfill_event` subtract it.
- **Evidence:** a `start_time` 5 s in the future gives `duration_ms = -5000.0`. A clock step
  during a call gives negative or inflated durations that corrupt `total`, `avg` and `max`.
- **Compatibility constraint (missed in the first draft):** dozens of call sites in
  `tests/observability` (at least six test files) call `log_tool_call(...)` / `log_tool_call_event(...)` with a
  `time.time()` start (for example `time.time() - 0.05`), and
  `test_duration_is_measured_from_start_time` asserts `duration_ms >= 50`. The documented
  contract is "`start_time` is a `time.time()` value". Do not change that parameter's meaning.
- **Fix:** keep `start_time` (wall clock) on the public functions, clamp the computed duration
  to `>= 0`, and add an optional keyword `duration_ms` that wins when given. `ToolCall` stores
  `time.perf_counter()` at entry and passes `duration_ms` itself. Same for the backfill event.
- **Done when:** a test with a future `start_time` shows `duration_ms == 0.0`; a `ToolCall`
  test with `time.time` monkeypatched to jump backwards still yields a positive duration;
  all existing tests pass unchanged.
- **Effort:** S.

### P1-2. Replay crashes on a valid JSON line with a wrong-typed field [reproduced]

- **Where:** `_Counters.ingest`: `float(record.get("duration_ms") or 0.0)` and
  `int(record.get("records_updated") or 0)`.
- **Evidence:** `{"event":"tool_call","tool":"x","duration_ms":"abc"}` makes
  `aggregate_events_from_log` raise `ValueError`. The doc says replay is "never fatal"; only
  `JSONDecodeError` is caught. The CLI is what people run when something is already wrong.
- **Fix:** in the replay loop, catch `(TypeError, ValueError)` around `ingest` and count the
  line as skipped. Also guard the same conversions in `ingest` itself so the live path cannot
  raise (P0-1 covers the live path at the `emit` level; this is defence in depth).
- **Done when:** a file with `"duration_ms":"abc"`, `"result_count":"x"` and
  `"records_updated":[]` replays with those lines in `lines_skipped` and the rest counted.
- **Effort:** S.

### P1-3. Only `query` is bounded; other parameters are written as received [reproduced] [contract change]

- **Where:** `_sanitize_params` truncates only `query`; `_format_params` builds `message` from
  `repr` of every other value.
- **Evidence:** a 5,000-character `pattern` produced a 5,043-character `message` and a
  5,000-character `params.pattern`.
- **Why it matters:** log bloat and noisy stderr; and the file persists whatever a caller
  passes, including a secret pasted into a path or pattern. (An earlier draft also claimed it
  breaks append atomicity. That is not established and is dropped: for regular files the
  limit is not the "few hundred bytes" assumed in the doc.)
- **Contract:** `doc/OBSERVABILITY.md` says params are logged "as received" with only `query`
  truncated, and `test_query_is_truncated_to_100_chars_other_params_untouched` asserts a
  250-character `project` is untouched. Both must change together with the code.
- **Trade-off to decide:** paths are the most useful params when debugging and are often
  longer than 200 characters. Suggested limits: `query` 100 (unchanged), every other string
  500, `message` built from the already-truncated values, and no whole-line cap (a cap that
  drops fields would break the "one record, one schema" property). Mark truncated values with
  the same `...` suffix as `query`.
- **Effort:** S plus doc and test updates.

### P1-4. A process is identified only by `pid`; `process_count` is wrong in Docker [confirmed]

- **Evidence:** the image runs `ENTRYPOINT entrypoint.sh` which ends in `exec "$@"`, and
  `server-http` runs `python server.py --http` with `restart: unless-stopped`. The server is
  therefore PID 1 on every container start, and `process_count = len(set(pids))` reports `1`
  for a file spanning any number of restarts. PIDs are also reused over time on any OS.
- **Fix:** add `run_id` (random 8-hex, generated at first `emit` or `configure()`),
  `component` (`server` | `indexer`, set by `configure()`) and `version` to the envelope.
  Replay counts distinct `run_id`, falling back to `pid` for old records. Add `run_id` to the
  live `process` block.
- **Done when:** two simulated runs with the same `pid` and different `run_id` replay as
  `process_count == 2`; old records without `run_id` still replay.
- **Effort:** S.

---

## P2 — enhancements

### P2-1. No stage timings inside a search
`tool_call` has one `duration_ms`. A slow `search_docs` cannot be attributed to model load,
query encoding, vector query or reranking. Add optional `stages` (ms per stage: `ensure_model`,
`encode`, `query`, `rerank`) and `cold_start: true` when the call triggered a lazy model load,
which explains the first-call outlier in `max_duration_ms`.

### P2-2. Indexing is not observable beyond `embed_failure`
`indexing_pipeline.py` reports per-file failures, progress and cancellation with free-text
`print`. The indexer is a separate process and its only structured event is `embed_failure`,
which by design has no file or project. Add `index_run` (project, files, chunks, skipped,
failed, duration, cancelled), `index_file_failure` (project, relative path, `error_type`,
truncated `error`) and `index_prune` (count). This is the highest-value item in P2.

### P2-3. Model lifecycle and reranker events
Embedding and reranker loads are printed (`[startup] Embedding model loaded in ...ms`) and not
counted. Add `model_load` (kind, model, `duration_ms`, outcome) and rerank timing/failure
(failure is covered by P0-3).

### P2-4. Nested calls cannot be tied to the client request
`find_function`, `compare_projects`, `search_code`, `search_specs` call `_search_docs_sync`,
which emits its own `search_docs` events, so `tool_calls.total` counts implementations, not
client requests, and `search_specs` / `search_code` never appear by name. Use the context var
introduced in P0-2: the outermost `ToolCall` sets `call_id`; nested ones record `parent_id` and
`entry_tool`. Counters can then expose `client_requests` (events without a parent) next to
`total`. Depends on P0-2.

### P2-5. No rotation or retention
`_write_file_line` appends forever. Size check: a `tool_call` line is about 450 bytes (the
example in the doc), so 100,000 calls is roughly 45 MB, and replay streams the file line by
line. That is not urgent, so this was demoted from P1. When done: size-based rotation (for
example 10 MB, keep 5) with `RAG_OBSERVABILITY_MAX_BYTES` / `RAG_OBSERVABILITY_BACKUPS`, and
replay of rotated files. Cross-process caveat: the server and indexer both write, and renaming
an open file fails on Windows. Either rotate only at process start, or skip and retry on
failure. The cheapest alternative is to keep documenting external rotation.

### P2-6. Counters are all-time per process, with no extra dimensions
Add: `last_call_ts` and `last_error` per tool, a latency histogram (or exact percentiles at
replay time) computed over `ok` calls only (averages are already skewed by sub-millisecond
validation errors, documented as D4), `by_project` for calls that carry a `project`, and
`--since` / `--until` / `--tool` on the CLI replay. Treat each as optional; ship the ones a
real user asks for.

### P2-7. Levels and sink control
Only `INFO` and `ERROR` exist, and every event goes to both sinks with no off-switch. Add
`WARNING` (used by P0-1, P0-3), `RAG_OBSERVABILITY_LEVEL`, and `RAG_OBSERVABILITY_STDERR=0|1` /
`RAG_OBSERVABILITY_FILE=0|1`. A busy client shows one JSON line per call in its MCP log panel,
and the blocked-pipe risk in P0-1 is mitigated by being able to turn stderr off.

### P2-8. Unstructured stderr is mixed with JSON
Many modules still `print` with inconsistent prefixes (`[error]`, `[warning]`, `WARNING:`,
`[search_logs] Error ...`, `[remove_project] Error deleting collection`). A consumer that parses
stderr line by line must tolerate non-JSON lines. Emit an event **in addition to** the existing
print for `file_reader.py`, `pdf_extractor.py`, `pdf_converter.py`, `log/log_indexer.py`,
`tools/logs.py`, `tools/management.py`. Replacing the prints is a compatibility risk: the docs
and some tests quote them (for example `[reindex] proj: failed to index bad.md: RuntimeError:
boom`).

---

## P3 — hardening and deployment-specific

| ID | Item | Note |
|---|---|---|
| P3-1 | One `stderr.write(line + "\n")` under a lock | `print` does two writes (text, then newline) [reproduced], so interleaving across threads is possible in principle. **[not reproduced]**: 8 threads x 3,000 events to a real pipe gave 24,000 parseable lines and 0 broken ones. Cheap and safe, but not a defect until shown. Demoted from P1. |
| P3-2 | Prometheus / OpenTelemetry export | `get_metrics` is JSON only. The snapshot maps to Prometheus text exposition. Ship as an optional extra, not a core dependency (the design is stdlib only). |
| P3-3 | `/health` (and maybe `/metrics`) in HTTP mode | `--http` binds `0.0.0.0` and compose has no healthcheck. Decide on auth before exposing metrics. |
| P3-4 | One `configure_from_config()` for all entry points | The same two lines are duplicated in `server.py`, `_server.py`, `indexer.py`, `_indexer.py`. Do this before adding settings in P1-4, P2-5, P2-7, or the four copies drift. |
| P3-5 | Cheaper file sink | The file is opened and `mkdir`'d on every event. After a failure the writer retries on every event although the warning says "file sink disabled"; make the message and behaviour agree. |
| P3-6 | File permissions and query redaction | The log holds queries and absolute paths with default permissions. Create it `0600` on POSIX; optionally `RAG_OBSERVABILITY_REDACT_QUERIES=1` to store a hash and length. |
| P3-7 | Windows concurrent-append check | The doc's "safe" claim is stated for Linux/macOS. Run a two-process stress test on Windows or document it as unverified. |

### Side findings (outside the observability code)

- `docker-compose.yml`, service `server`: the volume reads `- -rag-mcp-new-pip-data:/app/data`
  (extra leading `-`), unlike the other services. That is not the shared named volume and a
  name starting with `-` is not valid, so this service would not share the data volume (or the
  event log). [read]
- `tools/search.py` `_search_code_sync` decides "no results" by testing for the substring
  `"No results"` in the already-formatted text. A result chunk that itself contains that phrase
  (common in docs and code comments) makes the whole header or source half disappear from the
  answer. Also the reason `search_code` has no event of its own. Fix with a structured
  `(count, text)` return from `_search_docs_sync`. [read; not reproduced]

---

## Suggested delivery

| Step | Items | Notes |
|---|---|---|
| 0 | Baseline | Run the full suite once before touching code (only `tests/observability`, 242 passed, was run for this plan). |
| 1 | P0-1, P1-1, P1-2 | `observability.py` and `helpers.py` only. Additive; all existing tests unchanged. One PR. |
| 2 | P0-2 | Adds the `ContextVar` current-call mechanism, `error_type`, `unhandled_calls`. Correct the "protocol error" wording in `doc/OBSERVABILITY.md` (and its bundled copy via `scripts/sync_package_data.py`; `test_docs.py` enforces that they match). |
| 3 | P0-3 (a) | Reuses step 2's context var for `degraded`. Includes the `NotFoundError` narrowing. |
| 4 | P0-3 (b) | Separate PR; needs the contract decision and casepack updates. |
| 5 | P1-3, P1-4 | P1-3 changes a documented contract and one test. P1-4 adds envelope fields. Do P3-4 just before, so the new settings have one home. |
| 6 | P2 | Independent of each other except P2-4 (needs step 2). P2-2 first. |
| 7 | P3 | On demand. |

## Compatibility rules for every step

- Replay keeps accepting old files: new fields optional, unknown events and values skipped or
  treated as `ok` (decision D5 of `tool-call-outcome`).
- `get_metrics` snapshot keys only grow; no existing key changes meaning.
- `get_metrics` stays unlogged as a `tool_call`.
- Tool return texts stay byte-for-byte the same unless the item is marked **[contract
  change]** and approved.
- Public signatures of `log_tool_call` and `log_tool_call_event` keep working with a
  `time.time()` start (P1-1).
- New events get a section in `doc/OBSERVABILITY.md` and cases in `tests/observability/`.
- The static `ToolCall` guard test must stay green; P0-2 extends it, it does not bypass it.

## Not verified

- The full test suite, Windows concurrent writes (P3-7), and the blocked-stderr-pipe hang
  (P0-1) were not run.
- The cost of the per-event file open (P3-5): no benchmark.
- That `search_code` drops a half on a phrase match (side finding): read only.

---

## Review log

Second pass on 2026-11-06. What changed from the first draft, and why.

| Change | Reason |
|---|---|
| P0-2: "MCP protocol error" replaced by "error result, no log, no traceback"; design reconciled with `tool-call-outcome` Part 4 and moved to a context var | Read `mcp` 1.29.0: tool exceptions become `CallToolResult(isError=True)` and are not logged. First draft ignored the existing Part 4 design and its nested-call blind spot. |
| P0-3 split into (a) visibility and (b) behaviour change; added the `get_collection` masking | First draft changed returned text without noting that tool texts are pinned by casepack tests. Masking found while checking what "project not found" really means; `NotFoundError` is not a `ValueError` in chromadb 1.5.9. |
| P0-1: fixed the self-contradicting "warn to the file sink" wording; added the blocked-pipe risk | First draft could not explain where to report a stderr failure. |
| Old P1-1 (clock): added the 40-call-site test constraint | Changing the `start_time` meaning would break the existing tests and the documented contract. |
| Old P1-3 (stderr interleaving): demoted to P3-1 | Labelled "verified" but only the two-write behaviour was. A 24,000-event, 8-thread pipe test produced no broken line. |
| Old P1-4 (param bounds), now P1-3: marked contract change; dropped the atomicity argument; no whole-line cap | It contradicts a documented behaviour and an existing test. The atomicity claim was unsupported. A line cap would break the fixed schema. |
| Old P1-5 (rotation), now P2-5: demoted | About 450 bytes per event; growth is slow and replay streams. |
| Old P1-6 (PID), now P1-4: "very likely" became confirmed | `entrypoint.sh` ends in `exec "$@"`. |
| Old P1-7 (call correlation), now P2-4: demoted and made dependent on P0-2 | It is an enhancement, not wrong data. The real defect found there (substring match) moved to side findings. |
| P2 per-project and percentile items merged into P2-6; P2-8 now says "emit in addition to" the prints | Fewer speculative items; replacing prints would break docs and tests that quote them. |
| Added baseline (242 passed) and a step 0 | The first draft had no known-green starting point. |

Old to new IDs: P1-1 to P1-1, P1-2 to P1-2, P1-3 to P3-1, P1-4 to P1-3, P1-5 to P2-5,
P1-6 to P1-4, P1-7 to P2-4. P0 items keep their numbers. In P2, stage timings, indexing and
model events keep P2-1 to P2-3; old P2-4 (windows, percentiles) and old P2-6 (per-project) are
merged into P2-6; old P2-5 (levels) is now P2-7; old P2-7 (unstructured stderr) is now P2-8.
