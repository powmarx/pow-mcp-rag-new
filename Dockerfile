#
# Multi-stage build for rag-mcp MCP server.
#
# Stage deps: installs the exact versions pinned in uv.lock into /opt/venv
#   (CPU torch, no dev extras, not the project) and downloads the embedding
#   and reranker models into /opt/hf-cache.
# Stage wheel: builds the project wheel.
# Stage runtime: copies the models, then the dependencies, then installs the
#   wheel, so a code change rebuilds only the small layers. It adds the
#   server.py and indexer.py shims, config/ and scripts/ — no uv, no
#   compilers, no test deps. The code runs from /opt/venv, so the rag-mcp
#   command and python server.py / indexer.py run the same code.
#
#   Build:  docker build -t rag-mcp:latest .
#           docker build --build-arg EMBED_MODEL=<id> --build-arg RERANK_MODEL=<id> -t rag-mcp:latest .
#   Index:  docker compose run --rm indexer
#   Serve:  docker run -i --rm \
#             -v /host/git:/projects:ro \
#             -v rag-mcp-data:/app/data \
#            rag-mcp:latest
#
# Needs BuildKit (the default of Docker Desktop and docker compose) for the
# RUN --mount of the runtime stage.

# The models baked into the image. A new data volume gets a config.yaml that
# names them (runtime stage). scripts/check_model_defaults.py checks that
# these defaults are the recommended ids of src/rag_mcp/model_defaults.py.
ARG EMBED_MODEL=BAAI/bge-m3
ARG RERANK_MODEL=BAAI/bge-reranker-v2-m3
ARG UV_IMAGE=ghcr.io/astral-sh/uv:0.11.32

FROM ${UV_IMAGE} AS uv

# ---------------------------------------------------------------------------
# Stage deps: the locked dependencies and the models
# ---------------------------------------------------------------------------
FROM python:3.13-slim AS deps

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    HF_HOME=/opt/hf-cache

WORKDIR /build

# Install the versions pinned in uv.lock, and nothing else (spec
# docker-deploy-hardening Requirement 14). --locked fails the build when
# uv.lock is missing or does not match pyproject.toml. torch comes from the
# PyTorch CPU index, as the lock records it.
COPY --from=uv /uv /usr/local/bin/uv
ENV UV_PROJECT_ENVIRONMENT=/opt/venv \
    UV_PYTHON_DOWNLOADS=never \
    UV_LINK_MODE=copy \
    PATH=/opt/venv/bin:$PATH
COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-install-project --no-cache

# Pre-download and cache the embedding + reranker models inside the image,
# then delete the second copy of the weights that transformers downloads from
# a conversion pull request (2.1 GB for BAAI/bge-m3, docker/prune_hf_cache.py).
# The ARGs are declared here, after the dependencies: another model keeps the
# cached dependency layer.
ARG EMBED_MODEL
ARG RERANK_MODEL
COPY docker/prune_hf_cache.py /tmp/prune_hf_cache.py
RUN python -c "from sentence_transformers import SentenceTransformer; SentenceTransformer('${EMBED_MODEL}')" \
 && python -c "from sentence_transformers import CrossEncoder; CrossEncoder('${RERANK_MODEL}')" \
 && python /tmp/prune_hf_cache.py

# ---------------------------------------------------------------------------
# Stage wheel: the project
# ---------------------------------------------------------------------------
FROM deps AS wheel
COPY README.md LICENSE MANIFEST.in ./
COPY src/ ./src/
RUN uv build --wheel --out-dir /wheels --no-cache

# ---------------------------------------------------------------------------
# Stage runtime
# ---------------------------------------------------------------------------
FROM python:3.13-slim AS runtime
ARG EMBED_MODEL
ARG RERANK_MODEL

ENV PYTHONUNBUFFERED=1 \
    PATH=/opt/venv/bin:$PATH \
    HF_HOME=/opt/hf-cache \
    HF_HUB_OFFLINE=1 \
    TRANSFORMERS_OFFLINE=1 \
    RAG_CONFIG_PATH=/app/data/config.yaml \
    RAG_DATA_PATH=/app/data \
    RAG_RUNTIME=docker

LABEL rag-mcp.embedding-model="${EMBED_MODEL}" \
      rag-mcp.reranker-model="${RERANK_MODEL}"

WORKDIR /app

# The models first and the dependencies next: both change only with the
# models or uv.lock, so a code change keeps these large layers. Both stages
# use python:3.13-slim, so the interpreter link of /opt/venv resolves here.
COPY --from=deps /opt/hf-cache /opt/hf-cache
COPY --from=deps /opt/venv /opt/venv

# The project wheel, without its dependencies (they are in /opt/venv).
# uv and the wheel are mounted for this step only and are not in the image.
RUN --mount=from=uv,source=/uv,target=/usr/local/bin/uv \
    --mount=from=wheel,source=/wheels,target=/wheels \
    uv pip install --python /opt/venv/bin/python --no-deps --no-cache /wheels/*.whl

# The code is in /opt/venv. server.py and indexer.py are the shims that
# mcp.json entries and documented commands run (python server.py, python
# indexer.py). config/ holds the template the entrypoint seeds, scripts/
# the setup helpers that setup-docker.bat/.sh run in the image.
COPY server.py indexer.py ./
COPY config/ ./config/
COPY scripts/ ./scripts/

# The template names the models baked into this image. The build fails when
# a model line of the template is not found.
RUN sed -i \
      -e "s|^  model: \"BAAI/bge-m3\"$|  model: \"${EMBED_MODEL}\"|" \
      -e "s|^  model: \"BAAI/bge-reranker-v2-m3\"$|  model: \"${RERANK_MODEL}\"|" \
      config/config.template.yaml \
 && grep -qx "  model: \"${EMBED_MODEL}\"" config/config.template.yaml \
 && grep -qx "  model: \"${RERANK_MODEL}\"" config/config.template.yaml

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
