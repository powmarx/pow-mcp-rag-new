# pow-mcp-rag-new — implementation plan

- **Source:** `ANALYSIS.md` (issues #1–#43, enhancements, section 8 cross-check, section 9 review of the uncommitted change). Issue numbers below are from that file. Cross-check IDs: `DE-*` = `doc/Docker_deploy_eval.md`, `OBS-*` = `doc/specifications/observability-hardening/plan.md` **as committed at HEAD** (P0-1…P3-7; the working-tree copy uses older numbers and must not be used), `TS-*` = `doc/TROUBLESHOOTING.md`, `U1…U7` = findings of ANALYSIS section 9, `KIRO-*` = `.kiro/specs/docker-deploy-hardening`.
- **Baseline:** `main` at `8c6971b` + 7 uncommitted files. 664 passed / 5 skipped (Py 3.12 and 3.11). Line coverage of `src/rag_mcp`: 73.3%.
- **Effort scale:** XS ≤ 1 h · S ≤ 0.5 day · M 0.5–2 days · L > 2 days (one developer who knows the repo, review time excluded).
- **Phases:** P0 security and data loss · P1 correctness and robustness · P2 docs, CI, packaging, Docker · P3 enhancements.
- **Mapping to the analysis:** `ANALYSIS.md` section 6 groups work as "P0 security and correctness". Here P0 is only security, data loss and one-line breakages. The template drift (#5), silent search failures (#31) and the model-load fixes (#6, #7) are the **first items of P1**. They should still start right after P0.

Item format: **Goal · Files · Approach · Tests · Acceptance · Effort · Depends on · Risk**.

---

## Step 0 — housekeeping before any fix (S)

1. **Uncommitted files (decision made by ANALYSIS section 9; needs Paulo's yes).** The 7 files are follow-up hardening of OBS-P0-1/P1-1/P1-2. Six are safe to commit; `plan.md` is not (U1). Steps, in order, none of them applied yet:
   - **0.1a Commit A, `fix(observability): lone surrogates, non-finite durations, separate counter warnings` (XS):** `src/rag_mcp/observability.py`, `doc/OBSERVABILITY.md`, `src/rag_mcp/data/docs/OBSERVABILITY.md`, `tests/observability/test_emit_never_raises.py`, `tests/observability/test_monotonic_durations.py`, and `tests/observability/test_docs.py` **without** its `test_hardening_plan_status_reflects_implementation` (that test needs the plan edit of Commit B). Check: `pytest tests/observability` → 377 passed without that one test.
   - **0.1b Commit B, `docs(observability): mark P0-1, P1-1, P1-2 implemented` (XS):** restore HEAD's `plan.md` (`git checkout -- doc/specifications/observability-hardening/plan.md`, after saving the working copy elsewhere if wanted) and apply `obs_plan_status_proposed.patch` (3 status edits, 37 lines, tested: 378 passed). Add the plan-status test, softened as in U5 (assert only that "nothing implemented" is gone and the three headings carry `[implemented]`). Also update the plan's P0-1 text to what was built (warn once on stderr, keep writing; no `dropped_events`; U6) or open an item for the rest.
   - **0.1c** Decide about the 5 unpushed commits (push them, or squash). Do this before P0 starts.
   - **Do not start P0 on a dirty tree.** Verification: `git status` shows only `docs/`, and the full suite is 664 passed / 5 skipped (the same count, because Commit A and B only add tests already in the 378-test observability package).
2. Create `tests/tools/` for new tool-level tests, plus `tests/tools/conftest.py` with a `fake_ctx` fixture. The fixture builds `ToolContext` with a temp ChromaDB, a deterministic fake embedder (`load()`, `encode(texts, batch_size)`, `encode_query(q)`, a fixed dimension; the real `EmbeddingGenerator` exposes exactly these, `embedding_generator.py:28,40,51`) and a temp `config.yaml`. `repro_bugreport.py` shows this works **without importing `server`** and without any model. This fixture is the foundation for most regression tests and is also the first step of #13.
3. **CI-lite (S, can run in parallel with P0):** a `pull_request`/`push` workflow that runs `pytest --ignore=tests/mcp_tools -p no:randomly` on Python 3.11 with CPU torch, plus the new `tests/tools/`. Offline that selection gave 606 passed, 3 failed (all HF download errors); mark those 3 as `@pytest.mark.model` and deselect them. This gives P0 PRs automated checks before the full CI (P2) exists.

**Acceptance:** `git status` clean on `main` (apart from the analysis files under `docs/`); `pytest tests/tools -q` runs with no network and no HF cache; CI-lite is green on a test PR.

---

## P0 — security and data loss

Order inside P0: **tests first** (0.1, 0.2), then fixes (0.3, 0.4), then exposure hardening (0.5–0.7), then the one-line breakages (0.8, 0.9). Each item is its own PR.

### 0.1 Regression test: `remove_file_from_index` deletes unrelated files (issue #2) — first
- **Goal:** a failing test that reproduces repro [2] before the fix lands.
- **Files:** new `tests/tools/test_remove_file_from_index.py`.
- **Approach:** store chunks for `src/a.py`, `src/data.py`, `src/schema.py` (the stored path must have a directory prefix, otherwise `a.py` is an exact hit and the buggy fallback is never reached). Call `remove_file_from_index("a.py","p")` (the signature is `(file_path, project)`, `tools/management.py:668`). Add a second test: a one-character argument must not delete anything. Commit with `@pytest.mark.xfail(strict=True)` and flip it in 0.3.
- **Tests:** (a) the exact stored path `src/a.py` removes only that file; (b) the bare name `a.py` leaves `src/data.py` and `src/schema.py`; (c) an unknown name returns a "not found" message and deletes 0 chunks; (d) `a` (1 char) deletes 0 chunks; (e) path separators normalised (`src\a.py` vs `src/a.py`) still match exactly.
- **Prototype (already run on the snapshot):** `/workspace/pow-mcp-rag-new-analysis/proto_tests/test_proto_regressions.py` holds the first test of 0.1 and of 0.2. Both **fail on the current code** for the intended reason (remaining files / indexed `secret.txt`). Use them as the starting point.
- **Acceptance:** strict-xfail test fails for the right reason today (it asserts on remaining files, not on an exception).
- **Effort:** S · **Depends on:** Step 0.2 · **Risk:** low.

### 0.2 Regression test: path traversal in `add_pattern` / `add_folder` / `add_file` (issue #1) — first
- **Files:** new `tests/tools/test_path_sandbox.py`.
- **Approach:** build a temp tree `base/proj/` and `base/outside/secret.txt`. Mirror repro [3]–[5] and repro [D]. Call the `_add_*_sync` helpers (`management.py:42,171,288,431`).
- **Tests (strict xfail until 0.4):** `add_pattern(p, "../outside/*.txt")` indexes nothing and does not persist the pattern; `add_pattern(p, "/abs/**")` and `"**/../.."` are rejected; `add_folder(docs, "../../outside/*")` rejected; `add_file` of a file outside the allowed roots rejected; `base/sub/../../outside/x` rejected; a symlink inside the base that points outside is rejected; valid in-root patterns, and an in-root `excluded_dirs` entry, still work. Also assert that **`config.yaml` is unchanged** after a rejected call.
- **Effort:** S · **Depends on:** Step 0.2 · **Risk:** low.

### 0.3 Fix #2: exact-path deletion only
- **Files:** `tools/management.py:703-713`; `doc/TOOLS_GUIDE.md:345` (later, in 2.6).
- **Approach:** normalise the argument (`\`→`/`, strip leading `./`). Match the exact stored `file_path`. If there is no match, return the stored paths whose basename equals the argument as **suggestions** (no deletion). Add `dry_run` (default false) for an explicit preview. Delete the `endswith`/`in` fallback.
- **Acceptance:** 0.1 tests pass with the xfail removed; the doc no longer promises partial match; no other test depended on the fallback (run the full suite).
- **Effort:** S · **Depends on:** 0.1 · **Risk:** low. Behaviour change: callers that relied on a bare filename now get suggestions instead of a deletion. Record it in the changelog.

### 0.4 Fix #1: allowed roots and pattern validation
- **Files:** `tools/management.py:213, 334, 474, 541-545`; a new `src/rag_mcp/path_safety.py`; `config_loader.py` (new `security.allowed_roots`, default empty); `config/config.template.yaml` and the packaged copy (sync, see 1.1).
- **Approach:** one helper `resolve_within(base, candidate, allowed_roots)` that uses `Path.resolve()` and `is_relative_to`. It rejects absolute patterns, patterns with `..` segments, and symlink escapes. Apply it in `add_pattern`, `add_folder`, `add_file` **and** `add_project`. Per `ANALYSIS.md` #1, `add_project` already accepts any path by design, so the boundary must be explicit. `add_file`, `add_folder` and `add_pattern` are **always** confined to the project's own `base_path`. `security.allowed_roots` (default empty) additionally constrains `add_project`; while it is empty, `add_project` keeps today's behaviour and logs a warning once. Apply `excluded_dirs` and a deny-list (`.env`, `*.pem`, `.git/`) as `indexing_pipeline.py:85-90` does. Fail before touching `config.yaml`.
- **Acceptance:** 0.2 tests pass (xfail removed); `repro_tools.py` [3]–[5] show "rejected"; a documented `security.allowed_roots` setting; error messages name the rule that failed and never echo file content.
- **Effort:** M · **Depends on:** 0.2 · **Risk:** medium. A user with project paths outside the default roots needs a config entry. Mitigation: a clear error message, and the template documents it.

### 0.5 HTTP exposure (issue #3)
- **Files:** `server.py:302-343` (`_http_host = "0.0.0.0"` is hardcoded), `_server.py:182`, `docker-compose.yml:46`, `start-http.ps1`, `doc/` (HTTP section).
- **Approach:** (1) default host `127.0.0.1`, with `MCP_HTTP_HOST` (new) for containers; the Docker image sets `0.0.0.0` inside the container, and compose publishes `127.0.0.1:8000:8000`. (2) A bearer token (`MCP_HTTP_TOKEN`); non-loopback binding without a token refuses to start. (3) Pass `TransportSecuritySettings` with `allowed_hosts` / `allowed_origins` when the host is not localhost (today `server.py:190-195` enables protection only for localhost). Check the installed FastMCP's exact auth hook before choosing the mechanism.
- **Tests:** unit test for host/token resolution (pure function, no server). Integration test with a real `uvicorn` on a free port: no token → 401; right token → 200; bad `Host` header → rejected (FastMCP's transport security answers 4xx, 421 expected; confirm against the installed version). The 3 skipped container tests stay skipped until 2.5.
- **Acceptance:** `python server.py --http` listens on 127.0.0.1 only (assert via `ss`/socket test); starting with `MCP_HTTP_HOST=0.0.0.0` and no token fails with a clear message; the doc states this.
- **Effort:** M · **Depends on:** nothing (can parallelise with 0.3/0.4) · **Risk:** medium. Breaking for LAN users and for existing `mcp.json` HTTP entries (they need the token header). Ship with a migration note and a minor version bump.

### 0.6 README auto-approve guidance (issue #4)
- **Files:** `README.md:99-104`.
- **Approach:** keep only read tools in `autoApprove`; move `add_project`, `add_file`, `add_folder`, `add_pattern`, `remove_*`, `clear_project_index` out. Add a short threat-model paragraph (prompt injection can call write tools).
- **Acceptance:** no write tool in any sample `autoApprove`. Also check `scripts/setup_mcp_config.py` and `tests/server/test_setup_process.py:140+` for the same list.
- **Effort:** XS · **Depends on:** 0.4 (so the text can mention `allowed_roots`) · **Risk:** none.

### 0.7 Wrong package name in `setup-pypi.bat` (issue #34, DE-N1/N2)
- **Files:** `setup-pypi.bat:123,137,149,157`; `scripts/setup_mcp_config.py:23,102-103,137`.
- **Approach:** install `pow-rag-mcp`; keep the **console script** name `rag-mcp`. Use one constant for the distribution name. Do not run the changed script against the real PyPI during testing; put a stub `uv` first on `PATH` (the script has no dry-run mode).
- **Tests:** `tests/packaging/test_names.py` parses `pyproject.toml` `[project].name` and asserts every `uv tool install`/`--package` occurrence in `*.bat`, `*.sh`, `*.md` uses it; asserts the default in `setup_mcp_config.py`.
- **Acceptance:** the test passes and fails if the name is changed in any script.
- **Effort:** S · **Depends on:** nothing · **Risk:** low. The `.bat` cannot be run on Linux; verify by reading plus the name test, and ask the owner to run it once on Windows.

### 0.8 Compose volume typo (issue #23, DE-C1)
- **Files:** `docker-compose.yml:32`.
- **Approach:** remove the extra `-`.
- **Tests:** `tests/packaging/test_compose.py` parses the YAML and asserts every service volume source is declared under `volumes:` or is a bind path. Later (2.5) CI runs `docker compose config -q`.
- **Acceptance:** `docker compose -f docker-compose.yml config -q` exits 0 on the owner's machine (it exited 1 before).
- **Effort:** XS · **Depends on:** nothing · **Risk:** none.

### P0 exit criteria
`repro_tools.py` and `repro_bugreport.py` [D] no longer show the vulnerable behaviour; the new tests pass in random order; the full suite is still 664 + new tests passing.

---

## P1 — correctness and robustness

### 1.1 Template drift and the query instruction (issue #5, DE-T1/T2) — first in P1
- **Files:** `src/rag_mcp/data/config.template.yaml`, `config_loader.py:114,118,133`, `scripts/sync_package_data.py`, new `tests/packaging/test_package_data_sync.py`.
- **Approach:** (1) the test first: every file in `config/` that has a packaged copy must equal it, ignoring only the intentional differences (`server_info.json` is generated, see 2.3). (2) Run the sync script. (3) Change the dataclass default for `query_instruction` to `""` for non-BGE-small models, and make the default model consistent in all five places. Keep `encode_query()` usage in mind: the installed sentence-transformers has `encode_query`/`encode_document`, and DE Tier 1 #8 proposes using them (evaluate, do not assume).
- **Tests:** sync test; a config round-trip test asserting no instruction is prepended for bge-m3; keep the existing BGE-small behaviour covered.
- **Acceptance:** a clean wheel install writes a config with `query_instruction: ""`; the sync test fails when either copy changes alone. Re-run the relevance check from the earlier benchmark and record before/after.
- **Effort:** S · **Depends on:** none · **Risk:** medium. Existing pip users' indexes were built with documents only, so changing the *query* side takes effect immediately and should improve recall; no reindex needed. Mention it in the release notes.
- **Note:** `detection_rules.json` differs only in whitespace; sync it too.

### 1.2 Stamp collections and stop swallowing search errors (issues #31, #16, #32; OBS-P0-3; DE-S1/S2; KIRO requirement on collection stamp)
- **Files:** `chroma_store.py:36-45, 52, 60`; `tools/search.py:82, 101, 282, 330, 357, 437, 452, 209-214, 248, 257`; `embedding_generator.py` (expose model name and dimension).
- **Approach:** (1) stamp `{embedding_model, embedding_dim, query_instruction}` at collection creation; for old collections without a stamp, stamp on first successful write and warn. (2) Check at query and upsert time and return an actionable message ("index built with X, configured Y; reindex with …"). (3) Catch `chromadb.errors.InvalidArgumentError` separately; keep `continue` only for optional collections, and record per-collection errors as `search_logs` already does. (4) Replace the `"No results" in text` checks with structured returns from the `_sync` helpers. Reuse the `.kiro/specs/docker-deploy-hardening` requirements for the stamp, and do **not** write a second design.
- **Tests (using `fake_ctx`):** dimension mismatch returns the mismatch message, not "No results" (repro [A]); same-dimension model swap detected via the stamp; one failing collection among three still returns results plus a warning; a chunk containing "No results" no longer hides the Declarations section (repro [B]).
- **Acceptance:** [A] and [B] repro scripts print the new behaviour; `tool_call` events carry `outcome="error"` for a total failure (ties to 1.10).
- **Effort:** M–L · **Depends on:** Step 0.2 · **Risk:** medium (user-visible message changes; stamping must not block legacy indexes).

### 1.3 Model lifecycle and concurrency (issues #6, #7 [observed in `doc/TROUBLESHOOTING.md`: "Already borrowed"], #8)
- **Files:** `server.py:69-92, 262-291`; `embedding_generator.py:58-68`; `reranker.py`; sync tools listed in issue #8.
- **Approach:** (1) background loader takes `_embedding_lock`, wraps in `try/finally`, records the exception and sets the event so waiters fail fast. (2) A lock (or a single-worker executor) around `encode()` and `rerank()`; **measure first** (the 664-test suite plus a small throughput script) so a lock does not cost more than it saves. (3) Make the 10 sync tools `async` with `anyio.to_thread.run_sync`, the same wrapper the other 11 use (for example `management.py:39`).
- **Tests:** a fake loader that raises → waiters get the error within a short timeout (no 30 s wait); a fake loader that sleeps → exactly one `load()` call; concurrent `encode` calls through a fake model that asserts it is not re-entered; a test that a sync tool no longer blocks the loop (the event loop keeps ticking).
- **Acceptance:** all new tests pass; `get_metrics` etc. still return the same output.
- **Effort:** M · **Depends on:** `fake_ctx`; do before 3.2 (lazy loading) · **Risk:** medium (locking can serialise throughput; keep the lock scope tiny).

### 1.4 Atomic config save (issue #11)
- **Files:** `config_loader.py:190-194`.
- **Approach:** write to a temp file in the same directory, `fsync`, `os.replace`; guard with a process lock (`threading.RLock`). Leave cross-process locking out; document it.
- **Tests:** a concurrent-writers test (many threads call `add_*` on different names; the final file parses and contains all names); a crash-simulation test (monkeypatch `os.replace` to raise; the old file is intact).
- **Effort:** S · **Depends on:** nothing · **Risk:** low.

### 1.5 Storage path resolution (issue #9)
- **Files:** `indexer.py:120-121`, `_indexer.py` (same), `server.py:135-136`, `_server.py`.
- **Approach:** one `resolve_storage_path(config, config_dir)` in `paths.py`, used by all four entry points.
- **Tests:** run the resolver with a relative path from two working directories; assert the same result. A subprocess test running `python indexer.py` from `tmp_path` against the repo config.
- **Effort:** S · **Depends on:** nothing · **Risk:** medium. Users who already indexed from a different CWD have a stray `./data`; document a one-time move.

### 1.6 `add_pattern` / `add_folder` metadata (issue #10)
- **Files:** `tools/management.py:541-545, 381-388, 504`.
- **Approach:** pass `chunk_metadatas(...)` in `add_pattern`; persist one pattern per detected type in `add_folder` (or a `type` per file). Remove the unused import.
- **Tests:** after `add_pattern`, chunks have a `breadcrumb`; after `add_folder` with `.md` files plus a reindex of a changed file, `search_specs` still finds it.
- **Effort:** S · **Depends on:** 0.4 (same lines — merge order) · **Risk:** low.

### 1.7 `get_document` overlap duplication (issue #21)
- **Files:** `tools/documents.py:63`, `chunker.py:10-14, 738-743`, `indexing_pipeline.py` (store offset in metadata).
- **Approach:** store each chunk's own-text start offset; strip the overlap when reconstructing. Fall back to the current behaviour for old chunks that lack the field.
- **Tests:** property test (Hypothesis is already used in the repo): for random text, `reconstruct(chunk(text)) == text` (modulo normalisation); the repro [C] numbers (2,044 → 2,821) become equality.
- **Effort:** M · **Depends on:** nothing · **Risk:** medium (touches the indexing metadata; new field is additive).

### 1.8 Background prune (issue #22)
- **Files:** `indexing_pipeline.py:155`, `server.py:179-248`.
- **Approach:** call `prune_project` after the reindex when a new setting `indexing.prune_on_reindex` is true (default false for one release, then true). Never prune when the project's base path is unreadable (guard against deleting everything because a drive is not mounted).
- **Tests:** deleted file disappears after reindex when enabled; with the base path missing, nothing is pruned.
- **Effort:** S–M · **Depends on:** 0.3 · **Risk:** medium (data deletion; hence the guard and the opt-in default).

### 1.9 Low-risk robustness batch (one small PR per row, or grouped by file)
| Issue | Fix | Test | Effort |
|---|---|---|---|
| #14 `log_pipeline.py:116-130` | add `dmp_fallback_*` fields to `config_models`, or guard with `getattr` | unit test calling `select_parser` with real settings (mypy found it) | S |
| #15 cancel dead code | either add a `cancel_indexing` tool, or remove the flag and checks | tool test, or delete tests | S |
| #17 unbounded `$contains` | cap fan-out and result sizes | fake store with many collections | S |
| #18 `startswith(prefix)` | match `prefix + "_"` | collections `rag_x` and `ragtime_y` | XS |
| #19 remote `url` as `host=` | parse scheme, host, port, ssl | table test of URLs | S |
| #20 latin-1 before cp1252 | try utf-8, then cp1252, then latin-1 | bytes fixtures (`0x80`–`0x9f`) | XS |
| #28 `int()` on bad port | friendly error and exit code 2 | CLI test with `--port abc` | XS |
| #29 `list_projects` count | count configured, not collections | count-with-removed-project test | XS |

### 1.10 Exceptions that escape a tool body (OBS-P0-2, tool-call-outcome Part 4)
- **Files:** `tools/helpers.py`, `observability.py`, all tool bodies (via a decorator).
- **Approach:** `ToolCall.unhandled(exc)` and a decorator that records `outcome="error"`, `error_type` and a truncated message, then re-raises (or returns a standard error text). Follow `tool-call-outcome/plan.md` Part 4 and the observability plan; do not redesign.
- **Tests:** per the plan's "Done when": make `store.list_collections` raise, assert one `tool_call` event with `outcome="error"`.
- **Effort:** M · **Depends on:** 1.2 · **Risk:** low.

### 1.11 Observability leftovers (committed-plan numbering: OBS-P1-4, P2-4, P2-5, P3-4, P3-5; ANALYSIS #41)
- **P1-4 `run_id`, `component`, `version` in the envelope (#41)** — S. Replay counts distinct `run_id`, falling back to `pid`. Test from the plan: two simulated runs with the same `pid` → `process_count == 2`; old records still replay.
- **P3-4 one `configure_from_config()`** (the same call is in `server.py:145`, `_server.py:122`, `indexer.py:50`, `_indexer.py:91`) — S. **Do this first**, so the new settings (here and in 1.12/1.13) have one home.
- **P3-5 file-sink message vs behaviour** (`observability.py:300-316` says "disabled" but retries on every event) — XS. Either set a flag or change the message.
- **P2-4 nested-call correlation** — M, optional; depends on 1.10 (shares its context var).
- **P2-5 rotation** — M, optional (329 bytes per event measured, so growth is slow). Two processes write the same file; rotate only at process start or skip-and-retry, as the plan says.
- **Not planned:** P3-1 (stderr write lock). The committed plan marks it "not reproduced" and repro_obs.py [3] agrees (12,000 intact lines from 8 threads). Revisit only if a broken line is ever seen.
- **Tests:** each item has a "Done when" in the committed plan; copy them into `tests/observability/`.
- **Depends on:** 1.10 (for P2-4) · **Risk:** low, except rotation (medium).

### 1.12 A stderr pipe nobody drains blocks the server (issue #39; OBS-P0-1 "related risk", P2-7)
- **Goal:** a client that never reads the child's stderr must not stall tool calls.
- **Files:** `observability.py:282-289` (`_write_stderr_line`), `server.py`/`_server.py` startup, `doc/OBSERVABILITY.md`.
- **Approach:** (1) first step, S: `RAG_OBSERVABILITY_STDERR=0|1` (and `RAG_OBSERVABILITY_FILE`), as plan P2-7, with a documented way to turn stderr events off. (2) second step, M: a bounded queue and one writer thread for stderr that drops events (counting `dropped_events`, which the committed plan's P0-1 also asked for) when the pipe is full, instead of blocking the caller. Keep file writes synchronous.
- **Tests:** a subprocess test that connects stderr to a pipe it never reads, emits 5,000 events and must finish inside a timeout (`repro_obs.py` [1] is the starting point; today it hangs after about 160 events). A unit test for the drop counter.
- **Acceptance:** repro [1] finishes; `get_metrics` shows `dropped_events > 0` after the test; with `RAG_OBSERVABILITY_STDERR=0` nothing is written to stderr.
- **Effort:** S + M · **Depends on:** 1.11 (`configure_from_config`) · **Risk:** medium (a writer thread and drop policy are new behaviour; clients that parse stderr might see gaps, so document it).

### 1.13 Bounded params, redaction, private log file (issue #40; OBS-P1-3, P3-6) — **contract change**
- **Files:** `observability.py:_sanitize_params`, `_write_file_line`, `doc/OBSERVABILITY.md` (and the bundled copy via `scripts/sync_package_data.py`), `tests/observability/` (the test that pins "other params untouched").
- **Approach:** truncate every string param to a limit (the plan suggests 500, `query` stays 100) and build `message` from the truncated values; create the log file `0600` on POSIX; optional `RAG_OBSERVABILITY_REDACT_QUERIES=1` stores a hash and length instead of the query. No whole-line cap (it would break the one-schema property).
- **Tests:** a 5,000-char `pattern` yields a line under about 1 KB; a `token=…` value is not stored when redaction is on; `stat` mode is `0600`; the changed documented-contract test is updated in the same PR.
- **Acceptance:** repro_obs.py [2] shows a short line and mode `0600`.
- **Effort:** S–M · **Depends on:** Step 0.1a/b, 1.11 · **Risk:** low–medium (needs Paulo's yes: it changes a documented behaviour).

### 1.14 Concurrent ChromaDB access (issue #42; TS entries at `doc/TROUBLESHOOTING.md:58-75`)
- **Goal:** the server and an indexer (or two indexers) must not corrupt the shared persistent directory, and re-indexing should show up without reconnecting.
- **Approach:** (1) investigation, S, in a throwaway volume: reproduce the documented stale-results and exit-139 cases; measure what actually breaks. (2) Guard, M: a lock file in the data directory that makes a second writer refuse to start with a clear message, or run Chroma as a server and point both processes at it. Decide after (1).
- **Tests:** a two-process test against a temp directory (marked `@pytest.mark.slow`); a unit test for the lock.
- **Acceptance:** a second indexer exits with a clear message; the documented reproduction no longer corrupts the index.
- **Effort:** S + M · **Depends on:** nothing (can run beside 1.5) · **Risk:** medium (the crash was not reproduced in this analysis; the investigation step may downgrade it).

---

## P2 — docs, CI, packaging, Docker

### 2.1 Fake embedder for the server tests (issue #13)
- **Files:** `server.py:288-291`, `tests/mcp_tools/conftest.py:61-74`.
- **Approach:** inject the embedder by a factory (`RAG_EMBED_BACKEND=fake` or a module-level hook) so importing `server` with `--no-reindex` does not load bge-m3. Keep one `@pytest.mark.model` integration test that uses the real model.
- **Acceptance:** `pytest tests/mcp_tools` passes offline with an empty HF cache. Total run time drops.
- **Effort:** M · **Depends on:** 1.3 (touches the same startup code) and `fake_ctx` · **Risk:** low.

### 2.2 Real CI (issue #12)
- **Files:** `.github/workflows/ci.yml` (new), `pyproject.toml` (ruff/mypy/coverage config).
- **Approach:** on PR and push: Python 3.11–3.13 matrix, CPU torch, `pytest -m "not model and not docker"`, coverage with a floor 2 points under the then-current value (baseline 73.3%), `ruff check` with `select = ["E9","F","B","S"]` fixing the 10 unused imports and 1 unused variable first and recording the remaining findings in `per-file-ignores` (ruff has no baseline-file feature; the 3 bind-all findings go away with 0.5), mypy on `rag_mcp` non-blocking at first (155 lines of errors, 122 are `union-attr`), `uv lock --check` once #25/#36 are resolved. One scheduled job runs the model-backed tests with a cached HF cache.
- **Acceptance:** CI is green on `main`; a deliberately broken PR fails it; release workflow unchanged except that it also needs this workflow to pass.
- **Effort:** M · **Depends on:** 2.1 (so the matrix does not download 2.2 GB per cell), 1.1 (sync test) · **Risk:** low.

### 2.3 Versioning and package hygiene (issues #25, #26, #27, #36)
- **Files:** `uv.lock`, `pyproject.toml`, `config/server_info.json`, `setup.sh:74`, `setup.bat:81`, `_server.py:170`, `doc/PIP_INSTALL_GUIDE.md`, `src/rag_mcp/__init__.py`, wheel layout.
- **Approach:** derive the version from `pyproject.toml` (`importlib.metadata`) and drop duplicated literals. Regenerate or delete `uv.lock` (decision needed: it currently pins `mcp 2.0.0` against `mcp<2.0.0`). Pin the inference stack (`sentence-transformers>=5,<7`, `transformers`, `torch==2.*` from the CPU index). Move `scripts/` under `rag_mcp/` and rename the `discover` console script, updating every caller (`setup*.bat`/`.sh`, `scripts/` imports, tests). Remove or lazily define `__all__`; add `__version__`.
- **Tests:** version-consistency test across the files above; `python -m build` + `twine check` + clean-venv `pip install` smoke test (the steps I ran in `pkgcheck/`) as a CI job; `from rag_mcp import *` works.
- **Effort:** M–L · **Depends on:** 2.2 · **Risk:** medium (renaming the console script is a breaking change for anyone using `discover`; keep an alias for one release).

### 2.4 Setup scripts and one deployment contract (issues #33, #35, #37, #30, DE-P*, KIRO)
- **Files:** `setup-docker.bat`, `setup-docker.sh`, `setup.sh:97`, `setup.bat:104`, `scripts/setup_mcp_config.py`, `tests/server/test_setup_process.py`, new `docker/defaults.env`.
- **Approach:** one `defaults.env` (`IMAGE`, `DATA_VOLUME`, `MCP_SERVER_NAME`, models) read by `.bat`, `.sh`, compose and `setup_mcp_config.py`; `.sh` gets the exec bit and the `.bat` flags; fix the smoke-test path; print the real config location (#30); make the setup test call the real `setup_mcp_config` instead of a copy. Use `.kiro/specs/docker-deploy-hardening` tasks as the checklist; move that spec into the tracked `doc/specifications/` if the owner wants it reviewable.
- **Tests:** the name-consistency test from 0.7 extended to the contract file; `bash -n` and `shellcheck` on `.sh` in CI; the real-script test (#37).
- **Effort:** L · **Depends on:** 0.7, 0.8, 2.3 · **Risk:** medium (`.bat` behaviour can only be checked on Windows; plan one manual run by the owner).

### 2.5 Docker image hardening and CI build (issues #24, #38, DE-D*, DE-R3)
- **Files:** `Dockerfile`, `docker-compose.yml`, `docker/entrypoint.sh`, `.github/workflows/docker.yml` (new).
- **Approach:** `ARG EMBED_MODEL/RERANK_MODEL` feeding the warm-up and recorded in the image; startup check that the configured model is in the baked cache (clear error instead of an offline failure); conditional `HF_HUB_OFFLINE`; non-root `USER` owning `/app/data`; fix the garbled comment and the no-op `pip uninstall`; default `CMD` with `--no-reindex`; named volume for the model cache (optional). CI: `docker compose config -q`, image build, `--list-tools`, index a fixture repo and assert one search hit, image size budget. Then enable the 3 skipped container HTTP tests there.
- **Acceptance:** CI image job green; container runs as non-root and can write the data volume; a wrong model name fails fast with a readable error.
- **Effort:** L · **Depends on:** 0.5, 0.8, 1.2 (stamp), 2.4 · **Risk:** medium–high (cannot be validated on the analysis box, which has no Docker daemon; validate in CI and on the owner's machine).

### 2.6 Documentation (sections 4 and 8 of the analysis)
- **Files:** `doc/TROUBLESHOOTING.md` (remove or update the stale `--project` entry, #43: the indexer now exits 1 with a message, `indexer.py:137-144`; drop the "Already borrowed" workaround once 1.3 lands), `doc/ARCHITECTURE.md` (models, startup, tree, `.kiro` location), `doc/CLI_REFERENCE.md:23`, `doc/TOOLS_GUIDE.md` (add `add_pattern`, `index_log_file` default, `remove_file_from_index` semantics), `README.md` (deployment modes, llamaindex), `doc/Docker_deploy_eval.md` (add a "snapshot of an older state; see ANALYSIS" banner, or archive it).
- **Tests:** a docs test that the tool list in `TOOLS_GUIDE.md` equals the registered tools (`--list-tools`); the repo already has `tests/observability/test_docs.py` for the pattern.
- **Effort:** M · **Depends on:** 0.3, 0.5, 1.x (so the docs describe the final behaviour) · **Risk:** none.

---

## P3 — enhancements (each needs a go/no-go from the owner)

| # | Item | Source | Effort | Depends on |
|---|---|---|---|---|
| 3.1 | Collapse `server.py`/`_server.py` and `indexer.py`/`_indexer.py` into `rag_mcp`, thin shims at the root; generate `src/rag_mcp/data/*` at build time | analysis P2.1, KIRO deferred, DE Tier 2 #13 | L | 1.5, 1.3, 2.3; best done after P1 so fixes are made once, not twice |
| 3.2 | Lazy model load in a worker thread started from the server lifespan; fast `--list-tools` and handshake | analysis P2.2, ARCHITECTURE claim | M | 1.3, 3.1 |
| 3.3 | Performance: configurable `batch_size` (`embedding_generator.py:40,55`), concurrent collection queries, cached per-file hashes (`chroma_store.py:69-77`) | analysis P3 | M | 1.2 |
| 3.4 | Stage timings in `tool_call` events; rest of the observability P2/P3 list | OBS-P2-1…P3 | M each | 1.10, 1.11 |
| 3.5 | Labelled relevance benchmark (Recall@5, MRR) and a regression gate | analysis P4.2 | M | 1.1 |
| 3.6 | `--estimate` constant measured per model (10 KB vs 14.7–17.7 KB reported), `chunk_size` vs model window warning | #38, KIRO deferred | S | 1.2 |
| 3.7 | ONNX / no-torch image (target < 1 GB) | DE Tier 3 | L | an explicit owner decision on "any HF model" vs "published ONNX exports" |
| 3.8 | `trust_remote_code` as a config option; add `einops` | DE-D3 | S | 2.5; not needed for bge-m3 |
| 3.9 | Coverage push on `file_reader`, `pdf_*`, `log_pipeline`, `indexing_pipeline` | analysis P1.2 | M | 2.2 |

---

## Dependency graph (short)

```
Step 0 ──► 0.1 ─► 0.3 ─┬─► 1.8
        └► 0.2 ─► 0.4 ─┴─► 1.6
        └► fake_ctx ───► 1.2 ─► 1.10 ─► 1.11
                     └─► 1.3 ─► 2.1 ─► 2.2 ─► 2.3 ─► 2.4 ─► 2.5
0.5, 0.6, 0.7, 0.8, 1.1, 1.4, 1.5, 1.7, 1.9 : independent (0.6 after 0.4)
1.11 (configure_from_config) ─► 1.12, 1.13 ;  1.14 independent (investigation first)
2.6 after the fixes it documents.  P3 after P1 (3.1 especially).
```

## Branch and PR strategy

- **One PR per numbered item**, from a branch named `<type>/<item>-<slug>`, for example `fix/0.3-remove-file-exact-match`, `test/0.1-remove-file-regression`, `ci/2.2-pr-workflow`. Squash-merge into `main`; conventional-commit titles (`fix:`, `test:`, `ci:`, `docs:`, `build:`).
- **Tests-first pairs:** 0.1→0.3 and 0.2→0.4 are two PRs each (or one PR with two commits: failing strict-xfail test, then the fix that removes the marker). Reviewers can then see the failure before the fix.
- Keep a PR under roughly 400 changed lines. Items marked L (2.4, 2.5, 3.1) are split by the sub-bullets in their *Approach*.
- Behaviour changes (0.3, 0.4, 0.5, 1.5, 1.8, 2.3) get a changelog line and are grouped into one minor release (**1.3.0**). Bug-fix-only items can go in a patch release 1.2.2 ahead of it: 0.1–0.3, 0.7, 0.8, 1.1, 1.4.
- Until 2.2 lands, run the verification checklist below by hand on every PR, and rely on CI-lite (Step 0.3) for the unit tests.
- Do not rewrite or force-push already-pushed history; the 5 local commits are handled in Step 0.

## Verification checklist (per PR, and once before each release)

1. (Baseline after Step 0: `tests/observability` 378 passed, `observability.py` 99% covered; full suite 664 passed / 5 skipped.) `pytest -q -p no:randomly` and `pytest -q -p randomly` (one random seed) → no failures; test count = previous (664 + added) and skipped ≤ 5 (+ explicitly deselected).
2. Py 3.11 and 3.12 both green.
3. The regression test for the item fails on `main` and passes on the branch (show both logs).
4. `python repro_tools.py` and `python repro_bugreport.py` outputs match the "after" column recorded in the PR for the item.
5. `ruff check` has no new findings versus the baseline; `mypy` error count did not increase.
6. Coverage did not drop below the floor (baseline 73.3% of `src/rag_mcp`).
7. `python -m build` + `twine check dist/*` pass; a clean-venv install of the wheel runs `rag-mcp serve --list-tools` and lists 21 tools (22 if `cancel_indexing` is added, #15).
8. For config or template changes: the packaged-data sync test passes.
9. For Docker or setup changes: `docker compose config -q` exits 0; image build and one search hit in CI; a manual `.bat` run by the owner on Windows.
10. Docs touched by the change are updated in the same PR; the tool list test passes.
11. No secrets or machine paths added (`git diff` scan for tokens, `D:\`).

## Risks and decisions needed from the owner

| Decision | Needed by |
|---|---|
| Approve Commit A and Commit B (Step 0.1a/b), and decide what to do with the 5 unpushed commits | Step 0 |
| Is a documented-behaviour change acceptable for param truncation and `0600` log files? | 1.13 |
| Is a stderr writer thread that may drop events acceptable? | 1.12 |
| Default `security.allowed_roots` and whether `add_project` may stay unrestricted | 0.4 |
| Is a breaking default (localhost bind + token) acceptable in 1.3.0? | 0.5 |
| Keep or delete `uv.lock`; the Python versions to support | 2.3 |
| Track the `.kiro/specs` in git or keep them local | 2.4 |
| Is sub-1 GB image a real requirement (ONNX trade-off)? | 3.7 |

## Coverage matrix (every issue and report item has a home)

| Issue / item | Plan item | | Issue / item | Plan item |
|---|---|---|---|---|
| #1 | 0.2, 0.4 | | #22 | 1.8 |
| #2 | 0.1, 0.3 | | #23 | 0.8 |
| #3 | 0.5 | | #24 | 2.5 |
| #4 | 0.6 | | #25 | 2.3 |
| #5 | 1.1 | | #26 | 2.3 |
| #6 | 1.3 | | #27 | 2.3 |
| #7 | 1.3 | | #28 | 1.9 |
| #8 | 1.3 | | #29 | 1.9 |
| #9 | 1.5 | | #30 | 2.4 |
| #10 | 1.6 | | #31 | 1.2 |
| #11 | 1.4 | | #32 | 1.2 |
| #12 | 2.2 | | #33 | 2.4 |
| #13 | Step 0.2, 2.1 | | #34 | 0.7 |
| #14 | 1.9 | | #35 | 2.4 |
| #15 | 1.9 | | #36 | 2.3 |
| #16 | 1.2 | | #37 | 2.4 |
| #17 | 1.9 | | #38 | 2.5, 3.6, 3.8 |
| #18 | 1.9 | | OBS-P0-2 / P2-4, P2-5, P3-4, P3-5 | 1.10 / 1.11 |
| #19 | 1.9 | | OBS-P0-3 / OBS-P0-1 residual | 1.2 / 1.12 |
| #20 | 1.9 | | OBS-P1-3, P3-6 / OBS-P1-4 | 1.13 / 1.11 |
| #21 | 1.7 | | OBS-P2-1…P2-3, P2-6…P2-8, P3-2, P3-3 | 3.4 |
| DE-C1 | 0.8 | | DE-S1/S2 | 1.2 |
| DE-T1/T2 | 1.1 | | DE-N1/N2 | 0.7 |
| DE-D1…D9 | 2.5 (D3 → 3.8) | | DE-R1/R2 | 2.3 |
| DE-P1…P8 | 2.4 | | DE-R3/X1/X2 | 2.2, 2.4, 2.5 |
| DE Tier 3 | 3.7 | | KIRO deferred items | 3.1, 3.6 |
| #39 | 1.12 | | #42 | 1.14 |
| #40 | 1.13 | | #43 | 2.6 |
| #41 | 1.11 | | OBS-P3-1 | not planned (not a defect) |
| U1, U5, U6 | Step 0.1b | | U2, U3, U4, U7 | Step 0.1a (U3: optional one-time warning for non-finite durations, XS) |
| TS "Already borrowed" | 1.3 (#7), 2.6 | | TS "--project silently does nothing" | 2.6 |
| Analysis section 6: P0.1→0.1–0.5; P0.2→1.1; P0.3→1.3; P0.4→0.7, 0.8; P0.5→1.2; P0.6→2.4, 2.5 | | | | |
| Analysis section 6: P1.1→2.2; P1.2→3.9; P1.3→2.5; P2.1→3.1; P2.2→3.2; P2.3→2.5; P3.1–P3.4→3.3, 3.4; P4.1→2.6; P4.2→3.5; P4.3→Step 0 | | | | |

## Rough total

Summing the item estimates (S = up to 0.5 day, M = 0.5–2, L = 2–5): Step 0 ≈ 1 day (the two commits are XS each); P0 ≈ 3–6 days (0.4 and 0.5 dominate); P1 ≈ 13–21 days (1.2, 1.3, 1.7, the 1.9/1.11 batches, and the new 1.12–1.14); P2 ≈ 11–20 days (2.3, 2.4 and 2.5 dominate and need Docker and Windows checks). P0 to P2 together ≈ 28–48 working days. P3 is open-ended; 3.1 alone is about 3–5 days. The numbers assume one developer and no surprises in FastMCP's auth hooks (0.5) or in the Windows scripts (2.4).
