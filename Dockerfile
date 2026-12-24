#
# Multi-stage build for rag-mcp MCP server.
#
# Stage 1 (builder): installs the exact versions pinned in uv.lock into
#   /opt/venv (CPU torch, no dev extras), downloads the embedding and
#   reranker models, then installs the project itself into /opt/venv as a
#   wheel. The project comes last, so a code change does not invalidate the
#   dependency and model layers.
# Stage 2 (runtime): copies /opt/venv, the model cache, the server.py and
#   indexer.py shims, config/ and scripts/ into a fresh slim image — no uv,
#   no compilers, no test deps. The code runs from /opt/venv, so the
#   rag-mcp command and python server.py / indexer.py run the same code.
#
#   Build:  docker build -t rag-mcp:latest .
#   Index:  docker compose run --rm indexer
#   Serve:  docker run -i --rm \
#             -v /host/git:/projects:ro \
#             -v rag-mcp-data:/app/data \
#            rag-mcp:latest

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

# The project itself, after the models so a code change keeps their layer.
# --no-editable: a wheel in /opt/venv. An editable install would point at
# /build, which the runtime stage does not have.
COPY README.md LICENSE MANIFEST.in ./
COPY src/ ./src/
COPY scripts/ ./scripts/
RUN uv sync --locked --no-editable --no-cache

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
    RAG_DATA_PATH=/app/data \
    RAG_RUNTIME=docker \
    EMBED_MODEL=BAAI/bge-m3 \
    RERANK_MODEL=BAAI/bge-reranker-v2-m3

WORKDIR /app

# Copy the locked virtual environment from builder. Both stages use
# python:3.13-slim, so its interpreter link resolves here.
COPY --from=builder /opt/venv /opt/venv

# Copy baked HF model cache.
COPY --from=builder /opt/hf-cache /opt/hf-cache

# The code is in /opt/venv. server.py and indexer.py are the shims that
# mcp.json entries and documented commands run (python server.py, python
# indexer.py). config/ holds the template the entrypoint seeds, scripts/
# the setup helpers that setup-docker.bat/.sh run in the image.
COPY server.py indexer.py ./
COPY config/ ./config/
COPY scripts/ ./scripts/
COPY docker/entrypoint.sh /usr/local/bin/entrypoint.sh
RUN chmod +x /usr/local/bin/entrypoint.sh

VOLUME ["/app/data", "/projects"]
# rag-mcp serve --http listens on 127.0.0.1 outside a container. Here it
# listens on every interface, since a published port arrives on the
# container's network interface. docker run -p decides who can connect.
ENV MCP_HTTP_HOST=0.0.0.0
EXPOSE 8000

ENTRYPOINT ["/usr/local/bin/entrypoint.sh"]
# The server does not re-index at startup: indexing is the indexer service's job.
CMD ["rag-mcp", "serve"]
