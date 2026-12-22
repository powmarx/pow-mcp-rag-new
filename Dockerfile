#
# Multi-stage build for rag-mcp MCP server.
#
# Stage 1 (builder): installs the exact versions pinned in uv.lock into
#   /opt/venv (CPU torch, no dev extras), then downloads the embedding and
#   reranker models.
# Stage 2 (runtime): copies /opt/venv, the model cache and the app code into a
#   fresh slim image — no uv, no compilers, no test deps.
#
#   Build:  docker build -t wsl --update rag-mcp-new-pip:latest .
#   Index:  docker compose run --rm indexer
#   Serve:  docker run -i --rm \
#             -v /host/git:/projects:ro \
#             -v rag-mcp-new-pip-data:/app/data \
#            rag-mcp-new-pip:latest

# ---------------------------------------------------------------------------
# Stage 1 — builder
# ---------------------------------------------------------------------------
FROM python:3.13-slim AS builder

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    HF_HOME=/opt/hf-cache \
    EMBED_MODEL=BAAI/bge-m3 \
    RERANK_MODEL=BAAI/bge-reranker-v2-m3

WORKDIR /build

# Install the versions pinned in uv.lock, and nothing else (spec
# docker-deploy-hardening Requirement 14). --locked fails the build when
# uv.lock is missing or does not match pyproject.toml. torch comes from the
# PyTorch CPU index, as the lock records it.
COPY --from=ghcr.io/astral-sh/uv:0.11.32 /uv /usr/local/bin/uv
ENV UV_PROJECT_ENVIRONMENT=/opt/venv \
    UV_PYTHON_DOWNLOADS=never \
    UV_LINK_MODE=copy \
    PATH=/opt/venv/bin:$PATH
COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-install-project --no-cache

# Pre-download and cache the embedding + reranker models inside the image.
RUN python -c "from sentence_transformers import SentenceTransformer; SentenceTransformer('${EMBED_MODEL}')" \
 && python -c "from sentence_transformers import CrossEncoder; CrossEncoder('${RERANK_MODEL}')"

# ---------------------------------------------------------------------------
# Stage 2 — runtime
# ---------------------------------------------------------------------------
FROM python:3.13-slim AS runtime

ENV PYTHONUNBUFFERED=1 \
    PATH=/opt/venv/bin:$PATH \
    HF_HOME=/opt/hf-cache \
    HF_HUB_OFFLINE=1 \
    TRANSFORMERS_OFFLINE=1 \
    RAG_CONFIG_PATH=/app/data/config.yaml \
    EMBED_MODEL=BAAI/bge-m3 \
    RERANK_MODEL=BAAI/bge-reranker-v2-m3

WORKDIR /app

# Copy the locked virtual environment from builder. Both stages use
# python:3.13-slim, so its interpreter link resolves here.
COPY --from=builder /opt/venv /opt/venv

# Copy baked HF model cache.
COPY --from=builder /opt/hf-cache /opt/hf-cache

# Application code — server/indexer runtime plus setup scripts (used by
# setup-docker.bat/.sh at first-run time: discovery + mcp.json generation).
COPY server.py indexer.py ./
COPY src/ ./src/
COPY config/ ./config/
COPY scripts/ ./scripts/
COPY docker/entrypoint.sh /usr/local/bin/entrypoint.sh
RUN chmod +x /usr/local/bin/entrypoint.sh

VOLUME ["/app/data", "/projects"]
EXPOSE 8000

ENTRYPOINT ["/usr/local/bin/entrypoint.sh"]
# --no-reindex, like docker-compose.yml and the mcp.json that setup-docker
# writes: indexing is the indexer service's job, not every server start's.
CMD ["python", "server.py", "--no-reindex"]
