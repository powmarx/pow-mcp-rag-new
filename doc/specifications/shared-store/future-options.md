# Shared index: current limits and the migration to a Chroma server

## The problem

Several processes can open one local ChromaDB index: one MCP server per client window, the
indexer, and containers that mount the same volume. "Chroma is thread-safe but not
process-safe", and the [Chroma Cookbook](https://cookbook.chromadb.dev/running/deployment-patterns/)
advises against several processes writing to one local path. Measured with chromadb 1.5.9:
after another process writes, a running process sees the new records in `get` and `count`, but
its vector search keeps the vectors it loaded, deleted ids included. A new process, or a new
ChromaDB client after the client cache is cleared, sees the current index.

`config.yaml` is shared safely between rag-mcp processes: every change they make reads the file,
applies the change and writes it atomically under a short lock, and a running server reloads the
project list when the file changes. A change of model or storage still needs a server restart.
A hand edit of the file does not take the lock.

## Today: careful use

TROUBLESHOOTING.md, "Several MCP clients on one index", lists the rules: one server per index,
no indexer while a server writes, and a reconnect after each index run.

## Option kept for later: a local write lock

A write lock in `<storage.path>/.rag-mcp/` with the owner's component, pid, run id, host,
operation and project; a generation counter that makes readers reopen the store; a registry of
the processes that use the index; a `store_lock` warning event and a `process_start` event that
lists the other processes. It works on one machine and across containers that share a volume,
not on network folders (NFS, SMB). Rough estimate: 4 to 5 hours. The migration below makes it
unnecessary.

## Migration to a Chroma server

Measured with `chroma run --path <copy of a 163 MB index used with chromadb 1.5.9>`:

- The server opens the existing local index as it is: no reindex, and the collection stamps are
  kept.
- A long-running client sees the records and deletions of another client at once.
- The server starts in about 3 seconds.

Steps:

1. `storage.mode: remote` and `storage.url`: `ChromaStore.connect` already has a remote branch,
   `chromadb.HttpClient(host=storage.url)`, which passes the whole URL as the host and was never
   tested. Parse the URL into host, port and scheme. `storage.path` stays for the PDF cache and
   the event log. `scripts/diagnose_chromadb.py` reads SQLite and stays local only.
2. A test fixture that starts a Chroma server, also in CI.
3. Local use: the MCP server starts `chroma run` when the port is free and connects when it is
   taken. To decide: whether the Chroma server outlives the process that started it, and who
   stops it.
4. Docker: a `chroma` service in compose; the `docker run -i` entries and the indexer join its
   network and use `http://chroma:<port>`.
5. Documentation and the changelog.

Rough estimate: 7 to 9 hours, or 5 to 6 without step 3.

Known points:

- On Windows, `.venv\Scripts\chroma.exe run` exits with status 1 and no output. Running the CLI
  through Python with `PYTHONIOENCODING=utf-8` works. Probable cause: the emoji in the banner
  (not confirmed).
- `chromadb.HttpClient` defaults to port 8000, the default of the MCP HTTP transport. Pick
  another port for the Chroma server.
- Authentication was not checked for chromadb 1.5.9. Bind the server to `127.0.0.1` locally and
  check the options before any network or cloud deployment.
- Run the client and the server from the chromadb version that `uv.lock` pins. Compatibility
  between versions was not checked.
- Re-indexing a file is still two operations (delete its chunks, then upsert the new ones). Two
  indexers on one project can interleave their changes to the same file.

## Other options for a cloud deployment

| Option | What changes |
|---|---|
| Chroma Cloud | `chromadb.CloudClient` with an API key instead of `HttpClient`. `chroma copy --to-cloud` copies a local index. |
| One writer service | The MCP server owns every write. The indexer and the setup scripts ask it over MCP or HTTP. Needs authentication on the HTTP transport. |
| Another vector store (pgvector, Qdrant) | A second implementation behind the `ChromaStore` interface and a migration of the existing indexes. |
