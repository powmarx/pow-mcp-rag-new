# pow-mcp-rag-new — deep analysis

- **Analysed:** `D:\GitHub\pow-mcp-rag-new` on Tranca-Ruas. Branch `main` at `8c6971b`, which is 5 commits ahead of `origin/main` (not pushed), plus the uncommitted working-tree changes listed in §2.3.
- **Date:** 2026-12-03 (America/Sao_Paulo).
- **Method:**
  - I read-only zipped the 165 tracked files into a temporary archive, copied it to the analysis box, and deleted the archive on the Windows machine.
  - Everything was read, built and tested on the box. Nothing in the repo was modified.
  - Line numbers refer to that working-tree snapshot.
- **Evidence:** every claim cites a file:line, a command in the appendix, or a log under `logs/` next to this file. The reproduction scripts are `repro_tools.py` (security and behaviour bugs) and `repro_bugreport.py` (cross-check, section 8).

---

## 1. Executive summary

**Overall.** The project is in good shape on testing and observability:

- **664 tests pass** and 5 are skipped. That holds on Python 3.12 and 3.11, and in three random-order runs.
- Line coverage of `src/rag_mcp` is **73%**.
- The observability layer is unusually thorough.

The main risks sit elsewhere: the MCP tool input handling, a configuration drift that silently changes retrieval for pip/uvx users, and docs and CI that have fallen behind the code.

**Top findings**

1. **Path traversal and out-of-root indexing through MCP tools (High).**
   - `add_pattern`, `add_folder` and `add_file` accept `..`, absolute paths and files outside the project root.
   - Whatever they index can then be read back through `search_docs`. `get_document` blocks `..`; search does not.
   - Reproduced (repro [3]–[5]). This is worse in HTTP mode, which binds `0.0.0.0` with no authentication and no DNS-rebinding protection (#2). The README also auto-approves the write tools for Kiro.
2. **`remove_file_from_index` deletes the wrong files (High, data loss).**
   - After an exact-path miss, it deletes every chunk whose path *contains* the argument.
   - Asking to remove `a.py` also deleted `data.py` and `schema.py` (repro [2]). A one-character argument could wipe a project.
3. **pip/uvx installs apply a BGE-small query instruction to bge-m3 (Medium–High, silent quality loss).**
   - The packaged template `src/rag_mcp/data/config.template.yaml` lost the `query_instruction: ""` line that `config/config.template.yaml:8` has.
   - So `EmbeddingConfig`'s default `"Represent this sentence for searching relevant passages: "` (`config_loader.py:118`) is prepended to every query.
   - The bge-m3 model card says *"BGE-M3 … no longer requires adding instructions to the queries"*.
   - Verified both in the repo (repro [1]) and in a clean wheel install.
4. **Docs make claims the code no longer supports.**
   - `rag-mcp serve` "background reindex on startup" (`doc/CLI_REFERENCE.md:23`) does not exist in pip/uvx installs; the inline server has no reindex path (`_server.py:155-157`).
   - "startup under 1 second" (`ARCHITECTURE.md:36`) is false for `--no-reindex` and for pip installs: the embedding model is loaded synchronously before serving. I measured *"Model ready (10972ms)"* for `rag-mcp serve --list-tools`.
   - ARCHITECTURE still documents bge-small and MiniLM as the defaults.
   - TOOLS_GUIDE lists 20 tools; the server registers 21 (`add_pattern` is missing).
5. **CI only runs on `v*` tags.**
   - There is no PR or push CI, no lint or type check, and a single Python version (`.github/workflows/release.yml:3-7,19`).
   - The test job needs the ~2.2 GB bge-m3 weights, because importing `server.py` with `--no-reindex` loads the model at import time. Offline, the `tests/mcp_tools` package fails to collect.
6. **Packaging and versioning drift.**
   - `uv.lock` records `pow-rag-mcp 1.0.0`, so `uv lock --check` fails.
   - `config/server_info.json` says 1.0.0; the packaged copy says 1.2.1.
   - The wheel installs a generic top-level `scripts` package and a `discover` console script into site-packages.
   - `from rag_mcp import *` raises `AttributeError`.
7. **Server concurrency and robustness gaps.**
   - Ten of the 21 tools are plain `def`, so FastMCP runs them on the event loop.
   - Embedding `encode()` is not serialized even though the code says the model is not thread-safe.
   - A failed background model load leaves its waiters blocked.
   - `config.yaml` is rewritten non-atomically from several threads.
   - `indexer.py` resolves a relative `storage.path` against the current directory, while `server.py` resolves it against the script directory.

8. **Bug-report cross-check (section 8).** No file is titled a bug report. `Docker_deploy_eval.md` is a Docker evaluation (not the bug report). The best candidate for "the detailed bug list" is the observability-hardening plan, cross-checked item by item in 8.2, plus `doc/TROUBLESHOOTING.md` (8.6). Together they added #39–#43, raised #23 to Medium (the compose file is invalid, verified) and moved #7 to *observed*.

9. **Uncommitted observability changes (section 9).** Seven files that harden the observability layer. The code, tests and docs are correct and covered (378 tests pass, 99% of `observability.py`, no changed line uncovered), but the working-tree `plan.md` is an older draft that would erase the committed review if committed (U1). Safe to commit except that file.

**Test results at a glance**

| Run | Result |
|---|---|
| Full suite, Py 3.12, models cached, with coverage | **664 passed, 5 skipped, 0 failed** (84.5 s) |
| Same suite, Py 3.11 (CI's version) | 664 passed, 5 skipped |
| Random order, 3 seeds (12345, 987, 4242) | 664 passed, 5 skipped each. No order dependence found |
| Offline, no HF cache | `tests/mcp_tools` collection **error**. Without that package: 3 failed, 606 passed, 5 skipped. All 3 failures are HF download errors |
| Coverage | `src/rag_mcp` 73.3%, `server.py` 40.7% (it mostly runs in subprocesses), `scripts/` 23.5%, overall 65.1% |
| ruff (not configured by the project), `--select F,B,S,E9` | 59 findings: 10 unused imports, 1 unused variable, 3× bind-all-interfaces, 12 try/except-pass/continue, … |
| mypy (not configured), `--ignore-missing-imports` | 155 lines of errors, 122 of them `union-attr` (Optional `_ctx` / `client`). Includes one real latent bug (#14) |
| Wheel and sdist build + `twine check` | PASSED |

---

## 2. Repository overview

### 2.1 What it is
- **Purpose:** a local RAG MCP server (FastMCP, stdio or Streamable HTTP).
  - It indexes code, docs, PDF, Excel and logs into ChromaDB using `BAAI/bge-m3` embeddings (template default).
  - Optional cross-encoder reranking with `BAAI/bge-reranker-v2-m3` (template).
  - It exposes **21 MCP tools** (counted from `register()` calls and from `--list-tools` output: 21 lines).
- **Distribution:** `pow-rag-mcp` 1.2.1 (`pyproject.toml:6-7`), import package `rag_mcp`, console scripts `rag-mcp` and `discover` (`pyproject.toml:47-49`).
- **Size (tracked .py lines, measured with `wc -l`):** `src/` 9,544; `tests/` 10,618; `server.py` + `indexer.py` 1,004. There are 396 `def test_` functions, plus JSON case packs under `tests/cases/`.

### 2.2 Layout and architecture
- **`server.py` (389 lines):** module-level startup covering config, ChromaDB, model preload or the background reindex thread, port probing and FastMCP. It builds a `ToolContext` and registers the tools from `src/rag_mcp/tools/*`.
- **`src/rag_mcp/_server.py`:** used by `rag-mcp serve`. It runs `server.py` via `runpy` when that file exists (repo checkout), otherwise `_run_inline()`, which has no reindex.
  - `_indexer.py` / `indexer.py` follow the same two-path pattern.
  - This makes two parallel implementations of each entry point (`indexer.py` 615 lines vs `_indexer.py` 556 lines).
- **Core modules:**
  - `config_loader.py`: dataclasses plus YAML.
  - `file_reader.py`: encodings, PDF→MD cache, xlsx.
  - `chunker.py`: code-fence and heading aware, with breadcrumbs.
  - `embedding_generator.py`, `reranker.py`: lazy SentenceTransformer and CrossEncoder.
  - `chroma_store.py`.
  - `indexing_pipeline.py`: hash-based change detection, embed-before-delete.
  - `log/`: a configurable log parsing pipeline.
  - `observability.py`: JSON events, counters, replay.
- **Deployment:**
  - Docker: `Dockerfile` (multi-stage, models baked in, `HF_HUB_OFFLINE=1`), `docker-compose.yml`, `setup-docker.sh/.bat`.
  - pip/uvx: `setup-pypi.bat`, plus the PyPI release workflow.
  - Legacy native: `setup.bat/.sh`.

### 2.3 Working-tree state at analysis time (from `git status` / `git diff --stat` on the user machine)
Seven modified files, no untracked files:
- `src/rag_mcp/observability.py` (24 lines changed)
- `doc/OBSERVABILITY.md` and its packaged copy
- `doc/specifications/observability-hardening/plan.md` (529 lines changed; an older draft, not an edit of HEAD, see U1)
- three tests under `tests/observability/`

What the code changes do (`uncommitted.diff`):
- The JSONL file is written with `errors="backslashreplace"`.
- A separate `counters-rejected` warning kind is added.
- `_elapsed_ms` now clamps ±inf as well as NaN to 0.0.
- New tests cover these.

The whole suite passes *with* these changes. The full review is in section 9: it finds the code and tests safe to commit, but not `plan.md` (U1).

---

## 3. How the tests were run

- **Environment:** box Linux, 8 vCPU, 15 GB RAM. `uv` venv on Python 3.12.16; second venv on 3.11.18.
- **Dependencies:**
  - CPU torch 2.15.0+cpu from the PyTorch CPU index.
  - `pip install -e ".[dev]"` (chromadb 1.5.9, sentence-transformers 6.3.0, mcp 1.30.0, pytest 9.2.0, pytest-asyncio 1.5.0, hypothesis 6.170.27, pytest-randomly 4.1.0).
  - Plus pytest-cov, ruff 0.17.6 and mypy 2.4.1 for the analysis only.
- **Models:** downloaded once into a task-local `HF_HOME` (`BAAI/bge-m3` and `BAAI/bge-reranker-v2-m3`, 6.4 GB of blobs on disk). Every test run then used `HF_HUB_OFFLINE=1`.
- **Exact commands:** see Appendix A.

### 3.1 Results
- **Full run** (`logs/pytest_full.txt`): `664 passed, 5 skipped in 84.54s`, exit 0. Skips:
  - `tests/packaging/test_packaging.py:39,51`: "Windows-specific test" (2).
  - `tests/server/test_http_path.py:201`: "Container not reachable at http://localhost:8001/…" (3). These only run against a live Docker container, so in CI they **always skip silently**.
- **Offline run, before the models were cached** (`logs/pytest_run1.txt`, `logs/pytest_nomcp.txt`):
  - `ERROR tests/mcp_tools - OSError: We couldn't connect to 'https://huggingface.co'…`.
  - With `--ignore=tests/mcp_tools`: `3 failed, 606 passed, 5 skipped`.
  - Failing tests: `test_casepack_startup_matrix[startup-no-reindex-prints-flag-state]`, `test_mcp_connection::test_mcp_server_full_integration`, `test_setup_process::test_no_reindex_flag_skips_reindex`. All three fail with HF `LocalEntryNotFoundError` / `OSError`.
  - Root cause: `tests/mcp_tools/conftest.py:61` appends `--no-reindex` to `sys.argv` and then imports `server` (line 74). `server.py:288-291` then loads the embedding model synchronously at import time.
- **Random order:** seeds 12345, 987 and 4242 each gave 664 passed, 5 skipped (`logs/pytest_random_*.txt`). No order dependence was observed.
- **Python 3.11** (`logs/pytest_py311.txt`): 664 passed, 5 skipped.
- **Slowest tests:** a 9.98 s setup for the first `mcp_tools` case (model load) and 9.60 s for `test_mcp_server_full_integration`.

### 3.2 Coverage (`logs/cov.json`; the project has no coverage config)

| Area | Stmts | Miss | Cover |
|---|---|---|---|
| `src/rag_mcp` | 4,187 | 1,120 | **73.3%** |
| `server.py` | 209 | 124 | 40.7% (subprocess tests not measured) |
| `scripts/` | 693 | 530 | 23.5% |

Weakest modules:
- `_indexer.py` 10%, `pdf_converter.py` 11%, `pdf_extractor.py` 19%.
- `log/parsing/log_pipeline.py` 32%, `content_transform.py` 34%, `file_reader.py` 39%.
- `indexing_pipeline.py` 51%, `log/log_indexer.py` 56%.

Strongest:
- `observability.py` 99%, `chunker.py` 98%, `tools/logs.py` 97%, `tools/management.py` 95%.

### 3.3 Static analysis (informational: no ruff, mypy or pre-commit config exists in the repo)
- **ruff `--select F,B,S,E9`: 59 findings** (`logs/ruff_fbs.txt`). Notable:
  - **F401** unused imports, including `chunk_metadatas` at `tools/management.py:504`. That one is a symptom of bug #10.
  - `_server.py:180` imports `socket` and never uses it.
  - **F841** `scripts/setup_discover.py:57`.
  - **S104** bind all interfaces at `server.py:305,316` and `_server.py:182`.
  - 8× **S112** and 4× **S110**: silent `except: continue/pass`.
- **Default ruff rule set: 163 findings** (`logs/ruff_default.txt`). 53 are `BLE001` blind-except and 21 are f-strings without placeholders.
- **mypy:** 155 error lines (`logs/mypy.txt`). Mostly `union-attr` on the module-level `_ctx: ToolContext | None`. Real issues found:
  - `log/parsing/log_pipeline.py:118-130`: `LogSettings` has no `dmp_fallback_*` attributes (#14).
  - `indexing_pipeline.py:52`: `callable` is used as a type.
  - `chroma_store.py:23`: `chromadb.PersistentClient` is used as a type.

---

## 4. Specs and reports vs reality

| Claim (source) | Reality | Evidence |
|---|---|---|
| "Lazy model loading … loads on first search query — this keeps startup under 1 second" (`doc/ARCHITECTURE.md:35-36`) | **False** for the documented Docker command (`--no-reindex`, `README.md:96`) and for every pip/uvx install. The model is loaded synchronously before `mcp.run()` (`server.py:288-291`; `_server.py:158-161`) | `rag-mcp serve --list-tools` from the built wheel logged `Model ready (10972ms)`; repo `server.py --list-tools --no-reindex` also loads bge-m3 first (`logs/listtools_*.err`) |
| Default embedding `BAAI/bge-small-en-v1.5`, reranker `cross-encoder/ms-marco-MiniLM-L-6-v2` (`ARCHITECTURE.md:71,88`) | Both templates ship `BAAI/bge-m3` and `BAAI/bge-reranker-v2-m3` (`config/config.template.yaml:7,16`), and so does the Dockerfile (`Dockerfile:23-24`). Only the dataclass defaults (`config_loader.py:114,133`) still say bge-small and MiniLM | file reads |
| `rag-mcp serve` = "stdio transport, background reindex on startup" (`doc/CLI_REFERENCE.md:23`) | In pip/uvx installs `server.py` is not packaged, so `_run_inline()` is used, which has **no reindex** (`_server.py:155-157`, "No auto-reindex path exists in this fallback"). `--no-reindex` is a no-op there. The candidate path `sys.prefix/lib/rag_mcp/server.py` (`_server.py:48`) is never installed by `pyproject.toml` | wheel content listing (no `server.py`) |
| "21 MCP tools … see TOOLS_GUIDE for the full list" (`README.md:157-159`) | 21 are registered, but `doc/TOOLS_GUIDE.md` lists **20** (summary table lines 9-30) and has no `add_pattern` section | `logs/listtools_pip.txt` (21 entries) |
| `index_log_file` `project` "default: "my_logs"" (`TOOLS_GUIDE.md:259`) | Default is `""` and the tool errors when it is empty (`tools/logs.py:437-442,470-471`) | code |
| `remove_file_from_index` "supports partial match" (`TOOLS_GUIDE.md:345`) | Documented, but the partial match is substring-anywhere, which deletes unrelated files (#2) | repro [2] |
| "Three deployment modes:" (`README.md:19`) | It lists five (Docker, PyPI, local PyPI, pip, llamaindex "Phase 3"). There is no llamaindex code (`grep -ri llama src` → none) | file read |
| File structure lists `log/config_models.py`, `log/log_parser.py`, … and `.kiro/specs/` (`ARCHITECTURE.md:179-190`) | The real paths are `log/parsing/*.py`. `.kiro/` is git-ignored (`.gitignore:55-56`); the specs live in `doc/specifications/` | `find` |
| Template comment "ChromaDB storage (relative to this file)" (`config/config.template.yaml:19`) | `server.py:135-136` resolves a relative path against **server.py's directory**. `indexer.py` does not resolve it at all, so it is CWD-relative (`indexer.py:120-121`). `_server.py:114-115` and `_indexer.py:84-85` **replace** it with the XDG data dir. None of the four resolves it relative to the config file | code |
| tool-call-outcome plan: "Part 4 (escaping exceptions) not done" (`doc/specifications/tool-call-outcome/plan.md:3-4`) and observability plan P0-2/P0-3 still open (committed `observability-hardening/plan.md:80-170`) | Confirmed: unhandled exceptions still bypass `ToolCall` (e.g. `get_document`'s `collection.get` at `documents.py:48-51`, all of `_add_folder_sync`'s encode/upsert loop at `management.py:358-376`), and search swallows per-collection failures as "ok" (`search.py:82,101,330,437,452`) | code |
| PyPI spec Requirement 4, criteria 4–5: version mismatch or invalid SemVer "SHALL fail … **before building**" (`pypi-package-publishing/requirements.md:140-146`) | The workflow runs `build` first and `check-version` after it (`needs: build`, `release.yml:52-53`). Publishing is still gated, but the "before building" criterion is not met | workflow read |
| PyPI spec tasks: all checkboxes ticked (32 in pypi tasks, 34 in test-suite-reorg tasks; no `- [ ]` left) | Consistent with the code: name, SPDX license, OIDC trusted publishing, TestPyPI→PyPI gating and `twine check` are all present (`pyproject.toml`, `release.yml`). `twine check` passed locally | build log |
| Relevance benchmark (`doc/embeddind-models-test/rag-mcp_relevance_benchmark.md`) | Its conclusion is plausible, but the method has limits (see below) | report read |

**About the relevance benchmark**
- It compares *scores* between two different reranker models (sigmoid of `bge-reranker-v2-m3` logits vs MiniLM). Those scales are not comparable, so "scores higher / more confident" carries no information about quality.
- It has 7 hand-picked queries, no ground-truth set and no Recall@k / MRR / nDCG.
- The correctness judgements in Tests 5–7 are the useful part.
- It does not record whether the bge-m3 instance applied the spurious query instruction (#3).
- The folder name has a typo: `embeddind-models-test`.

**Docker evaluation (`doc/Docker_deploy_eval.md`).** Its root-cause analysis still matches the code:
- `EMBED_MODEL` is a hard-coded `ENV` (`Dockerfile:23-24,51-52`).
- The runtime is pinned offline (`Dockerfile:48-49`).
- The model in `config.yaml` is not tied to the baked weights.
- None of its recommendations has been applied yet.

---

## 5. Issues

Severity: **High** = security exposure or data loss. **Medium** = wrong behaviour users will hit. **Low** = robustness or maintainability.

| # | Sev | Location | Description | Suggested fix |
|---|---|---|---|---|
| 1 | **High** (when exposed over HTTP or auto-approved; see scope note) | `tools/management.py:474-476` (add_pattern), `:334-336` (add_folder), `:209-215` (add_file); `file_reader.py:53` | **Path traversal / out-of-root indexing.** `add_pattern("p","../outside/*.txt")` indexed `../outside/secret.txt` and persisted the pattern to `config.yaml`. `add_folder(docs,"../../outside/*")` succeeded. `add_file` accepts any file on disk and stores it under its bare name (`relative_str = target.name`). The content is then returned by `search_docs` (repro [3]–[5]). `relative_to()` is lexical, so `base/sub/../../x` passes. `add_pattern` also accepts absolute patterns (`base_path / "/etc/**"` → `/etc/**`, repro [D] in `repro_bugreport.py`). **Scope note (review):** `add_project(name, path)` already lets a caller index any directory by design, so this is not an escalation over `add_project`. The real gap is that there is no allowed-roots boundary at all, and the three tools are inconsistent with `get_document`, which does enforce one | Add a configurable allowed-roots list (`security.allowed_roots`, default: the project base paths) and enforce it in `add_project`, `add_file`, `add_folder` and `add_pattern`. `resolve()` every candidate and require `is_relative_to(base_path.resolve())`. Reject absolute patterns and patterns containing `..`. Make `add_file` reject files outside `base_path`. Apply `excluded_dirs` (and ideally a deny-list such as `.env`, `*.pem`, `.git/`) in all three tools as the pipeline does (`indexing_pipeline.py:85-90`) |
| 2 | **High** | `tools/management.py:703-713` | `remove_file_from_index` falls back to `endswith(file_path) or file_path in path`. `"a.py"` deleted `a.py`, `data.py` and `schema.py` (repro [2]); `"."` or `"/"` would delete almost everything, including log offset-tracker records | Exact match only, or a basename match that returns the candidate list and requires a second call with the exact path. Never substring-match for deletion. Skip `record_type=offset_tracker` |
| 3 | **High** (HTTP mode) | `server.py:305,316,343`; `_server.py:182`; `docker-compose.yml:46` | HTTP transport binds `0.0.0.0` with no authentication. With a non-localhost host, mcp's FastMCP (1.30.0, `fastmcp/server.py:190-195`) does **not** enable DNS-rebinding protection. Anyone on the network can call `add_project` (index any directory the process can read), `add_file`, `remove_project`, … Compose publishes `8000:8000` on all host interfaces | Default to `127.0.0.1`; make `0.0.0.0` opt-in via `MCP_HTTP_HOST`. Pass `transport_security` with `allowed_hosts`. Add a bearer token or an `--read-only` mode that drops management tools. Publish compose as `127.0.0.1:8000:8000` |
| 4 | Medium | `README.md:99-104` | The recommended Kiro config auto-approves `add_project`, `add_file`, `add_folder`, `add_pattern` and `index_log_file`. Combined with #1, a prompt injection in indexed content can make the agent index and then surface arbitrary local files without the user being asked | Auto-approve read-only tools only |
| 5 | **Medium–High** | `src/rag_mcp/data/config.template.yaml:6-8` vs `config/config.template.yaml:6-9`; `config_loader.py:118`; `paths.py:141-148` | The packaged template has no `query_instruction`, so pip/uvx installs prefix every bge-m3 query with the BGE-small English instruction, which the bge-m3 model card says is not needed. `paths.resolve_package_data_file` prefers the packaged copy even in a repo checkout. The packaged template also lacks the `.bat/.sh/.yaml` `index_extensions` | Run `scripts/sync_package_data.py` and add a test asserting `config/*` == `src/rag_mcp/data/*`, run in CI. Change the dataclass default to `""`, or derive it from the model name |
| 6 | Medium | `server.py:84-92` vs `:262-268` | `_ensure_model_loaded` waits only 30 s for the background load and then calls `embedding_gen.load()` under `_embedding_lock`. The background thread does **not** take that lock, so a slow (>30 s) cold load of bge-m3 can load the model twice (~2× RAM). If the background `load()` raises, `_model_load_event` is never set, the reindex thread blocks forever (`:273-276`; this applies to the default mode that starts the background loader, not to `--no-reindex`) and every tool call waits 30 s first | Take the lock in the background loader. Use `try/finally: event.set()` and record the exception so callers fail fast |
| 7 | Medium (**observed**) | `server.py:69-71`; `embedding_generator.py:58-68`; `tools/*`; `doc/TROUBLESHOOTING.md:119-129` | The comment says the "model is not thread-safe", but the lock only guards *loading*. `encode()` runs concurrently from anyio worker threads (searches, `add_*`) and the background reindex thread **Observed in the wild:** the repo's own troubleshooting guide documents `Error encoding query: Already borrowed` when `search_docs` and `search_specs` run concurrently, and its workaround is to avoid parallel search calls (`doc/TROUBLESHOOTING.md:119-129`). That is exactly this race | Wrap `_encode` (and `Reranker.rerank`) in a lock, or a small worker queue, and measure throughput |
| 8 | Medium | `tools/documents.py:23,74,121,178`; `tools/search.py:293,403`; `tools/management.py:572,627,668`; `tools/metrics.py:19` | 10 of 21 tools are sync `def`. FastMCP calls sync tools directly on the event loop (`func_metadata.call_fn_with_arg_validation`: `fn(**args)` when not async), so ChromaDB `get()` over a whole collection (`get_project_summary`, `list_files`, `find_variable`, `remove_file_from_index`) blocks all other requests | Make them `async` with `anyio.to_thread.run_sync`, like the other 11 |
| 9 | Medium | `indexer.py:120-121` vs `server.py:135-136` | With the shipped relative `storage.path: "./data"`, `python indexer.py` writes to `$CWD/data` while `server.py` reads `<repo>/data`. Running the indexer from another directory silently creates a second, empty DB | Resolve once in `ConfigLoader` (relative to the config file, as the template says) and use it everywhere |
| 10 | Medium | `tools/management.py:541-545` (add_pattern); `:381-388` (add_folder) | `add_pattern` does not pass `chunk_metadatas(...)`, so its chunks have no `breadcrumb` (the import at `:504` is unused, flagged by ruff). `add_folder` persists the pattern with `type="source"` even though it indexed `.md` files as `documentation`, so when one of those files next changes (the pipeline skips files whose hash is unchanged) it is re-labelled `source` and `search_specs` stops finding it | Pass `chunk_metadatas`. Persist one SourcePattern per detected type, or store `type` per file |
| 11 | Medium | `config_loader.py:190-194` | `save()` truncates and rewrites `config.yaml` in place. It is called from thread-pool tools concurrently (`add_*`, `remove_project`) and while the background reindex iterates `config.projects` (`server.py:209-213`). A crash mid-write corrupts config; concurrent saves can drop entries | Write to a temp file and `os.replace`. Guard config mutations with one lock |
| 12 | Medium | `.github/workflows/release.yml:3-7,19,21-25` | CI runs only on tag push or manual dispatch: no PR/push testing, no ruff/mypy, one Python (3.11) while Docker uses 3.13 (`Dockerfile:19`). The test job installs `.[dev]` from PyPI (default CUDA torch wheels) and must download bge-m3 at test time | Add a `ci.yml` on push/PR with a 3.11–3.13 matrix, CPU torch index, an HF cache (`actions/cache` on `~/.cache/huggingface`) or a tiny test model, and ruff. Make the release job reuse it |
| 13 | Medium | `tests/mcp_tools/conftest.py:61-74`; `server.py:288-291` | Importing `server` in tests loads bge-m3 (2.2 GB). Offline or without the HF cache the whole `mcp_tools` package fails to collect (observed). It also makes the suite slow and network-dependent | Let tests inject a fake `EmbeddingGenerator` (e.g. `RAG_EMBED_MODEL=fake` or a factory in `ToolContext`). Keep one opt-in `@pytest.mark.model` integration test |
| 14 | Low (latent crash) | `log/parsing/log_pipeline.py:116-130`; `log/parsing/config_models.py:153` | `select_parser` reads `settings.dmp_fallback_detect` / `dmp_fallback_filters`, which `LogSettings` does not define. Reproduced: `AttributeError: 'LogSettings' object has no attribute 'dmp_fallback_detect'`. Not reached today only because `LogIndexer` is never built with `settings=` (`indexing_pipeline.py:297`) | Add the fields to `LogSettings` (and the config parser), or remove the dead fallback code |
| 15 | Low | `tools/logs.py:474,531`; grep finds no `set_indexing_cancelled(True)` | Cancellation is dead code: nothing ever sets the flag, and `index_log_file` resets it to `False`. `file in fp.name` with `file=""` matches every log file | Add a `cancel_indexing` tool or remove the plumbing. Validate `file` as non-empty |
| 16 | Low | `tools/search.py:82,101,330,437,452`; `chroma_store.py:52,60` | Silent `except Exception: continue/None` turns ChromaDB failures into "No results"/"not found" with outcome `ok` (also the open plan item P0-3). **Reproduced (repro_obs.py [6]):** with `client.get_collection` raising `RuntimeError('database is locked')`, `search_docs` answers `Error: Project 'p' not found…` and the event is `outcome=error` (a client-input error) with no `error_type` (observability plan P0-3) | Collect per-collection errors as `search_logs` already does. Return `call.error` when all collections fail |
| 17 | Low | `tools/search.py:273-274,353-354,448-449`; `chroma_store.py:129`; `tools/documents.py:198` | `$contains` / whole-collection `get()` calls have no `limit`, so memory and latency scale with collection size | Pass `limit` or page with `offset`; stop early at 15 results |
| 18 | Low | `chroma_store.py:67` | `startswith(prefix)` without `_`: prefix `rag` also matches unrelated collections such as `ragtime_x` in a shared Chroma | Use `startswith(f"{prefix}_")` |
| 19 | Low | `chroma_store.py:29` | Remote mode passes the whole `url` as `host=`, so `http://host:8000` will not work | Parse scheme, host and port, or use `chromadb.HttpClient(host, port, ssl)` |
| 20 | Low | `file_reader.py:31,177-187` | `latin-1` decodes any byte sequence, so the `cp1252` fallback is unreachable and Windows-1252 text is mis-decoded (€, smart quotes) | Order `utf-8`, `cp1252`, `latin-1`, or use `charset-normalizer` |
| 21 | Low | `tools/documents.py:63`; `chunker.py:10-14` | `get_document` joins chunks with `\n`. With `chunk_overlap=200`, each chunk starts with overlap text, so the "full reconstructed document" duplicates text at every boundary. **Reproduced (review, repro [C])**: a 2,044-char text with `chunk_size=400, overlap=100` gives 9 chunks whose `\n`-join is 2,821 chars (+38%) | Store each chunk's own-text start offset (the chunker already computes it, `chunker.py:738-743`) and strip the overlap when reconstructing |
| 22 | Low | `indexing_pipeline.py:155`; `server.py:179-248` | Background reindex never prunes deleted files; only `indexer.py --prune` does. Deleted files stay searchable until a manual prune | Call `prune_project` at the end of each background project pass |
| 23 | **Medium** (raised in review) | `docker-compose.yml:32` | Typo: `- -rag-mcp-new-pip-data:/app/data` (extra `-`) in the `server` service. **Verified on the user's machine** (read-only `docker compose -f docker-compose.yml config -q`): exit 1, `service "server" refers to undefined volume -rag-mcp-new-pip-data: invalid compose project`. So every `docker compose` command that reads this file fails, including the `docker compose run --rm indexer` that the setup scripts print | Remove the extra dash |
| 24 | Low | `Dockerfile:9,35,46-76` | Build comment `docker build -t wsl --update …` is garbled. `pip uninstall pytest…` is a no-op (`requirements.txt` has no test deps). The runtime runs as **root** (no `USER`). | Fix the comment and drop the no-op. Add a non-root `USER` that owns `/app/data`. (An earlier draft claimed `.dockerignore:45-46` `*.md` drops `rag_mcp/data/docs/*.md` from the image. That was wrong: a bare `*.md` in `.dockerignore` matches only at the context root, so nested docs are kept. Removed.) |
| 25 | Low | `uv.lock:2086-2087`; `config/server_info.json:4`; `setup.sh:74`; `setup.bat:81`; `_server.py:170`; `doc/PIP_INSTALL_GUIDE.md:271,459` | Version drift: the lock says 1.0.0 and also pins `mcp 2.0.0` (`uv.lock:1266-1267`) while `pyproject.toml:24` requires `mcp[cli]<2.0.0` (`uv lock --check` fails: "has version `1.2.1`, but the lockfile records `1.0.0`"), the repo `server_info.json` says 1.0.0 vs the packaged 1.2.1, and docs reference `pow_rag_mcp-1.0.0` wheels. `server_info.version` is never passed to FastMCP anyway | Single-source the version (`importlib.metadata.version("pow-rag-mcp")`), regenerate `uv.lock`, and add `uv lock --check` plus the template-sync test to CI |
| 26 | Low | `pyproject.toml:47-53` | The wheel installs a top-level `scripts` package (8 files) and a console script named `discover` into site-packages. Both are generic names that collide with other distributions | Move them to `rag_mcp/scripts/` and rename the script to `rag-mcp-discover` (or a `rag-mcp discover` subcommand) |
| 27 | Low | `src/rag_mcp/__init__.py:9-23` | `__all__` lists names that are not defined in the package: `from rag_mcp import *` → `AttributeError: module 'rag_mcp' has no attribute 'AppConfig'`. There is no `__version__`. Comments still say `rag-mcp-new-pip-mcp` (17 occurrences repo-wide) | Remove `__all__` or add lazy `__getattr__`. Add `__version__`. Clean up the old name |
| 28 | Low | `server.py:327,334`; `_server.py:181` | `int(MCP_HTTP_PORT)` / `int(--port)` crash with a raw traceback on bad input. `_find_free_port` probes with `SO_REUSEADDR` and then releases the socket (TOCTOU). The inline server does no port probing at all, unlike `server.py` | Validate with a clear message. Let uvicorn bind and report `EADDRINUSE` |
| 29 | Low | `tools/documents.py:118` | `list_projects` returns `result_count = len(collections_meta)`, which includes removed projects it skipped | Count the projects actually listed |
| 30 | Low | `setup-docker.sh:85` | It prints `Config: $SCRIPT_DIR/config/config.yaml`, but the config lives in the data volume (`/app/data/config.yaml`) | Print the volume path |
| 31 | Medium | `chroma_store.py:36-45`; `tools/search.py` (swallowed `except` at 82, 101, 282, 330, 357, 437, 452) | **Embedding model or dimension changes fail silently** (from the Docker report, S1/S2, now reproduced). Collections store no model, dimension or instruction stamp. Querying a 3-dim index with a 4-dim query returned `No results found for query: 'dispense'` with no error (repro [A]); collection metadata is only `{'hnsw:space': 'cosine', 'description': ''}` (repro [E]). A same-dimension model swap is undetectable | Stamp `{embedding_model, embedding_dim, query_instruction}` in collection metadata. On mismatch refuse to query/upsert with a clear message. Catch chroma `InvalidArgumentError` separately and return it; keep `continue` only for optional collections (observability plan P0-3) |
| 32 | Low–Medium | `tools/search.py:209-214` (`search_code`), `:248,257` (`find_function`) | Success is detected with `"No results" in <formatted text>`. **Reproduced (repro [B])**: a chunk whose text contains "No results" makes `find_function` silently drop the whole Declarations section | Have the `_*_sync` helpers return a structured result (`results, count`) and format at the edge |
| 33 | Medium | `setup-docker.bat:96-101` vs `setup-docker.sh:26-41`; `git ls-files -s setup-docker.sh` → mode `100644` | The two setup scripts create **different deployments**: `.bat` defaults to image `rag-mcp`, `.sh` hardcodes `rag-mcp-new-pip:latest` (and its own volume). `.sh` is committed without the exec bit. Verified: names and mode. From the Docker report and **not** re-verified: the `.sh` accepts no flags, the `set -e` vs `errorlevel` difference, root-owned `mcp.json`, and the printed re-index command being wrong for `.bat` users (report P1/P2/P5/P6/P8) | One shared contract file (`docker/defaults.env`) read by `.bat`, `.sh`, compose and `setup_mcp_config.py`. `git update-index --chmod=+x`. Prefer one cross-platform setup script |
| 34 | **Medium–High** | `setup-pypi.bat:123,137,149,157` vs `pyproject.toml` (distribution `pow-rag-mcp`); `scripts/setup_mcp_config.py:23,102-103,137` | `setup-pypi.bat` runs `uv tool install … rag-mcp` and `--package rag-mcp`, but the project's distribution is `pow-rag-mcp`. `rag-mcp` is the console-script name. With a local `--extra-index-url` that lacks `rag-mcp`, uv can fall back to **an unrelated project of that name on public PyPI**, which then gets wired into `mcp.json`. `setup_mcp_config.py` defaults to a third name, `rag-mcp-new-pip-mcp`. Read from code; not executed (installing would change the machine) | Use `pow-rag-mcp` everywhere (one constant), or add a test that greps scripts for the distribution name. Define the names in the shared contract file (#33) |
| 35 | Low | `setup.sh:97`; `setup.bat:104` | The smoke test runs `pytest tests/test_mcp_connection.py`, a path that no longer exists (the file is under `tests/server/`), with stderr hidden. The check can never pass, yet the script treats it as a soft warning | Fix the path, or call a real `--list-tools` check |
| 36 | Medium | `requirements.txt` (`sentence-transformers>=2.2.2`, no upper bound); `uv.lock` (5.6.1; the box resolved 6.3.0); `Dockerfile` (ignores `uv.lock`); `setup.sh:41` (plain `pip install -r requirements.txt`) | The inference stack is unpinned, and the lock is stale (also #25). CPU-only torch is configured only inside the Dockerfile, so a plain `pip install -r requirements.txt` on Linux fetches the default (CUDA) torch wheel. The wheel-size effect is inferred from the report, not measured here | Pin ranges (`sentence-transformers>=5,<7`, `transformers`, `torch==2.*` from the CPU index) and use `uv sync --frozen` in the Dockerfile, or delete `uv.lock` |
| 37 | Low | `tests/server/test_setup_process.py:140` (defines `_run_mcp_config_logic`), `:41-47` (asserts server name `project-rag`) | The only "setup" test carries its own copy of the logic ("Extracted logic from setup_mcp_config.py for testability") and asserts a hardcoded name, whereas the real script reads the name from `config/server_info.json` (`setup_mcp_config.py:49-55`). It stays green when `setup_mcp_config.py` breaks | Import and call the real `setup_mcp_config.main()` against a temp dir |
| 38 | Low–Medium | `Dockerfile:23-24,51-52` (`ENV EMBED_MODEL/RERANK_MODEL`), `:48-49` (`HF_HUB_OFFLINE=1`), `:72` (anonymous `VOLUME`), `:76` (`CMD` without `--no-reindex`); no `trust_remote_code` anywhere in `src/`; `indexer.py:491` (`KB_PER_CHUNK = 10.0`) | The model is a hardcoded `ENV`, not an `ARG`, and no Python file reads `EMBED_MODEL`/`RERANK_MODEL` (grep: none), so neither `--build-arg` nor `-e` has any effect. Editing `embedding.model` in `config.yaml` makes the container fail at start (offline). `--estimate` assumes 10 KB per chunk (the report measured 14.7–17.7; not re-measured). `chunk_size` is not tied to the model's `max_seq_length` | `ARG EMBED_MODEL/RERANK_MODEL`, a startup check that the configured model is in the baked cache, a conditional `HF_HUB_OFFLINE`, and a named volume for the HF cache. Add `--no-reindex` to the default `CMD` |
| 39 | Medium | `observability.py:282-289` (`_write_stderr_line`, `print(line, file=stream)`); committed plan P0-1 "related risk", P2-7 | **A stderr pipe that nobody drains blocks the server.** Every event is printed to stderr synchronously. **Reproduced (repro_obs.py [1])**: with stderr connected to a pipe the parent never reads, the process hung after about 160 events (the 64 KB pipe buffer). In stdio mode that stalls the tool call that was logging. The committed plan flags this as "read, unproven"; it is now proven. The uncommitted change does not touch it. Clients that drain stderr are unaffected | A stderr off-switch (`RAG_OBSERVABILITY_STDERR=0`, plan P2-7) and/or a non-blocking writer (bounded queue and a writer thread that drops on overflow), plus a test that fills a pipe |
| 40 | Low–Medium | `observability.py:_sanitize_params` (truncates only `query`); `:296-316` (file created with default mode) | Params are logged as received. **Reproduced (repro_obs.py [2])**: a `path` param containing `token=sk-LIVE-…` is stored verbatim in `events.jsonl`; a 5,000-char path produces an 11,254-byte line (written twice: stderr and file); the error text keeps 500 chars (incl. whatever the client sent); the file is created `0644`. The doc says params are "as received" by design (plan P1-3 = contract change, P3-6) | Truncate every string param (plan suggests 500 chars), create the log `0600` on POSIX, optional `RAG_OBSERVABILITY_REDACT_QUERIES`; update the doc and the one test that pins the old behaviour together with the code |
| 41 | Low | `observability.py` envelope (`pid` only); `docker/entrypoint.sh` (`exec "$@"`), `docker-compose.yml:29,44` | `process_count` counts distinct PIDs, so in Docker (server is PID 1 on every restart) a log spanning many restarts reports 1 (plan P1-4, confirmed by the entrypoint and compose files; no `run_id`/`component`/`version` in the envelope today) | Add `run_id`, `component`, `version`; replay counts distinct `run_id` and falls back to `pid` |
| 42 | Medium (documented, not reproduced) | `doc/TROUBLESHOOTING.md:58-75`; `docker-compose.yml` (server and indexer share one data volume) | The repo's own guide says concurrent indexer containers on the same volume can corrupt the ChromaDB index (server crash, exit 139 / SIGSEGV after `ChromaDB connected`) and that search results go stale until the MCP server is reconnected after re-indexing. The default compose layout has the server and an indexer opening the same persistent directory from different processes. I did not try to reproduce a crash | Serialize indexing (a lock file or an in-server `reindex` path), or run Chroma as a server (`chroma run`) and point both at it. Add a startup check that refuses a second writer |
| 43 | Low | `doc/TROUBLESHOOTING.md:96-117` vs `indexer.py:137-144`, `_indexer.py:146,265` | The guide says `indexer.py --project <NAME>` "silently does nothing" when the name does not match. The current code prints `Project '…' not found in config.yaml`, lists the available names and exits with status 1, so the entry looks stale (fixed in code, not in the doc). Read from code, not executed | Update or remove the entry (and the interim Option A–C text) |

No committed secrets were found: there are no `.env*` files, and token patterns (`AKIA…`, `ghp_…`, `sk-…`, `pypi-…`, `hf_…`, `key/secret/token/password = "<12+ chars>"`) returned nothing (Appendix A).

---

## 6. Enhancements (prioritized)

**P0: security and correctness (do first)**
1. Fix #1, #2 and #3 together:
   - one path-sandbox helper used by every tool that takes a path or pattern;
   - deletion by exact path only;
   - HTTP default to localhost, with a token and DNS-rebinding settings.
   - Add regression tests that mirror `repro_tools.py`. Today no test covers traversal in `add_pattern` / `add_folder` patterns or substring deletion (grep of `tests/`).
2. Fix the template drift (#5), and make CI fail when `config/` and `src/rag_mcp/data/` differ. Then re-run the relevance benchmark without the spurious instruction.
3. Make the background model load robust (#6), and serialize or queue embedding calls (#7).
4. Fix #23 (invalid compose file) and #34 (`setup-pypi.bat` installs the wrong package name). Both are one-line fixes with a user-visible failure.
5. Stamp collections with model, dimension and instruction, and stop swallowing query errors (#31, #16, observability P0-3).
6. Setup and Docker contract (added by the cross-check): #33, #35, #36, #37, #38 and the existing `.kiro/specs/docker-deploy-hardening` spec. Plan phase P2 covers them.
7. Observability review findings: #39 (blocked stderr pipe hangs the server), #40 (params/secrets/permissions), #41 (run id), #42 (concurrent ChromaDB access), #43 (stale troubleshooting entry), and the uncommitted-change findings U1–U7 (section 9). Commit the code/tests/docs now; do not commit the working-tree `plan.md`.

**P1: CI and tests**
1. Add PR/push CI:
   - Python 3.11–3.13 matrix and CPU torch;
   - a fake embedder for unit tests, plus one cached-model integration job;
   - ruff with a starting `select = ["E9","F","B","S"]`;
   - mypy on `rag_mcp` (start by typing `_ctx` as non-Optional via an accessor);
   - `uv lock --check`.
2. Add coverage reporting with a floor (current baseline: 73% on `src/rag_mcp`). Target `file_reader`, `pdf_*`, `log_pipeline` and `indexing_pipeline` first.
3. Stop the HTTP container tests from skipping silently: either run them in CI with `docker compose up server-http`, or mark them `@pytest.mark.docker` and report them as deselected.

**P2: architecture**
1. Collapse the two entry-point implementations: move `server.py` and `indexer.py` logic into `rag_mcp` and leave thin shims. This removes the inline/runpy divergence (no reindex in pip mode, different storage-path resolution, different port handling) and the ~1,100 duplicated lines.
2. Model lifecycle:
   - Honour the "lazy" design properly. Do the load in a worker thread started from the server lifespan instead of at import time, so `--list-tools` and the MCP handshake do not pay ~2–11 s.
   - Document why the anyio deadlock happened if eager loading must stay.
3. Make the Docker model a build `ARG`, and validate at startup that `config.embedding.model` is present in the baked cache. `doc/Docker_deploy_eval.md` already proposes this.

**P3: performance**
1. Make `encode` `batch_size` configurable (256 is hard-coded at `embedding_generator.py:40,55`) and benchmark it for bge-m3 on CPU.
2. Query all collections concurrently, or keep one collection per project and cap fan-out. Bound the `$contains` scans (#17).
3. Cache `get_all_indexed_files` / per-file hashes per run, instead of one `collection.get` per file (`chroma_store.py:69-77`, called from `indexing_pipeline.py:193`).
4. Add stage timings (embed / query / rerank) to `tool_call` events (observability plan P2-1).

**P4: docs**
1. Update `ARCHITECTURE.md`: models, startup behaviour, file tree, spec location. Update `CLI_REFERENCE.md` (reindex in pip mode) and `TOOLS_GUIDE.md` (add `add_pattern`; `index_log_file` default; the partial-match semantics after the fix). Fix the README "Three deployment modes" and remove or label the llamaindex phase.
2. Rewrite the relevance benchmark with a small labelled query set and Recall@5 / MRR, instead of cross-model score comparisons.
3. Push the 5 local commits and commit or discard the observability working-tree changes. The suite passes with them.

---

## 7. What I could not do / limits
- **Windows-only behaviour was not exercised:** `setup*.bat`, `start-http.ps1`, `restart_wmi.bat`, `%APPDATA%` paths, and the 2 Windows-only tests (skipped on Linux).
- **No Docker daemon on the analysis box.** The image was not built and the 3 container HTTP tests were skipped. Docker findings come from reading the files, except #23, which I confirmed with a parse-only `docker compose config -q` on the user's machine (that machine has Docker installed; I did not build or run anything there).
- **Windows concurrent-append behaviour of the event log** (plan P3-7) was not tested, and a crash from concurrent ChromaDB access (#42) was not reproduced.
- **No end-to-end retrieval-quality test** with a real indexed corpus. The impact of #5 on ranking is inferred from the model card, not measured.
- **Only tracked files were analysed in the first pass.** In the cross-check (section 8) I also read the git-ignored `.kiro/specs/docker-deploy-hardening/` on the user's machine. `data/`, `dist/`, `graphify-out/` and `.release-test-venv/` were not read. The other branches and worktrees (`new_chunking`, `powmarx-*`, …) were not analysed.
- **ruff and mypy are not configured** in the project. Their results use my defaults and are informational.

---

## 8. Cross-check against the repo's own reports

**Is there a bug report in the repo?** I could not identify one with certainty. History, so the record is clear:
1. The first pass did not search for a bug report at all. I had only skimmed the closest documents.
2. I then treated `doc/Docker_deploy_eval.md` as "the bug report". Paulo said it is not. It is **a Docker evaluation**, and is cross-checked below as such (8.1).
3. A search for a detailed bug list found none, in the repo, in git history, or elsewhere on the machine: all branches, stashes (none), the 3 worktrees, deleted files, the reflog, `D:\GitHub`, `D:\GIT`, the 7 `pow-mcp-rag-new-main*.zip` exports in Downloads, and file names in other user folders. Patterns: `BUG-n`, "bug list", "bug report", "steps to reproduce", "Expected/Actual", "Severity:".
4. Paulo then said it was about observability. The best candidate is **`doc/specifications/observability-hardening/plan.md`**: 22 numbered findings with evidence marks (`[reproduced]`, `[confirmed]`, `[read]`) plus 2 side findings. It is cross-checked item by item in 8.2, using the **committed** version (HEAD, the reviewed revision). This is still my interpretation, not a confirmation.

| Source | Role | Notes |
|---|---|---|
| `doc/specifications/observability-hardening/plan.md` (HEAD) | **Most likely "bug list"** | 22 findings + 2 side findings, review log. The uncommitted working-tree copy is a different, older draft (section 9, U1) |
| `doc/Docker_deploy_eval.md` (tracked) | Docker evaluation (**not** the bug report) | 37 findings (23 HIGH / 10 MED / 4 LOW), tiered fix list |
| `doc/TROUBLESHOOTING.md` (tracked) | Known issues | 9 symptom/fix entries, cross-checked in 8.6 |
| `doc/specifications/tool-call-outcome/plan.md` (tracked) | Plan | Part 4 describes the gap "exceptions that escape a tool body emit nothing" |
| `.kiro/specs/docker-deploy-hardening/{requirements,design,tasks}.md` (git-ignored, user's machine only) | Fix spec | 23 requirements, 25 top-level tasks, 130 checkboxes, **0 done**. Deferred Items: the duplicated entry points, the background-reindex PDF cache, the `--estimate` constant, chunk size vs model window |

**Did the first pass read these?** No, not properly (see 1 above). `.kiro/` had not been read. The first cross-check also used the wrong version of the observability plan: it quoted the older draft that sits in the working tree, whose item numbers differ from the committed plan. Section 8.2 corrects that.

**Staleness.** `Docker_deploy_eval.md` was written against a different snapshot (`/workspace/pow-mcp-rag-new-main`, 141 files, Dockerfile baking `bge-small`; it cites a 2.18 GB image). The current Dockerfile bakes bge-m3 and bge-reranker-v2-m3, so its size figures do not apply. It also refers to `workarounds/` and `audit_output.txt`. **Neither exists in the repo** (tracked tree or user's machine).

### 8.1 `Docker_deploy_eval.md` findings (a Docker evaluation, not the bug report)

Status key: **Covered** = already in my first-pass issues. **New** = added as an issue in this pass. **Repro** = reproduced here. **Verified** = confirmed in the current code. **Unverified** = needs Docker or was not re-checked. **Stale** = describes a state that no longer exists.

| Report ID | Report claim | Status | Result / reference |
|---|---|---|---|
| C1 | Compose volume typo breaks `docker compose config` for the whole file | **Verified, raised** | Ran `docker compose -f docker-compose.yml config -q` read-only on the user's machine: exit 1, "undefined volume -rag-mcp-new-pip-data". Issue #23, now Medium |
| D1/D2 | Model is `ENV` not `ARG`; no code reads `EMBED_MODEL` | **New, verified** | `Dockerfile:23-24,51-52`; grep of `*.py` finds no reader. Issue #38 |
| D3 | Warm-up cannot pass `trust_remote_code`; `einops` missing | Verified (absence) | No `trust_remote_code` in `src/`, no `einops` in `requirements.txt`/`pyproject.toml`. Irrelevant for bge-m3. Issue #38, plan P3 |
| D4 | `HF_HUB_OFFLINE=1` makes non-baked models unreachable | **New, verified** | `Dockerfile:48-49`. Issue #38 |
| S1/S2 | No model/dimension stamp; swallowed query errors | **New, Repro** | Repro [A], [E]. Issue #31 |
| T2 | BGE query prefix applied to every model | **Covered, Repro** | My #5 (repro [1] and clean wheel install) |
| T1 | `config/` and `src/rag_mcp/data/` copies out of sync | **Covered, partial** | #5 and #25 cover `config.template.yaml` and `server_info.json`. `detection_rules.json` also differs, but only in whitespace (`"src"]` spacing, 1 line), which is cosmetic. The CI sync test in the plan covers all three |
| N1/N2 | Many names; `setup-pypi.bat` installs the wrong PyPI project | **New, verified** | Issue #34 |
| P1/P2/P8 | `.bat`/`.sh` build different deployments; printed re-index command wrong | **New, partly verified** | Names and exec bit verified. Issue #33 |
| P5/P6 | `set -e` vs `errorlevel`; root-owned `mcp.json` | Unverified | Reported only, listed under #33 |
| R1 | Unpinned `sentence-transformers` (6.0.0 vs 5.6.1 in the lock) | **New, verified** | `uv.lock` has 5.6.1; the box resolved 6.3.0. Issue #36 |
| R2 | `uv.lock` pins `mcp 2.0.0` while `pyproject` says `<2.0.0` | **New, verified** | `uv.lock:1266-1267` vs `pyproject.toml:24`. Added to #25 |
| R3/X1/X2 | No CI image build; no Docker test; the setup test re-implements its subject | **Covered / New** | No CI image build is part of #12 and the CI enhancement. Grep of `tests/` for `Dockerfile` or `docker-compose` finds nothing. The setup test is #37 |
| D6/D7 | Multi-stage copies all of site-packages; CPU-torch knowledge only in the Dockerfile | Verified (code) | `Dockerfile:57-58`. Size effect unverified. Issue #36 and plan P3 |
| D9 | Default `CMD` lacks `--no-reindex` | Verified | `Dockerfile:76`. Compose overrides it (`docker-compose.yml:29,44`). In #38 |
| X3 | Setup smoke test points at a missing test file | **New, verified** | Issue #35 |
| S3 | `--estimate` hardcodes 10 KB/chunk | Verified (constant) | `indexer.py:491`, `_indexer.py:513`. Measured 14.7–17.7 KB not re-measured. In #38 |
| D8 | Container runs as root | **Covered** | #24 |
| 6.1 | Background reindex builds `FileReader()` without `pdf_cache_dir` | **Stale / fixed** | `indexing_pipeline.py:42-48` now owns the cache dir and both entry points use it |
| Tier 3 | ONNX-based image under 1 GB | Not assessed | An architectural decision. Listed as an optional P3 item |
| Image size 2.18 GB | Size and layer figures | **Stale** | Not re-measured. The image now also bakes bge-m3 |

Audit counts (37 findings) were not reproduced because `audit_output.txt` is not in the repo.

### 8.2 Observability hardening plan: cross-check (committed version, HEAD `93400d2`)

The committed plan has 22 items: P0 3, P1 4, P2 8, P3 7, plus 2 side findings. Its baseline was 242 passing observability tests; the suite now has 378. The working-tree copy of the same file is an older draft with different numbering (old P1-3 = stderr interleaving, old P1-4 = param bounds, old P1-5 = rotation, old P1-6 = PID, old P1-7 = call correlation); the committed review log renumbered them: old P1-3 → P3-1, old P1-4 → P1-3, old P1-5 → P2-5, old P1-6 → P1-4, old P1-7 → P2-4. **My first cross-check used the old numbers, and called the stderr-interleaving item "open, verified". That was wrong:** the committed review demoted it as "not reproduced", and my own probe agrees (below).

| Plan ID | Item | Status | Evidence / ANALYSIS link |
|---|---|---|---|
| P0-1 | `emit()` can raise into the caller | **Implemented** (committed) and hardened further by the uncommitted change | Tests pass. The committed plan's design (stop writing to stderr after the first failure; `dropped_events` counter) was **not** what was built: the code retries stderr on every event and has no `dropped_events`. The "related risk" in the same item (blocked pipe) is real: **#39, reproduced** |
| P0-2 | Exceptions escaping a tool body leave no trace | **Open, verified** | No context var or unhandled path in `tools/helpers.py`/`observability.py`; `error_type` exists only on `embed_failure` (`observability.py:471-484`). Plan item 1.10 |
| P0-3 | Failures reported as empty or client-error results | **Open, reproduced** (repro_obs.py [6]) | `chroma_store.py:52,60` still `except (ValueError, Exception)`; no `search_degraded` event. `chromadb.errors.NotFoundError` is not a `ValueError` (checked on chromadb 1.5.9), as the plan says. #16, #31 |
| P1-1 | Wall-clock durations | **Implemented** | Further edge case (±inf) fixed by the uncommitted change |
| P1-2 | Replay crashes on a wrong-typed field | **Implemented** | `_name_field`/`_duration_field` validators; replay counts the line as skipped |
| P1-3 | Only `query` is bounded | **Open, reproduced** (repro_obs.py [2]) | **#40** |
| P1-4 | Only `pid` identifies a process | **Open, verified** | No `run_id`/`component`/`version`; entrypoint ends in `exec "$@"`. **#41** |
| P2-1 … P2-8 | Stage timings, indexing events, model events, nested-call ids, rotation, counter dimensions, levels/sink control, unstructured stderr | **Open** (enhancements; not individually re-verified) | P2-5: measured 329 bytes per `tool_call` line (the plan assumes about 450), so growth is slower than the plan estimates. P2-7 would also fix #39 |
| P3-1 | One `stderr.write` under a lock | **Agree: not a defect** | repro_obs.py [3]: 8 threads × 1,500 events into a real pipe gave 12,000 lines, 0 unparsable |
| P3-2 | Prometheus / OpenTelemetry export | Open, optional | |
| P3-3 | `/health` in HTTP mode | Open, verified | No `healthcheck` in `docker-compose.yml` or the Dockerfile |
| P3-4 | One `configure_from_config()` | Open, verified | The same `configure(default_log_path(...))` call is in `server.py:145`, `_server.py:122`, `indexer.py:50`, `_indexer.py:91` |
| P3-5 | Cheaper file sink; message and behaviour disagree | Open, verified | Warning says "file sink disabled for this process" but `_write_file_line` retries on every event (`observability.py:300-316`, no flag) |
| P3-6 | File permissions and query redaction | Open, reproduced | File created `0644`. In **#40** |
| P3-7 | Windows concurrent-append check | **Unverified** | I have no Windows run of a two-process test |
| Side 1 | Compose volume typo | **Verified on the user's machine** | **#23** |
| Side 2 | `_search_code_sync` "No results" substring | **Reproduced** | The plan says "not reproduced". **#32**, repro [B] |

Other disagreement with the plan: none found. The plan is accurate and conservative.

### 8.3 `tool-call-outcome` plan

Parts 1–3 (outcome field, early-return coverage, docs): the plan's own status line says they are implemented, and `tools/helpers.py:14-39` carries the `outcome` argument. I did not audit all 75 early returns. Part 4 (escaping exceptions) is open and is observability P0-2.

### 8.4 `.kiro/specs/docker-deploy-hardening`

- **Status:** all 130 checkboxes are unchecked. The spec is local only (git-ignored), so it cannot be reviewed in a PR.
- **Overlap with this report:** its Docker requirements overlap #23, #24, #31, #33, #36 and #38. The plan should reuse that spec as the detailed task list for those items instead of duplicating it.
- **Deferred Items:** the PDF cache item is already fixed in code (see 8.1, section 6.1). The estimate constant and chunk-size vs window are #38. The duplicated entry points are my P2 enhancement.
- **Other `.kiro` specs** (packet-decoder, pypi-package-publishing, rag-mcp-server, structured-log-indexing, test-suite-reorganization): present, not reviewed.

### 8.6 `doc/TROUBLESHOOTING.md` known issues

| Entry (lines) | Classification |
|---|---|
| `Error encoding query: Already borrowed` (119-129) | **Already in ANALYSIS (#7), now marked observed.** The guide's own cause statement and workaround match |
| Two indexer containers on one volume corrupt the index (64-75); stale results until reconnect (58-62) | **New, #42.** Documented, not reproduced |
| `--project <NAME>` silently does nothing (96-117) | **Stale / fixed in code, #43** (`indexer.py:137-144`) |
| ChromaDB hangs on startup (32-56), `entrypoint.sh: no such file or directory` (76-94), `uvx` PE-resource error (131-160), single-project reindex hook (162-) | Not assessed (environment-specific) |

### 8.5 Reproductions added in this pass

`repro_bugreport.py` (temp ChromaDB, fake embedder; no model needed):

```
[A] 4-dim query vs 3-dim index -> No results found for query: 'dispense'
[B] find_function sections: ["=== Files containing 'CmdDispense' ==="]   (Declarations section dropped)
[C] source chars=2044 chunks=9 joined chars=2821
[D] Path('/base/proj') / '/etc/**' -> /etc/**
[E] collection metadata: {'hnsw:space': 'cosine', 'description': ''}
```

---

## 9. Uncommitted observability changes review

Reviewed on 2026-12-03 from a fresh `git status --porcelain` and `git diff` of `D:\GitHub\pow-mcp-rag-new`, excluding `docs/ANALYSIS.md` and `docs/IMPLEMENTATION_PLAN.md`. Base: `main` at `8c6971b`. Copies of both sides are in `obs_review/` next to this file (`head/`, `work/`, `uncommitted.diff`). All seven files have the same modification time (2026-11-13 17:38), five days after the last commit. There are no stashes and no untracked files other than `docs/`.

### 9.1 What the seven files are

| File | Change | Purpose |
|---|---|---|
| `src/rag_mcp/observability.py` (24 lines changed) | `errors="backslashreplace"` on the JSONL file; `_elapsed_ms` maps ±infinity (not only NaN) to 0.0; the "counters rejected a record" warning gets its own key `counters-rejected` | Follow-up hardening of plan items P0-1, P1-1, P1-2 (all three already implemented in commits) |
| `tests/observability/test_emit_never_raises.py` | Counts stderr attempts by content, not by `write()` calls; new tests for the two separate counter warnings and for a lone surrogate | Guard the above |
| `tests/observability/test_monotonic_durations.py` | ±inf cases (explicit, legacy `start_time`, backfill), strict-JSON check; the `ts` test no longer compares only the year | Guard the above, remove a year-boundary flake |
| `doc/OBSERVABILITY.md` + `src/rag_mcp/data/docs/OBSERVABILITY.md` | Clock guarantee reworded (no "VM resume" claim, "suspended time depends on the platform"); documents `"<unprintable TypeName>"`; reworded serialisation paragraph | Keep docs true to the code; the two copies are identical |
| `tests/observability/test_docs.py` | 3 new tests: portable clock wording, unprintable values, plan status line and `[implemented]` markers | Doc/plan consistency |
| `doc/specifications/observability-hardening/plan.md` (529 lines changed) | Status line "P0-1, P1-1 and P1-2 implemented" and `[implemented]` markers, **but delivered as a rewrite of an older draft** | See U1 |

**They fix no numbered issue of this report (#1–#43).** They harden OBS P0-1, P1-1 and P1-2.

**Do they contain a bug list?** No. The only list of defects among them is the plan file, which is the observability plan already cross-checked in 8.2 (and its committed version is the better copy).

### 9.2 Findings

| ID | Severity | Finding |
|---|---|---|
| U1 | **Medium** (documentation regression) | The working-tree `plan.md` is not an edit of HEAD. It differs from the first-draft commit `090b2d8` (2026-11-06) by only 6 lines (the status line and three `[implemented]` markers; checked with `git diff 090b2d8`), and from HEAD by 525 lines. The likely cause (inferred, not provable) is that the status edit was made on an old copy of the draft and written over the revised file. Committing it would **silently discard the committed second-pass review** (`93400d2`, 2026-11-11): the review log; the P0-3 split (a)/(b); the `NotFoundError` reproduction; the demotions (stderr interleaving → P3-1 "not reproduced", rotation → P2-5); the `search_code` side finding; the 242-test baseline. 525 lines differ after normalising line endings. **Fix:** keep HEAD's `plan.md` and apply only the three status edits. The patch `obs_plan_status_proposed.patch` (37 lines, next to this file) was tested: with it, all 378 observability tests pass |
| U2 | Low | **Correct and needed:** a lone surrogate in a param (valid as a JSON `\ud800` escape from a client) made the file write raise. HEAD then dropped that event from the file and printed a misleading "file sink disabled" warning. The new test fails on HEAD code and passes with the change; stderr is unaffected (Python's own stderr already uses `backslashreplace`). The file now holds `\ud800`, which is again a valid JSON escape (repro_obs.py [5]) |
| U3 | Low | **Correct:** `inf` durations produced the non-standard JSON token `Infinity` and a counter rejection. They now become 0.0. Caveat: it is silent, so a bad caller shows up as a 0.0 ms call and a small undercount of `total_duration_ms` |
| U4 | Info | `counters-rejected` as a separate warning key is correct: a rejected record no longer hides a later failing `ingest`. The comment listing the keys (`observability.py:106`) was updated. `configure()` still re-arms all keys |
| U5 | Low | `test_docs.py::test_hardening_plan_status_reflects_implementation` pins exact wording of the plan (`"P0-1, P1-1 and P1-2 implemented"` and `[implemented]` at the end of three headings). It fails against HEAD's plan (U1) and will need an edit whenever a status changes. Prefer asserting only that "nothing implemented" is gone, or drop it |
| U6 | Info | The implementation does not follow the committed plan's P0-1 design (stop stderr after the first failure; `dropped_events`). It follows the first draft ("warn once; swallow"). Either update the plan text to what was built, or build the rest. The blocked-pipe hang is **#39** |
| U7 | Info | Thread-safety, performance, leakage of the new code: no new issues. File writes are under `_file_lock`; counters under their own lock; stderr prints are unlocked but 8 threads × 1,500 events gave 12,000 intact lines [3]. Cost 24 µs per event with the file sink, 329 bytes per `tool_call` line [4]. The change adds no new fields to events. Existing exposure (params as received, `0644` file) is **#40** |

### 9.3 Verification

| Check | Result |
|---|---|
| `tests/observability` with the change, Py 3.12 | **378 passed** (3 seeds: 1, 777, 31337, plus one default run); Py 3.11: 378 passed |
| Full suite with the change | **664 passed, 5 skipped** |
| Coverage of `observability.py` (branch) | 99% (353 statements, 4 missed: lines 176, 278-279, 617; one partial branch 346→349). **No changed line is uncovered** |
| New tests against HEAD's `observability.py` | **5 fail** (the two warning/surrogate tests and three non-finite duration cases): the new tests detect the defects they target |
| HEAD's tests against the new code | 367 passed: the change is backward compatible |
| New tests against HEAD's plan and docs | 3 fail (the two doc tests need the new doc text; the plan test needs U1's patch). With HEAD plan + the proposed patch + new docs: 378 passed |
| ruff `F,B,E9,S` on `observability.py` | 1 finding: S110 `try/except/pass` in `_warn_once` (intentional) |
| mypy on `observability.py` | no issues |

### 9.4 Verdict

**Not safe to commit as-is, because of `plan.md` (U1). Everything else is safe.**
1. Commit 1, `fix(observability): …`: `observability.py`, the three test files except the plan-status test, `doc/OBSERVABILITY.md` and its bundled copy. All of it passes without any plan change.
2. Commit 2, `docs(observability): mark P0-1, P1-1, P1-2 implemented`: HEAD's `plan.md` plus `obs_plan_status_proposed.patch`, together with the `test_docs.py` plan-status test (softened as in U5, or as is).
3. Do **not** commit the working-tree `plan.md`. Save it elsewhere first if its text matters to Paulo (the old-numbering draft is also at `obs_review/work/`).
4. Before or after: fix #39 and #40, which the change does not touch.

Nothing was applied to the repo: the patch is only on the analysis box.

---

## Appendix A — commands

On the user's machine (read-only, PowerShell):
```powershell
cd D:\GitHub\pow-mcp-rag-new; git status --short; git log --oneline -5; git rev-parse HEAD
git diff --stat; git branch -vv; git remote -v
# zip of tracked working-tree files (only write; deleted afterwards)
Add-Type -AssemblyName System.IO.Compression.FileSystem; $out='C:\Users\plsma\pow-mcp-rag-new-snapshot.zip'
$zip=[System.IO.Compression.ZipFile]::Open($out,'Create'); foreach($f in (git -c core.quotepath=off ls-files)){...CreateEntryFromFile...}; $zip.Dispose()
git -c core.quotepath=off diff        # saved as uncommitted.diff
Remove-Item -LiteralPath 'C:\Users\plsma\pow-mcp-rag-new-snapshot.zip'   # Test-Path → False
```
Snapshot SHA-256: `5DBD6064B8C702DA74D75CDD2694430883ACE37E0A42D25EB5A25960E11E068D` (identical on both sides).

On the box (`/workspace/pow-mcp-rag-new/src-tree`):
```bash
uv venv .venv --python 3.12
uv pip install torch --index-url https://download.pytorch.org/whl/cpu
uv pip install -e "src-tree[dev]" pytest-cov ruff mypy
# models (once)
HF_HOME=$PWD/../hf-home python -c "from sentence_transformers import SentenceTransformer, CrossEncoder; SentenceTransformer('BAAI/bge-m3'); CrossEncoder('BAAI/bge-reranker-v2-m3')"
# offline, no cache (shows model dependency)
HF_HUB_OFFLINE=1 pytest -p no:randomly -q -rfEs --cov=...            # → collection error in tests/mcp_tools
HF_HUB_OFFLINE=1 HF_HOME=/tmp/empty-hf pytest -p no:randomly -q -rfEs --ignore=tests/mcp_tools   # → 3 failed, 606 passed, 5 skipped
# full
HF_HUB_OFFLINE=1 HF_HOME=../hf-home pytest -p no:randomly -q -rfEs --durations=20 \
  --cov=rag_mcp --cov=server --cov=indexer --cov=scripts --cov-report=term --cov-report=json:../logs/cov.json   # → 664 passed, 5 skipped
for s in 12345 987 4242; do HF_HUB_OFFLINE=1 HF_HOME=../hf-home pytest -q -rfE --randomly-seed=$s; done
# Python 3.11 (CI parity)
uv venv venv311 --python 3.11 && ... && venv311/bin/python -m pytest -q -rfE              # → 664 passed, 5 skipped
# static analysis
ruff check --no-cache --select F,B,S,E9 --statistics src server.py indexer.py scripts      # 59
ruff check --no-cache src server.py indexer.py scripts                                     # 163 (default set)
mypy --ignore-missing-imports src/rag_mcp                                                  # 155 lines
# packaging
uv build --out-dir ../wheels && uvx twine check ../wheels/*                                # PASSED ×2
python -m zipfile -l pow_rag_mcp-1.2.1-py3-none-any.whl                                   # includes scripts/ (8), no server.py
uv lock --check                                                                            # fails: lock records 1.0.0
# clean wheel install smoke test (Py 3.11, fake HOME)
rag-mcp config; rag-mcp docs; rag-mcp serve --list-tools                                   # 21 tools; "Model ready (10972ms)"
# reproductions
python repro_tools.py
# secrets
find . -name ".env*"; grep -rnIE "(api[_-]?key|secret|token|password)\s*[:=]\s*['\"][A-Za-z0-9_\-]{12,}" .; grep -rnIE "AKIA…|ghp_…|sk-…|pypi-…|hf_…" .   # none
```

## Appendix B — `repro_tools.py` output (trimmed)
```
[1] src/rag_mcp/data/config.template.yaml: model='BAAI/bge-m3' query_instruction='Represent this sentence for searching relevant passages: '
[1] config/config.template.yaml: model='BAAI/bge-m3' query_instruction=''
[2] indexed files before: ['src/README.md', 'src/a.py', 'src/data.py', 'src/schema.py']
[2] remove_file_from_index('a.py') -> ["Removed 'a.py' from project 'p' index.", '  Chunks deleted: 3']
[2] indexed files after: ['src/README.md']
[3] add_pattern('../outside/*.txt') -> Pattern indexed and saved to config!
[3] indexed files now: ['../outside/secret.txt', 'src/README.md']
[3] get_document refuses '..': Error: file_path must not contain '..'
[3] but search_docs returns its content: True
[3] persisted pattern in config.yaml: True
[4] add_file(outside) -> File indexed and saved to config! | stored as: ['  File: secret.txt']
[5] add_folder(docs, '../../outside/*') -> Folder indexed and saved to config!
```
All of this ran in a temp dir with a fake embedder and a temp ChromaDB. The "secret" was a dummy marker string.

Also reproduced:
```
LogPipeline(..., settings=LogSettings()).select_parser('x')
→ AttributeError 'LogSettings' object has no attribute 'dmp_fallback_detect'
```

## Appendix C — files next to this report
- `logs/`: raw outputs of every run (pytest, coverage JSON, ruff, mypy, startup timings, model download).
- `repro_tools.py`: the reproduction script.
- `repro_bugreport.py`: reproductions [A]–[E] for the cross-check (section 8.5). It needs only the snapshot, chromadb and no model.
- `repro_obs.py`: probes [1]–[6] for the observability review (blocked pipe, secrets in params, thread interleaving, cost per event, surrogate/inf, masked ChromaDB failure).
- `obs_review/` (HEAD and working-tree copies of the 7 files, `uncommitted.diff`) and `obs_plan_status_proposed.patch`.
- `IMPLEMENTATION_PLAN.md`: the implementation plan for this report (kept on the analysis box only).
- The snapshot and the diff are at `/workspace/pow-mcp-rag-new/snapshot.zip` and `/workspace/pow-mcp-rag-new/uncommitted.diff`.
