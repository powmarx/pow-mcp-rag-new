# Plan: observability hardening

Status: **P0-1, P1-1 and P1-2 implemented. All other items are proposed, not implemented.**
Assessment of the observability layer on 2026-11-06, reviewed again on 2026-11-06 and on
2026-12-18 against the code after step 1 (see [Review log](#review-log)). Items are ordered by
priority. IDs (`P0-1`, `P1-2`, ...) are what commits and PRs should reference. From this
version on, IDs are not renumbered: a new item gets the next free number.

## Scope assessed

| Area | Files |
|---|---|
| Core | `src/rag_mcp/observability.py` (events, counters, replay, text report) |
| Emitters | `tools/helpers.py` (`ToolCall`), `embedding_generator.py`, `chroma_store.py` (`backfill_log_epochs`) |
| Readers | `tools/metrics.py` (`get_metrics`), `cli.py` (`rag-mcp get_metrics`) |
| Wiring | `server.py`, `_server.py`, `indexer.py`, `_indexer.py`, `Dockerfile`, `docker/entrypoint.sh`, `docker-compose.yml` |
| Not instrumented but relevant | `tools/search.py`, `tools/documents.py`, `tools/logs.py`, `reranker.py`, `indexing_pipeline.py`, `log/log_indexer.py`, `file_reader.py`, `pdf_*.py` |
| Docs / tests | `doc/OBSERVABILITY.md`, `tests/observability/*`, `doc/specifications/tool-call-outcome/plan.md` |

## How findings were checked

| Mark | Meaning |
|---|---|
| **[reproduced]** | A script ran against the code in `.venv` and showed the behaviour. |
| **[confirmed]** | Established from library source or deployment files, not from this repo's logic alone. |
| **[read]** | From reading the code only. Not run. |
| **[not reproduced]** | A script tried to show it and could not. Kept only as a low-priority hardening. |
| **[implemented]** | Built and covered by tests. The item describes what was built, which can differ from the original proposal. |

Baseline: `python -m pytest tests/observability -q` gives **378 passed** on 2026-12-18 (242
on 2026-11-06, before step 1). The full suite (`tests/mcp_tools`, `tests/packaging`,
`tests/server`, `tests/log`) was **not** run for this plan.

## Summary

The design is sound: stdlib only, one JSON line per event, one counter class shared by the live
and replay paths, and a `ToolCall` helper plus a static guard test that make "every return emits
exactly once" checkable. Step 1 (P0-1, P1-1, P1-2) stopped the layer from raising into the code
it observes and made the numbers robust to clock steps and damaged files. What remains: a
stderr pipe that nobody reads still hangs the server (P0-4), the layer cannot see the failures
that matter most (P0-2, P0-3), and a few numbers are wrong or misleading (P1-3, P1-4).
Enhancements (P2, P3) are mostly about attributing latency and covering indexing.

| Priority | Meaning | Items | Implemented |
|---|---|---|---|
| **P0** | Observability breaks behaviour, or hides real failures. | 4 | 1 |
| **P1** | Wrong or misleading data in events and counters. | 4 | 2 |
| **P2** | Missing signals that make diagnosis slow. | 8 | 0 |
| **P3** | Hardening and deployment-specific extras. | 7 | 0 |

Items that change something a client or an existing test can see are flagged **[contract
change]**. They need an explicit yes before implementation.

---

## P0 — fix first

### P0-1. `emit()` can raise into the caller [reproduced] [implemented]

- **Problem as found:** only the file write in `emit()` was guarded (`except OSError`). With a
  `sys.stderr` whose `write` raises `BrokenPipeError`, `log_tool_call_event(...)` raised.
  `ToolCall.ok/error` log before `return text`, so the tool call failed and FastMCP returned
  `Error executing tool <name>: [Errno 32] Broken pipe`, which tells the client nothing. In
  `EmbeddingGenerator._encode`, a logging failure inside the `except` block replaced the
  original embedding exception.
- **What was built:**
  - Each step of `emit()` (counter update, serialisation, stderr write, file append) is guarded
    on its own, so one failing step neither raises nor stops the others. Only `Exception` is
    swallowed, so `KeyboardInterrupt` and `SystemExit` still propagate.
  - The first failure of each kind is reported once on stderr as `[observability] WARNING: ...`
    (`_warn_once`). `configure()` re-arms the warnings.
  - The public `log_*_event` helpers are wrapped by `_never_raises`: bad arguments drop the
    event and report it once instead of raising.
  - Serialisation falls back to `_json_safe` (circular references, non-string keys, deep
    nesting, objects whose `str` raises), so `params` stays an object.
  - A missing `sys.stderr` never falls back to stdout, which is the JSON-RPC channel in stdio
    mode. The file is written with `errors="backslashreplace"`, so a lone surrogate from a
    client cannot fail the line.
- **Differences from the original proposal:** no warning is written to the file sink and there
  is no `dropped_events` counter. A stderr failure is reported on stderr itself, best effort,
  so the warning is usually lost when stderr is the broken sink. `dropped_events` comes back in
  P0-4.
- **Tests:** `tests/observability/test_emit_never_raises.py` (19 tests), including
  `test_real_tool_returns_its_text_with_broken_stderr` and
  `test_encode_reraises_original_exception_when_logging_is_broken`.
- **Still open:** a stderr pipe that blocks instead of raising. See P0-4.

### P0-2. Exceptions that escape a tool body leave no trace [confirmed]

- **What happens today:** `ToolCall` emits only from `.ok()` / `.error()`. In `mcp` 1.29.0,
  `Tool.run` raises `ToolError("Error executing tool X: ...")` and the low-level `call_tool`
  handler turns any exception into a `CallToolResult(isError=True)` carrying `str(e)`. None of
  `Tool.run`, `ToolManager.call_tool`, `FastMCP.call_tool` or `Server._make_error_result` logs.
  So the client sees an error result, and on the server there is **no event, no counter and no
  traceback anywhere**. `doc/OBSERVABILITY.md` (and its bundled copy) and the
  `tool-call-outcome` plan called this an "MCP protocol error". The wording was corrected on
  2026-12-18.
- **Example:** `search_docs` calls `_ctx.store.list_collections()` outside any `try`
  (`search.py:77`, and `ChromaStore.list_collections` has none either). The same call is
  unguarded in `find_function` (`search.py:262`), `search_hex_pattern` (`:322`) and
  `find_variable` (`:429`). A ChromaDB failure there is invisible.
- **Why P0:** these are the genuine server faults. Everything the layer reports today is
  mostly client-input errors, so the most important failure class is the one not counted.
- **A design already exists:** `tool-call-outcome/plan.md` "Part 4" proposes a
  `guard_tool(tool_name)` decorator that binds arguments with `inspect.signature` and re-raises.
  This plan builds on it, with three corrections:
  1. *"No double-emission risk" is not fully right.* Nested implementations (`find_function`,
     `compare_projects` and `search_code` call `_search_docs_sync`) each emit when the inner one
     raises. That matches how nested calls already behave on success, so keep it, but state it
     and test it.
  2. *Use the call itself, not the bound arguments.* `ToolCall.__init__` registers itself in a
     `contextvars.ContextVar` (current call) with an `emitted` flag set by `.ok()` / `.error()`.
     The guard, on an exception, reads the current call, skips it if `emitted`, otherwise emits
     the error with the call's own `params` and timing, and restores the previous value in
     `finally`. P2-4 (parent and child call ids) needs the same mechanism, so build it once.
  3. *Where the guard goes.* Every function that creates a `ToolCall` is guarded, including
     `_search_docs_sync`. A guard only in `register()` misses the nested calls, and an inner
     call that raised would leave the context var pointing at itself. For the sync tools
     registered directly (`get_document`, `list_projects`, `remove_project`, ...), the wrapper
     must keep the function's signature and sync or async kind, because FastMCP builds the
     tool schema from it [not verified].
- **Event change:** add `error_type` to `tool_call` (only on `outcome="error"` from an escaped
  exception, absent for returned error texts) and an `unhandled_calls` counter per tool and in
  `tool_calls`, so returned error texts and escaped exceptions can be told apart.
- **Also:** log the traceback to stderr once per event (truncated), since nothing else will.
- **Pinned text:** `test_docs.py::test_plan_status_reflects_implementation` asserts
  "Parts 1–3 implemented" and "Part 4" in `tool-call-outcome/plan.md`. Update that plan's
  status and the test together.
- **Done when:** a test makes `store.list_collections` raise and asserts (a) the exception
  still propagates and (b) exactly one `tool_call` with `outcome="error"` and
  `error_type="RuntimeError"`. A test for a nested raise asserts one event per implementation.
  The static guard test (`test_tool_call_outcomes.py`, which requires `call = ToolCall(...)` as
  the first statement and every `return` through `call.ok/error`) stays green.
- **Effort:** M.

### P0-3. Failures are reported as empty, successful or client-error results [reproduced in part]

Split in two on purpose: (a) adds visibility and changes nothing a client sees. (b) changes
returned text and needs a decision.

**What is wrong**

- `search_docs` swallows failures of `client.get_collection(...)` (`search.py:82`) and of
  `collection.query(...)` (`search.py:101`) with `except Exception: continue`.
  - If every `collection.query` fails, the result is `No results found for query`,
    `outcome="ok"`, `result_count=0`. That lands in `zero_result_calls`, the metric documented
    as "is search returning nothing?". [read]
  - If every `get_collection` fails, the list of collections is empty and the tool returns
    `call.error("No indexed collections found. Run 'python indexer.py' first.")`. The outcome
    is right but the text tells the user to index. [read]
- The same swallow-and-continue pattern is in `find_function` (`search.py:282`),
  `search_hex_pattern` (`:330`, `:357`) and `find_variable` (`:437`, `:452`). In `search_logs`,
  the `get_collection` failure at `logs.py:324` is swallowed without being added to `errors`,
  unlike the query failure at `logs.py:408`, which is the local precedent for collecting them.
- `ChromaStore.get_collection` is `except (ValueError, Exception): return None`
  (`chroma_store.py:52`). Any ChromaDB failure (locked, corrupt, unreachable remote) is returned
  as "not found", so `search_docs(project="x")` answers `Error: Project 'x' not found` and the
  event looks like a client-input error. There are 13 call sites in the tools
  (`documents.py` 3, `logs.py` 1, `management.py` 6, `search.py` 3) and 5 in the indexing paths
  (`indexer.py` 2, `_indexer.py` 2, `indexing_pipeline.py` 1). This also weakens decision D2
  of `tool-call-outcome` ("nearly all client-input errors"): part of why that holds is this
  masking. In chromadb 1.5.9 a missing collection raises `chromadb.errors.NotFoundError`, which
  is **not** a `ValueError` [reproduced], so the code can catch exactly that.
- Nested results are judged by text. `find_function` and `search_code` test the text returned
  by `_search_docs_sync` for the substring `"No results"` (`search.py:209-214`, `:248`, `:257`).
  An error text does not contain it, so it is kept as if it were results:
  - `find_function("Foo", project="nope")` returns `outcome="ok"` with
    `Error: Project 'nope' not found ...` twice in the answer, and the `find_function` event
    is counted in `zero_result_calls`. The two inner `search_docs` events are `error`.
    [reproduced]
  - `search_code("")` returns `Error: query must not be empty.` twice. [reproduced]
  - A result chunk that itself contains "No results" makes the header or source half disappear
    from the answer. [read]
  - `compare_projects` embeds both inner texts and always returns `call.ok(0, ...)`
    (`documents.py:286`). [read]
- Reranker failure: `print(..., file=__import__("sys").stderr)` (`search.py:137`). Free text,
  not counted. A permanently broken reranker silently degrades ranking for every query.

**(a) Visibility, no client-visible change**

1. New event `search_degraded`, level `WARNING`: `tool`, `stage` (`get_collection` |
   `collection_query` | `rerank`), `collection`, `error_type`, `error`. Emit it from each
   swallowed `except`. The `continue` and fallback behaviour stays. This item introduces
   `WARNING` as an event level (`emit()` already accepts any level string). P2-7 adds level
   filtering later.
2. `degraded_calls` counter per tool: calls that finished `ok` but had at least one failed
   stage, or a nested implementation that returned an error (`find_function`,
   `compare_projects`, `search_code`). The `ToolCall` carries a `degraded` flag, set through
   the context var of P0-2.
3. Add the `get_collection` failure at `logs.py:324` to `errors`, like `logs.py:408`. **Check
   first:** if `errors` is shown in the `search_logs` answer, this changes the text and
   belongs in (b).

**(b) Behaviour change [contract change]**

1. If **all** targeted collections failed, return `call.error(...)` with a text that says so,
   instead of `No results found` or "No indexed collections found".
2. Narrow `ChromaStore.get_collection` to `NotFoundError`. Other exceptions then propagate to
   the P0-2 guard, so this needs P0-2 first. It changes the text a client gets from a broken
   ChromaDB at the 13 tool call sites ("not found" becomes the FastMCP error text).
3. Return a structured `(count, text)` from `_search_docs_sync` to its nested callers, so
   `find_function`, `search_code` and `compare_projects` stop embedding and repeating error
   texts and stop testing for a substring.

Tool return texts are pinned by the casepacks in `tests/mcp_tools` ("tool return texts
unchanged byte-for-byte" in the `tool-call-outcome` plan). Do (b) as a separate PR from (a).

- **Done when (a):** one of two collections raising yields `ok` plus one `search_degraded`
  event and `degraded_calls == 1`. A raising `rerank` yields `search_degraded(stage="rerank")`
  and the vector-search order. `find_function` with an unknown project yields
  `degraded_calls == 1` for `find_function`. Returned texts are unchanged.
- **Done when (b):** all collections raising yields `outcome="error"` with the new text. A
  ChromaDB error other than `NotFoundError` in `get_collection` is no longer reported as "not
  found". `find_function("Foo", project="nope")` and `search_code("")` return one error text,
  with `outcome="error"`.
- **Effort:** (a) M, (b) M.

### P0-4. A stderr pipe that nobody reads hangs the server [reproduced]

- **Where:** `_write_stderr_line` (`observability.py:282`) writes synchronously with `print`.
  A write to a full pipe blocks. P0-1's `try/except` cannot help, because nothing is raised.
- **Evidence:** a child process whose stderr is a pipe the parent never reads, emitting 5,000
  `tool_call` events, was still running after 20 s (Windows, project `.venv`). With stderr
  drained, 24,000 events from 8 threads complete (the P3-1 test).
- **Why P0:** in stdio mode every tool call emits on stderr before it returns, so a client that
  stops reading stderr stalls every tool call. Whether Kiro and VS Code always drain the
  server's stderr was not verified.
- **Fix:**
  1. (S) `RAG_OBSERVABILITY_STDERR=0|1`, read in `observability.py` like
     `RAG_OBSERVABILITY_LOG_PATH`, documented as the way to turn stderr events off. Moved here
     from P2-7.
  2. (M) A bounded queue and one writer thread for stderr. When the queue is full, the event is
     dropped for stderr only and counted in a new `dropped_events` field of the snapshot. File
     writes stay synchronous. The queue is flushed at exit, and tests need a `flush()`, because
     many of them read stderr through `capsys` right after emitting.
- **Done when:** the probe above, as a subprocess test, finishes within a timeout.
  `dropped_events > 0` after it. With `RAG_OBSERVABILITY_STDERR=0`, nothing is written to
  stderr. All existing tests pass.
- **Risk:** clients that parse stderr can see gaps after (2). Document it.
- **Effort:** S + M.

---

## P1 — wrong or misleading data

### P1-1. Durations use the wall clock [reproduced] [implemented]

- **Problem as found:** `ToolCall` stored `time.time()` and the event helpers subtracted it. A
  `start_time` 5 s in the future gave `duration_ms = -5000.0`, and a clock step during a call
  corrupted `total`, `avg` and `max`.
- **What was built (as proposed):**
  - `ToolCall` stores a `time.perf_counter()` start (`start_perf`) and passes `duration_ms`.
    `start_time` stays a `time.time()` value for callers that read it (`index_log_file`).
  - `log_tool_call`, `log_tool_call_event` and `log_log_epoch_backfill_event` accept a keyword
    `duration_ms` that wins over `start_time`. The legacy `time.time()` start still works, so
    the existing call sites in the tests are unchanged.
  - Every duration is rounded to one decimal and clamped to `>= 0`. NaN and +/-infinity become
    `0.0`.
  - `backfill_log_epochs` measures with `perf_counter`. `uptime_seconds` uses `perf_counter`,
    and `started_at` stays on the wall clock.
- **Tests:** `tests/observability/test_monotonic_durations.py` (19 tests).

### P1-2. Replay crashes on a valid JSON line with a wrong-typed field [reproduced] [implemented]

- **Problem as found:** `_Counters.ingest` converted fields with `float(...)` and `int(...)`.
  The line `{"event":"tool_call","tool":"x","duration_ms":"abc"}` made
  `aggregate_events_from_log` raise `ValueError`, although the doc says replay is "never
  fatal".
- **What was built (differs from the proposal: it rejects instead of converting):**
  - `_parse_counted` reads and checks every counted field before anything is counted, so a bad
    record is never half-counted.
  - Rules: names are strings. Durations are finite numbers, and a negative one is counted as
    `0.0` because older files can contain them. Counts are non-negative integers. A `bool` is
    rejected where a number is expected. Missing or null fields keep their defaults.
  - A record with a wrong-typed counted field is not counted. In replay the line goes to
    `lines_skipped`. In the live path a `counters-rejected` warning is reported once.
  - Replay also catches any other exception from `ingest`, so one line never stops it.
- **Tests:** `tests/observability/test_replay_wrong_types.py` (14 tests), including
  `test_every_real_emitter_produces_records_the_counters_accept`.

### P1-3. Only `query` is bounded; other parameters are written as received [reproduced] [contract change]

- **Where:** `_sanitize_params` (`observability.py:361`) truncates only `query`.
  `_format_params` builds `message` from `repr` of every other value. Unchanged by step 1.
- **Evidence:** a 5,000-character `pattern` produced a 5,043-character `message` and a
  5,000-character `params.pattern`.
- **Why it matters:** log bloat and noisy stderr. The file also persists whatever a caller
  passes, including a secret pasted into a path or pattern. (An earlier draft also claimed it
  breaks append atomicity. That is not established and is dropped.)
- **Contract:** `doc/OBSERVABILITY.md` says params are logged "as received" with only `query`
  truncated, and `test_query_is_truncated_to_100_chars_other_params_untouched` asserts that a
  250-character `project` is untouched. Both change together with the code.
- **Trade-off to decide:** paths are the most useful params when debugging and are often
  longer than 200 characters. Suggested limits: `query` 100 (unchanged), every other string
  500, `message` built from the already-truncated values, and no whole-line cap, because a cap
  that drops fields would break the "one record, one schema" property. Mark truncated values
  with the same `...` suffix as `query`.
- **Effort:** S plus doc and test updates.

### P1-4. A process is identified only by `pid`; `process_count` is wrong in Docker [confirmed]

- **Evidence:** the image runs `ENTRYPOINT entrypoint.sh`, which ends in `exec "$@"`, so Python
  is PID 1 in every container. `server-http` restarts with `restart: unless-stopped`, so
  `process_count = len(set(pids))` reports `1` for a file spanning any number of restarts. The
  indexer runs in its own container (`docker compose run --rm indexer`) and is PID 1 too, so in
  Docker the `pid` cannot even tell the server from the indexer, although both write the same
  file through the shared volume. PIDs are also reused over time on any OS.
- **Fix:** add `run_id` (random 8-hex, generated at first `emit` or `configure()`),
  `component` (`server` | `indexer`, set by `configure()`) and `version` to the envelope.
  Replay counts distinct `run_id`, falling back to `pid` for old records. Add `run_id` to the
  live `process` block. Do P3-4 first, so `component` has one place to be set.
- **Done when:** two simulated runs with the same `pid` and different `run_id` replay as
  `process_count == 2`. Old records without `run_id` still replay.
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
counted. Add `model_load` (kind, model, `duration_ms`, outcome) and rerank timing. Rerank
failure is covered by P0-3.

### P2-4. Nested calls cannot be tied to the client request
`find_function`, `compare_projects`, `search_code` and `search_specs` call `_search_docs_sync`,
which emits its own `search_docs` events. So `tool_calls.total` counts implementations, not
client requests, and `search_specs` / `search_code` never appear by name. Use the context var
introduced in P0-2: the outermost `ToolCall` sets `call_id`, and nested ones record `parent_id`
and `entry_tool`. Counters can then expose `client_requests` (events without a parent) next to
`total`. Depends on P0-2.

### P2-5. No rotation or retention
`_write_file_line` appends forever. Size check: a typical `tool_call` line (`search_logs` with
four params) is 310 bytes, measured, so 100,000 calls is about 31 MB, and replay streams the
file line by line. That is not urgent, so this was demoted from P1. When done: size-based
rotation (for example 10 MB, keep 5) with `RAG_OBSERVABILITY_MAX_BYTES` /
`RAG_OBSERVABILITY_BACKUPS`, and replay of rotated files. Cross-process caveat: the server and
the indexer both write, and renaming an open file fails on Windows. Either rotate only at
process start, or skip and retry on failure. The cheapest alternative is to keep documenting
external rotation.

### P2-6. Counters are all-time per process, with no extra dimensions
Add `last_call_ts` and `last_error` per tool, a latency histogram (or exact percentiles at
replay time) over `ok` calls only, `by_project` for calls that carry a `project`, and
`--since` / `--until` / `--tool` on the CLI replay. Averages are already skewed by
sub-millisecond validation errors (documented as D4 of `tool-call-outcome`). Treat each
addition as optional and ship the ones a real user asks for.

### P2-7. Levels and sink control
Every event goes to both sinks. The stderr switch moved to P0-4, and the `WARNING` level is
introduced by P0-3(a). What remains: `RAG_OBSERVABILITY_LEVEL` (minimum level written) and
`RAG_OBSERVABILITY_FILE=0|1`. A busy client shows one JSON line per call in its MCP log panel,
and some users will want only the file, or only errors.

### P2-8. Unstructured stderr is mixed with JSON
Many modules still `print` with inconsistent prefixes (`[error]`, `[warning]`, `WARNING:`,
`[search_logs] Error ...`, `[remove_project] Error deleting collection`). Step 1 added one more
kind of non-JSON line: `[observability] WARNING: ...` from `_warn_once`. A consumer that parses
stderr line by line must tolerate non-JSON lines. Emit an event **in addition to** the existing
print for `file_reader.py`, `pdf_extractor.py`, `pdf_converter.py`, `log/log_indexer.py`,
`tools/logs.py` and `tools/management.py`. Replacing the prints would break the docs and tests
that quote them (for example `test_embed_failure_log.py:223` asserts
`[reindex] proj: failed to index bad.md: RuntimeError: boom`).

---

## P3 — hardening and deployment-specific

| ID | Item | Note |
|---|---|---|
| P3-1 | One `stderr.write(line + "\n")` under a lock | `print` does two writes (text, then newline) [reproduced], so interleaving across threads is possible in principle. **[not reproduced]**: 8 threads x 3,000 events to a real pipe gave 24,000 parseable lines and 0 broken ones. Cheap and safe, but not a defect until shown. If P0-4(2) adds a single writer thread, this item disappears. |
| P3-2 | Prometheus / OpenTelemetry export | `get_metrics` is JSON only. The snapshot maps to the Prometheus text format. Ship it as an optional extra, not a core dependency (the design is stdlib only). |
| P3-3 | `/health` (and maybe `/metrics`) in HTTP mode | `--http` binds `0.0.0.0` (`server.py:305`, and `_server.py`) and compose has no healthcheck. Decide on auth before exposing metrics. |
| P3-4 | One `configure_from_config()` for all entry points | The same `observability.configure(default_log_path(...))` call is in `server.py:145`, `_server.py:122`, `indexer.py:50` and `_indexer.py:91`. Do this before P1-4, P2-5 and P2-7 add settings, or the four copies drift. |
| P3-5 | Cheaper file sink | The file is opened and `mkdir`'d on every event. After a failure the writer retries on every event, although the warning says "file sink disabled for this process" (`observability.py:316`). Make the message and the behaviour agree. |
| P3-6 | File permissions and query redaction | The log holds queries and absolute paths with default permissions. Create it `0600` on POSIX, and optionally offer `RAG_OBSERVABILITY_REDACT_QUERIES=1` to store a hash and length instead of the query. |
| P3-7 | Windows concurrent-append check | The doc's "safe" claim is stated for Linux/macOS. Run a two-process stress test on Windows or document it as unverified. |

### Side findings (outside the observability code)

- `docker-compose.yml:32`, service `server`: **fixed on 2026-12-18.** The volume read
  `- -rag-mcp-new-pip-data:/app/data` (extra leading `-`). That made the whole file invalid:
  every `docker compose` command, including `run --rm indexer`, failed with
  `service "server" refers to undefined volume -rag-mcp-new-pip-data: invalid compose project`
  [reproduced].
- The `"No results"` substring check in `search_code` and `find_function` moved into P0-3,
  because it makes failures look like results.

---

## Suggested delivery

| Step | Items | Notes |
|---|---|---|
| 0 | Baseline | `tests/observability`: 378 passed on 2026-12-18. Run the full suite once before step 2. |
| 1 | P0-1, P1-1, P1-2 | **Done.** |
| 2 | P0-4 (1) | The stderr switch. Small and independent. Document it in `doc/OBSERVABILITY.md` and the bundled copy. |
| 3 | P0-2 | Adds the `ContextVar` current-call mechanism, `error_type` and `unhandled_calls`. Rewrite the escaped-exception paragraph of `doc/OBSERVABILITY.md` ("This is the one remaining gap") and its bundled copy (via `scripts/sync_package_data.py`, `test_docs.py` checks that they match). Update the `tool-call-outcome` plan status and its pinned test. |
| 4 | P0-3 (a) | Reuses step 3's context var for `degraded`. Introduces the `WARNING` level. |
| 5 | P0-3 (b) | Separate PR. Needs the contract decision, casepack updates and step 3. |
| 6 | P0-4 (2) | The stderr writer thread and `dropped_events`. |
| 7 | P3-4, then P1-3 and P1-4 | P1-3 changes a documented contract and one test. P1-4 adds envelope fields. |
| 8 | P2 | Independent of each other except P2-4, which needs step 3. P2-2 first. |
| 9 | P3 | On demand. |

## Compatibility rules for every step

- Replay keeps accepting old files: new fields are optional, and unknown events and values are
  skipped or treated as `ok` (decision D5 of `tool-call-outcome`).
- `get_metrics` snapshot keys only grow. No existing key changes meaning.
- `get_metrics` stays unlogged as a `tool_call`.
- Tool return texts stay byte-for-byte the same unless the item is marked **[contract
  change]** and approved.
- Public signatures of `log_tool_call` and `log_tool_call_event` keep working with a
  `time.time()` start.
- After P0-4(2), stderr may drop events, and only when its queue is full. The file sink and the
  counters never drop.
- New events get a section in `doc/OBSERVABILITY.md` and cases in `tests/observability/`.
- The static `ToolCall` guard test must stay green. P0-2 extends it and does not bypass it.

## Not verified

- The full test suite.
- Whether Kiro and VS Code always drain the server's stderr (P0-4). The hang was reproduced on
  Windows only.
- That FastMCP builds a correct schema from a wrapped registered function (P0-2).
- Whether the `errors` list of `search_logs` reaches the answer text (P0-3(a) item 3).
- `compare_projects` embedding inner errors, and a chunk containing "No results" dropping half
  of a `search_code` answer (P0-3): read only.
- Windows concurrent writes (P3-7) and the cost of the per-event file open (P3-5).

---

## Review log

### Second pass, 2026-11-06

What changed from the first draft, and why.

| Change | Reason |
|---|---|
| P0-2: "MCP protocol error" replaced by "error result, no log, no traceback". Design reconciled with `tool-call-outcome` Part 4 and moved to a context var. | Read `mcp` 1.29.0: tool exceptions become `CallToolResult(isError=True)` and are not logged. The first draft ignored the existing Part 4 design and its nested-call blind spot. |
| P0-3 split into (a) visibility and (b) behaviour change. Added the `get_collection` masking. | The first draft changed returned text without noting that tool texts are pinned by casepack tests. `NotFoundError` is not a `ValueError` in chromadb 1.5.9. |
| P0-1: fixed the self-contradicting "warn to the file sink" wording. Added the blocked-pipe risk. | The first draft could not explain where to report a stderr failure. |
| Old P1-1 (clock): added the test-call-site constraint. | Changing the meaning of `start_time` would break dozens of existing test calls and the documented contract. |
| Old P1-3 (stderr interleaving): demoted to P3-1. | It was labelled "verified", but only the two-write behaviour was. A 24,000-event, 8-thread pipe test produced no broken line. |
| Old P1-4 (param bounds), now P1-3: marked contract change, dropped the atomicity argument, no whole-line cap. | It contradicts a documented behaviour and an existing test. The atomicity claim was unsupported. A line cap would break the fixed schema. |
| Old P1-5 (rotation), now P2-5: demoted. | Growth is slow and replay streams. |
| Old P1-6 (PID), now P1-4: "very likely" became confirmed. | `entrypoint.sh` ends in `exec "$@"`. |
| Old P1-7 (call correlation), now P2-4: demoted and made dependent on P0-2. | It is an enhancement, not wrong data. The defect found there (substring match) moved to side findings. |
| P2 per-project and percentile items merged into P2-6. P2-8 says "emit in addition to" the prints. | Fewer speculative items. Replacing prints would break docs and tests that quote them. |
| Added a baseline (242 passed) and a step 0. | The first draft had no known-green starting point. |

Old to new IDs in that pass: P1-1 to P1-1, P1-2 to P1-2, P1-3 to P3-1, P1-4 to P1-3, P1-5 to
P2-5, P1-6 to P1-4, P1-7 to P2-4. P0 items kept their numbers. In P2, stage timings, indexing
and model events kept P2-1 to P2-3. Old P2-4 (windows, percentiles) and old P2-6 (per-project)
were merged into P2-6. Old P2-5 (levels) became P2-7 and old P2-7 (unstructured stderr) became
P2-8.

### Third pass, 2026-12-18

Against the code after step 1. No IDs were renumbered. P0-4 is new.

| Change | Reason |
|---|---|
| Restored this version after commit `33cad6a` had replaced it with the first draft plus status marks. | The IDs used in commits and notes follow this version, and the first draft had the errors listed in the second-pass table. |
| P0-1, P1-1 and P1-2 marked implemented and rewritten to describe what was built. | P0-1 has no file-sink warning and no `dropped_events`. P1-2 rejects wrong-typed records instead of converting them. P1-1 matches the proposal. |
| New P0-4 (blocked stderr pipe), from the "related risk" of P0-1. The stderr switch moved here from P2-7. | Reproduced: 5,000 events, still running after 20 s. |
| P0-3: corrected the case where every `get_collection` fails, added `find_function:282` and `logs.py:324`, moved in the nested-result defect, moved the `get_collection` narrowing to (b). | "No indexed collections found" is an error, not `ok`. The `find_function` and `search_code` results were reproduced. The narrowing changes client text at 13 call sites. |
| P0-2: said where the guard goes and named the pinned test. | A guard only in `register()` misses nested calls and leaves the context var pointing at the inner call. |
| P0-3(a) introduces the `WARNING` level. | It used `WARNING` before P2-7 created it. |
| P1-4: the indexer container is PID 1 too. | Compose runs it in its own container. |
| P2-5: 310 bytes per line, measured. | The earlier figure was an estimate from the doc example. |
| P2-8: added the `_warn_once` lines. | Added by step 1. |
| Baseline 378 passed, delivery order rewritten. | Step 1 is done. |
| `doc/OBSERVABILITY.md` and `tool-call-outcome` wording and the `docker-compose.yml` volume fixed. | Requested after this pass. The compose error was worse than first read: it broke every compose command. |
