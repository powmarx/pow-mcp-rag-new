# Changing the embedding model

This is the one place that describes how to change the embedding model. Other documents link
here.

## What to know first

- **A model change needs a reset reindex of every affected collection.** Vectors from two models
  cannot be searched together. Each collection records the model that built it, and after a
  change the indexer stops for that project and the searches leave it out, until it is rebuilt
  with `--reset`.
- **Docker reads the configuration from the data volume.** The container reads
  `/app/data/config.yaml` in the data volume (`RAG_CONFIG_PATH`). The `config/` files in the
  repository only seed a new, empty volume. Once the volume holds a `config.yaml`, editing the
  repository files changes nothing.
- **Rebuilding the image does not change the model.** The configured model id comes from the
  `config.yaml` in the volume, not from the image.
- **The image only holds the models it was built with**, and it runs offline (`HF_HUB_OFFLINE=1`).
  A model that is not in the image needs either a rebuild that includes it, or a run with offline
  mode turned off. In the second case the container downloads the model on every start, because
  the download is lost when the container is removed.

## Steps: Docker

The names below are the defaults from `docker/defaults.env`. The summary printed by
`setup-docker` shows the exact commands of your deployment.

1. Check that the image has the model:
   `docker run --rm --entrypoint ls rag-mcp:latest /opt/hf-cache/hub`
2. If it does not, rebuild the image with the model as a build argument:
   `docker build --build-arg EMBED_MODEL=<model id> -t rag-mcp:latest .`
   `RERANK_MODEL` sets the reranker the same way. A new data volume then gets a `config.yaml`
   that names these models. An existing volume keeps its `config.yaml`: edit it in step 3.
3. Edit `embedding.model` in the volume's config:
   `docker run --rm -it -v rag-mcp-data:/app/data alpine vi /app/data/config.yaml`
4. Reset reindex every project:
   `docker run --rm -v "<projects folder>:/projects:ro" -v rag-mcp-data:/app/data rag-mcp:latest rag-mcp index --reset`
5. Restart the MCP client (for Kiro, restart Kiro), so the server loads the new model.

## Steps: pip, `uv tool install` or uvx

1. Find the config file: `rag-mcp config`
2. Edit `embedding.model` in that file.
3. Reset reindex every project: `rag-mcp index --reset` (with uvx:
   `uvx --from pow-rag-mcp rag-mcp index --reset`). The first run downloads the model.
4. Restart the MCP client.

## Steps: repository checkout

1. Edit `embedding.model` in `config/config.yaml`.
2. Reset reindex every project: `python indexer.py --reset`
3. Restart the MCP client.

Leave `embedding.query_instruction` out unless the model needs a specific prefix. Without it, the
prefix comes from the prompt table for the model id.

## Messages and what to run

`<collection>` is the collection the message names, and `<project>` is its name without the
`rag_` prefix. "Reset the project" means `rag-mcp index --reset --project <project>` (pip,
`uv tool install`), `uvx --from pow-rag-mcp rag-mcp index --reset --project <project>` (uvx),
`python indexer.py --reset --project <project>` (repository checkout), or
`docker run --rm -v "<projects folder>:/projects:ro" -v rag-mcp-data:/app/data rag-mcp:latest rag-mcp index --reset --project <project>`
(Docker). Each message prints the form of the installation that shows it, with the names the
setup scripts wrote into `RAG_INDEX_COMMAND`.

| Message starts with | Where | What to run |
|---|---|---|
| `Collection '<collection>' was indexed with embedding model ...` | indexer, search | Reset the project |
| `Collection '<collection>' was indexed with embedding dimension ...` | indexer | Reset the project |
| `Collection '<collection>' has no embedding stamp and its stored vectors have dimension N, but ...` | indexer | Reset the project |
| `ChromaDB rejected a write to collection '<collection>' ...` | indexer | Reset the project |
| `<collection>: the collection stores N-dimension vectors but the configured embedding model produces M-dimension vectors` | search | Reset the project |
| `Collection '<collection>' has no embedding stamp and its stored vectors have dimension N, outside the valid range 1 to 8192 ...` | indexer, search | No reset: the store is damaged. Run `scripts/diagnose_chromadb.py` (see TROUBLESHOOTING.md). |
| `Could not write the embedding stamp of collection '<collection>' ...` | indexer | Run `scripts/diagnose_chromadb.py`, then run the index again |
| `Could not reset collection '<collection>' ...` | indexer | Stop the processes that use the store (the MCP server), then run the reset again |

Two warnings need no action. `Collection '<collection>' has no embedding stamp ...` means the
collection was built before stamps existed. The next index run records the stamp.
`... was indexed with query instruction ...` means the query prefix changed, and no reindex is
needed.
