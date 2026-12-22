# Plan: observability hardening

Status: **P0-1, P0-2, P0-3, P0-4, P1-1 and P1-2 implemented. All other items are proposed, not
implemented.**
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
| **P0** | Observability breaks behaviour, or hides real failures. | 4 | 4 |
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

### P0-2. Exceptions that escape a tool body leave no trace [confirmed] [implemented]

- **Status:** implemented on 2026-12-20. `guard_tool` (`tools/helpers.py`) wraps the 18 functions
  that create a `ToolCall`, and a static test keeps it that way. Built as designed, plus: the
  escaped-exception event has level `ERROR`, and the traceback is free text on stderr (last 4,000
  characters, honours `RAG_OBSERVABILITY_STDERR`), not a field of the event. The FastMCP schema
  of the wrapped tools was checked by a test. Tests:
  `tests/observability/test_unhandled_exceptions.py`.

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

### P0-3. Failures are reported as empty, successful or client-error results [reproduced in part] [implemented]

- **Status:** part (a) implemented on 2026-12-21: `SearchDiagnostics` (`tools/search_diagnostics.py`)
  is wired into every swallow site listed in (a)5, and `find_function` opens and reads in separate
  `try` blocks. Tests: `tests/observability/test_search_degraded.py`, including a static check that
  no bare `except Exception:` is left in the search bodies. Differences from (a): a record or a
  nested error marks the running call and every call around it as degraded, not only the running
  one. The `tool_call` event carries `degraded: true`, so replay can count `degraded_calls`.
  `search_degraded` events are counted in a new `search_degraded` section (`total`, `by_stage`,
  `by_reason`), and `tool_calls` gains `degraded`. The event adds `reason` and keeps the classifier
  wording in `message`. `collection` is empty for `rerank`. Part (b) implemented on 2026-12-21.
  Differences from (b): nested callers read the result from the nested `ToolCall` (`outcome`,
  `result_count`, `all_failed`, `failed_collections`, kept in `SearchDiagnostics.calls`) instead of
  a `(count, text, diagnostics)` return value, so every return still goes through `call.ok` /
  `call.error`. A successful answer with failed collections ends with a
  `Collections skipped because the search failed:` line and one line per collection. In
  `compare_projects` a side whose collection failed shows `Error: the search failed.` and its line.
  In `find_function` an input error of the nested search (unknown project, empty index) is
  returned once, as an error. `search_logs` lines name the ChromaDB collection, not the project.
  Tests: `tests/observability/test_search_errors_visible.py`.

Split in two on purpose: (a) adds visibility and changes nothing a client sees. (b) changes
returned text and needs a decision. This item is the single owner of error reporting in search.
Requirement 5 of the `docker-deploy-hardening` spec (`.kiro/specs/docker-deploy-hardening/`)
states the observable behaviour and points here. Its Requirements 3 and 4 define the content of
the stamp mismatch report and of the dimension diagnostic. This item delivers both.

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
  `errors` reaches the answer only when every collection failed (`logs.py:414-415`), as
  `Error: search_logs failed for all collections.` followed by one `<proj>: <Type>: <msg>` line
  per collection, with no truncation. A partial failure only prints to stderr (`logs.py:409`).
  [read]
- `list_projects` opens and counts every collection with no `try` (`documents.py:95-96`). One
  broken collection makes the whole call raise. [read]
- `list_collections()` is called outside any `try` in every search tool (`search.py:77`, `:262`,
  `:322`, `:429`, `logs.py:316`). That failure escapes the tool. It belongs to P0-2 and is not
  handled here.
- `ChromaStore.get_collection` is `except (ValueError, Exception): return None`
  (`chroma_store.py:52`), and `ChromaStore.delete_collection` has the same clause with `pass`
  (`:60`). Any ChromaDB failure (locked, corrupt, unreachable remote) is returned as "not found",
  so `search_docs(project="x")` answers `Error: Project 'x' not found` and the event looks like a
  client-input error. There are 13 `get_collection` call sites in the tools (`documents.py` 3,
  `logs.py` 1, `management.py` 6, `search.py` 3) and 5 in the indexing paths (`indexer.py` 2,
  `_indexer.py` 2, `indexing_pipeline.py` 1). This also weakens decision D2 of
  `tool-call-outcome` ("nearly all client-input errors"): part of why that holds is this masking.
  In chromadb 1.5.9 a missing name raises `chromadb.errors.NotFoundError` from both
  `client.get_collection` and `client.delete_collection`, and `NotFoundError` is **not** a
  `ValueError` [reproduced], so the code can catch exactly that.
- What chromadb 1.5.9 raises during a search [reproduced]:
  - A query vector of the wrong length raises `chromadb.errors.InvalidArgumentError` with
    `Collection expecting embedding with dimension of N, got M`. It is not a `ValueError`.
  - A bad `where` clause raises the same type, with `Invalid where clause`.
  - A collection deleted between listing and use raises `NotFoundError` from `query`, `get` and
    `count`, with `Collection [<uuid>] does not exist`.
  - `InvalidCollectionException` does not exist. `InvalidDimensionException` exists but is
    raised only by the Python segment implementation (`chromadb/api/segment.py:1050`,
    `segment/impl/vector/local_hnsw.py:230`). The local client goes through
    `chromadb/api/rust.py` and raised `InvalidArgumentError` instead.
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
- Reranker failure: `print(..., file=__import__("sys").stderr)` (`search.py:137`) with the full
  `str(e)`, not truncated. Free text, not counted. A permanently broken reranker silently
  degrades ranking for every query.

**(a) Visibility, no client-visible change**

1. **One collector.** `SearchDiagnostics` is created once per tool invocation by the outermost
   tool body: `_search_docs_sync` when `search_docs` or `search_specs` call it, and
   `_search_code_sync`, `_find_function_sync`, `_compare_projects_sync`, `search_hex_pattern`,
   `find_variable` and `_search_logs_sync`. The owner passes it explicitly to every nested
   `_search_docs_sync` call, through a new optional `diagnostics` parameter.
   `_search_docs_sync` creates its own collector only when it gets none. There is no second
   `ContextVar` for search state. `_search_code_sync` creates a collector but no `ToolCall`, so
   it stays pure delegation for the static guard (`test_tool_call_outcomes.py:838-840`).
2. **`record(stage, collection, exc)`** is idempotent on `(stage, collection)`. The first record
   of a key emits one new event, `search_degraded`, level `WARNING`, with `tool`, `stage`,
   `collection`, `error_type` and `error`. `error` is cut to `MAX_ERROR_CHARS` (500,
   `observability.py:101`). A repeated key emits nothing. Every record, first or repeated, sets
   `degraded` on the current `ToolCall` through the context var of P0-2. This item introduces
   `WARNING` as an event level (`emit()` already accepts any level string). P2-7 adds level
   filtering later.
3. **Stages.** The existing names stay: `get_collection` (opening a collection),
   `collection_query` (a vector query) and `rerank`. Two are new:
   - `get`: a text-only `collection.get(...)`. That is `find_function` (`search.py:273`),
     `search_hex_pattern` (`:353`), `find_variable` (`:448`) and the filter-only path of
     `search_logs` (`logs.py:385`). `find_function` opens and reads in one `try`
     (`search.py:271-283`), so that `try` is split to tell `get_collection` from `get`.
   - `stamp`: a collection that the stamp verdict of `docker-deploy-hardening` Requirements 1-4
     rejected before any query was sent. The event carries the verdict `reason` (for example
     `model_id_mismatch`) in place of `error_type`. Nothing records this stage until that
     spec's stamp code exists.

   In `search_logs` one `try` (`logs.py:347-411`) also covers `_ensure_epoch_fields` and the
   query encoding. Their failures are recorded under the stage of that path, `collection_query`
   or `get`.
4. **Classifier.** It picks the wording only. It never decides whether a failure is recorded or
   reported.
   - Dimension mismatch: `chromadb.errors.InvalidArgumentError` whose message matches
     `expecting embedding with dimension of (\d+), got (\d+)`. The wording names the stored
     dimension N, the configured dimension and the reset command, as `docker-deploy-hardening`
     R4.9 defines.
   - `NotFoundError` from a collection that was already listed or opened: `OTHER`, worded
     "collection removed during the query".
   - Everything else is `OTHER`, worded `<Type>: <message>`.

   A bad `where` clause also raises `InvalidArgumentError`, so the classifier never matches on
   the type alone.
5. **Swallow sites.** Each `except Exception: continue` records before it continues:
   `search.py:82`, `:101`, `:282`, `:330`, `:357`, `:437`, `:452` and `logs.py:324`, `:408`.
   `search_hex_pattern` tries up to six variants per collection (`search.py:338-357`), and
   idempotency keeps that to one event per collection. The reranker failure at `search.py:137`
   records stage `rerank`. The free-text print there is kept, so the stderr text people grep for
   does not change. Nothing pins it: `git grep "Reranking failed"` finds only `search.py:137`.
6. **Mixed tools.** Success is counted per collection, over any vector query or text `get` that
   returned without error. Opening a collection is not a success. Each failed operation is
   recorded with its own stage. `find_function` can fail the vector query of a collection and
   succeed the text `get` on the same collection. That collection then counts as succeeded and
   still has one `collection_query` record.
7. **`degraded_calls`** counter per tool: calls that finished `ok` with `degraded` set, either by
   a record or because a nested implementation returned an error (`find_function`,
   `compare_projects`, `search_code`). `search_code` emits no event of its own
   (`test_tool_call_outcomes.py:814-830`), so its records count on the nested `search_docs`
   calls.
8. **`search_logs`.** The open failure at `logs.py:324` is recorded with stage `get_collection`
   and is **not** added to `errors`. Adding it would change the all-failed answer of
   `logs.py:414-415` and break its test `len(errors) == len(collections_to_search)`. That
   change is item 1 of (b).
9. **`compare_projects`** creates the collector and passes it to both `_search_docs_sync` calls
   (`documents.py:271-272`). **`list_projects`** gets no collector in (a). Its unguarded calls
   (`documents.py:95-96`) raise, and P0-2 reports that.
10. **`list_collections()` failures** (`search.py:77`, `:262`, `:322`, `:429`, `logs.py:316`)
    are not recorded here. They escape the tool and are left to P0-2.

**(b) Behaviour change [contract change]**

1. **Every target failed.** The tool returns
   `call.error("Error: <tool> failed for all collections.\n<collection>: <Type>: <message>")`,
   with the message cut to 500 characters. There is one line per collection that has a record.
   A collection with records in two stages gets one line, from its first record. `<tool>` is
   the name the client called. `search_specs` passes its name to `_search_docs_sync` for the
   text only, and its event stays `search_docs` (`test_tool_call_outcomes.py:814-830`). This is
   the `logs.py:415` format. `search_logs` gains the 500-character cut, and its open failures from
   `logs.py:324` join `errors`. The classifier wording of (a)4 replaces `<Type>: <message>` for a
   dimension mismatch and for a removed collection. A stamp-rejected collection gets the
   mismatch report of `docker-deploy-hardening` R3.1 as its line. This text replaces
   `No results found` and, when collections were listed but none could be opened,
   "No indexed collections found". An empty listing still returns "No indexed collections
   found". The new text starts with `Error:`, so the set pinned at
   `test_tool_call_outcomes.py:808` does not change.
2. **Narrow `ChromaStore.get_collection` and `ChromaStore.delete_collection`**
   (`chroma_store.py:52`, `:60`) to `chromadb.errors.NotFoundError`. Both raise it for a missing
   name [reproduced]. Other exceptions propagate. The search tools catch them on the
   named-project path and record stage `get_collection`. The remaining callers rely on the P0-2
   guard, so this needs P0-2 first. It changes the text a client gets from a broken ChromaDB at
   the 13 tool call sites ("not found" becomes the FastMCP error text). Two management tools
   change too when `delete_collection` raises:
   - `remove_project` catches the error at `management.py:607-608`, prints
     `[remove_project] Error deleting collection: ...`, still marks the project removed and
     still reports the chunk count read at `:605`. Today the failure is silent.
   - `clear_project_index` returns `Error deleting collection: ...` from `management.py:657-658`.
     Today it reports the index as cleared.

   The Indexer reset at `indexing_pipeline.py:73` also calls `delete_collection`.
   `docker-deploy-hardening` task 3.5 replaces that call with `reset_collection()`, which turns
   any failure into `CollectionDeleteError`.
3. **Structured nested result.** `_search_docs_sync` returns `(count, text, diagnostics)` to its
   nested callers, so `find_function`, `search_code` and `compare_projects` stop embedding and
   repeating error texts and stop testing for a substring. `compare_projects` keeps
   `result_count` 0 (see the pins below). Changing it is not part of this item.
4. **Partial failure.** When at least one target succeeded, the outcome stays `ok` and the
   answer is the current text, including the no-results text, plus one appended line per
   collection that has a record, in the format of item 1. A collection that also succeeded in
   another operation ((a) item 6) gets its line too. The reranker never adds a line to the
   answer.
5. **`list_projects`** catches the failure of `get_collection` and `count`
   (`documents.py:95-96`) per collection, records it as stage `get_collection`, lists the other
   projects and appends one line per failed collection. If every collection failed, item 1
   applies.

**Pinned texts.** The `tool-call-outcome` plan said that the casepack suite keeps tool texts
byte-for-byte. That was wrong and was corrected there on 2026-12-18. Casepack assertions are
partial: `contains`, `not_contains`, `contains_any`, `equals`, `starts_with`,
`not_starts_with`, `regex`, `length_equals`, `length_gte` and `length_lte`
(`ALLOWED_ASSERTIONS`, `tests/runners/casepacks.py:20-31`). The strict pins are in
`tests/observability/test_tool_call_outcomes.py`:

- `:808` fixes the set of error texts that do not start with "Error". New failure texts must
  start with `Error:`.
- `:768-782` pins `compare_projects` at `result_count` 0 and `zero_result_calls` 1 when both
  nested searches hit.
- `:814-830` asserts that `search_specs` and `search_code` emit no event of their own.
- `:838-840` allowlists `_search_code_sync` as pure delegation in the static guard.
- `:286-287`, with `tests/log/test_search_logs_time_range.py:302-304`, pins the `search_logs`
  all-failed text.

The casepack `compare-projects-missing-project` (`tests/cases/mcp_tools.integration.json:104-117`,
loaded by `tests/mcp_tools/test_mcp_tools.py:26`) asserts `PROJECT A`, `PROJECT B` and one of
`not found` or `Error`. Update it together with (b). Do (b) as a separate PR from (a).

- **Done when (a):** one of two collections raising in `collection.query` yields `ok`, one
  `search_degraded(stage="collection_query")` event and `degraded_calls == 1`. A raising
  `rerank` yields `search_degraded(stage="rerank")`, the vector-search order and the unchanged
  stderr line. A collection whose `get` raises for every `search_hex_pattern` variant yields one
  `search_degraded(stage="get")` event. The nested calls of `search_code` and `find_function`
  share one collector and emit one event per `(stage, collection)`. A dimension-mismatch
  `InvalidArgumentError` and an `Invalid where clause` one get different wordings. `error` in
  the event is at most 500 characters. `find_function` with an unknown project yields
  `degraded_calls == 1` for `find_function`. Returned texts are unchanged, and the pins above
  pass unchanged.
- **Done when (b):** every collection raising yields `outcome="error"` and a text that starts
  with `Error: <tool> failed for all collections.` for `search_docs`, `search_specs`,
  `search_code`, `find_function`, `search_hex_pattern`, `find_variable`, `search_logs`,
  `compare_projects` and `list_projects`. One of two collections raising yields `ok` and one
  appended line. A raising reranker adds no line. `find_function` whose vector query fails while
  its text `get` succeeds on the same collection returns `ok` with one appended line. A ChromaDB
  error other than `NotFoundError` in `get_collection` is no longer reported as "not found", and
  `clear_project_index` reports a failed delete as an error. `find_function("Foo",
  project="nope")` and `search_code("")` return one error text, with `outcome="error"`. The pins
  above pass, with the casepack updated.
- **Effort:** (a) M, (b) M.

### P0-4. A stderr pipe that nobody reads hangs the server [reproduced] [implemented]

- **Status:** part (1) implemented on 2026-12-20: `RAG_OBSERVABILITY_STDERR` (`observability.py`,
  `stderr_enabled()`), with tests in `tests/observability/test_stderr_switch.py`, including the
  blocked-pipe probe. Accepted values are `0`, `false`, `no` and `off`. The switch also silences
  the `[observability] WARNING` lines. Other free-text stderr lines are not covered. Part (2)
  implemented on 2026-12-21: events, warnings and tracebacks go through a queue of 1,000 entries
  and one daemon writer thread. A full queue drops the text for stderr only and counts it in
  `process.stderr_dropped_events`. The writer uses `os.write` on the descriptor, because a
  `sys.stderr.write` blocked on a full pipe holds the stream lock and the interpreter then hangs at
  exit. At exit the queue is flushed for at most 2 s. Tests: `tests/observability/test_stderr_writer.py`,
  including the blocked-pipe probe with stderr on. The counter is named `stderr_dropped_events`
  instead of `dropped_events`, because only stderr drops.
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
| P3-1 | One `stderr.write(line + "\n")` under a lock | `print` does two writes (text, then newline) [reproduced], so interleaving across threads is possible in principle. **[not reproduced]**: 8 threads x 3,000 events to a real pipe gave 24,000 parseable lines and 0 broken ones. Cheap and safe, but not a defect until shown. **Resolved by P0-4(2):** one writer thread writes every event, warning and traceback. |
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
| 2 | P0-4 (1) | **Done.** |
| 3 | P0-2 | **Done.** |
| 4 | P0-3 (a) | **Done.** The `stamp` stage is recorded since commit `3e2f399` (docker-deploy-hardening task 6.5). |
| 5 | P0-3 (b) | **Done.** `docker-deploy-hardening` Requirement 5 is checked against it. |
| 6 | P0-4 (2) | **Done.** |
| 7 | P3-4, then P1-3 and P1-4 | P3-4 **done**: `observability.configure_from_config()`. P1-3 **done**: every text parameter cut to 500 characters, `query` to 100. P1-4 **done**: `run_id`, `component` and `version` in every event. |
| 8 | P2 | P2-2 **done**: `index_run`, `index_file_failure` and `index_prune`. The others are independent of each other except P2-4, which needs step 3. |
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
- The error type and message a remote ChromaDB server (`mode: remote`, `chroma_store.py:29`)
  gives for a dimension mismatch (P0-3). `chromadb/errors.py:177` maps the HTTP error name
  `InvalidDimension` to `InvalidDimensionException`, which the classifier of P0-3(a) would word
  as `OTHER`.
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

### Fourth pass, 2026-12-18

P0-3 only, against the code at commit `0f88b2e` and chromadb 1.5.9. No IDs were renumbered.

| Change | Reason |
|---|---|
| P0-3 is the single owner of error reporting in search. Requirement 5 of `docker-deploy-hardening` now states only observable behaviour and points here. | Approved decision. The spec had designed a second collector, classifier and response format for the same sites. |
| (a): one `SearchDiagnostics` collector per invocation, created by the outermost tool body and passed explicitly. `record()` is idempotent on `(stage, collection)`, emits `search_degraded` and sets `degraded`. | Merges the spec collector with this item's event. A second `ContextVar` for search state is not needed. |
| (a): new stages `get` and `stamp`. The names `get_collection`, `collection_query` and `rerank` are kept. | Text-only `collection.get` and stamp rejections had no stage. |
| (a): the classifier matches the dimension message on `InvalidArgumentError`, words a removed collection on its own, and calls the rest `OTHER`. | Reproduced in chromadb 1.5.9: a dimension mismatch and a bad `where` clause both raise `InvalidArgumentError`, a removed collection raises `NotFoundError`, and `InvalidCollectionException` does not exist. |
| Covered tools: `search_logs`, `compare_projects` and `list_projects` added. `list_collections()` failures left to P0-2. | Read at `logs.py:324`, `documents.py:286` and `documents.py:95-96`. |
| (a): success counted per collection over any operation. | `find_function` can fail the vector query and succeed the text `get` on the same collection. |
| (a) item 3 resolved: the `logs.py:324` failure joins `errors` only in (b). Removed from "Not verified". | `errors` reaches the answer when every collection failed (`logs.py:414-415`). |
| (b): one all-failed text in the `logs.py:415` format with a 500-character cut. A partial failure appends one line per failed collection. The reranker never adds a line. | That format is already pinned by two tests and starts with `Error:`, as `test_tool_call_outcomes.py:808` requires. |
| (b): the narrowing covers `delete_collection` too. The changes to `remove_project` and `clear_project_index` are stated. | Same clause at `chroma_store.py:60`. A missing name raises `NotFoundError` for both calls. |
| "Tool return texts are pinned by the casepacks byte-for-byte" replaced by the list of partial assertions and strict pins. | `ALLOWED_ASSERTIONS` holds only partial checks. The strict pins are in `test_tool_call_outcomes.py`. The casepack is in `tests/cases/`, not `tests/mcp_tools/`. |
| Rerank: `search_degraded` added in (a), the free-text print kept. | Nothing pins the print. Keeping it avoids changing stderr text that people grep for. |
| "Not verified": added the remote-mode dimension error. | `chromadb/errors.py:177` maps `InvalidDimension` from HTTP to another type. |
