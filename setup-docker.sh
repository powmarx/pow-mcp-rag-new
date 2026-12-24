#!/bin/bash
# RAG MCP Server - Docker setup (Phase 1) for Linux/macOS
# Builds the image, generates a docker config (container paths), indexes all
# sibling projects, and wires up mcp.json to launch the server via docker.
#
# Requires: Docker. No local Python needed.
#
# Usage:
#   ./setup-docker.sh
#   ./setup-docker.sh --src /path/to/projects
#   ./setup-docker.sh --image my-rag
#   ./setup-docker.sh --data-volume my-rag-data
#   ./setup-docker.sh --server-name my-rag --src /path/to/projects --image my-rag
#   ./setup-docker.sh --no-cache
#
# Default image, data volume and MCP server names: docker/defaults.env.
# --image without --data-volume uses <image>-data as the data volume.

set -e

echo "=== RAG MCP Server - Docker Setup ==="
echo ""

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
PROJECTS_ROOT="$(dirname "$SCRIPT_DIR")"

IMAGE_ARG=""
VOLUME_ARG=""
SERVER_NAME_ARG=""
NO_CACHE=""
while [ $# -gt 0 ]; do
    case "$1" in
        --src) PROJECTS_ROOT="$(cd "$2" && pwd)"; shift 2 ;;
        --image) IMAGE_ARG="$2"; shift 2 ;;
        --data-volume) VOLUME_ARG="$2"; shift 2 ;;
        --server-name) SERVER_NAME_ARG="$2"; shift 2 ;;
        --no-cache) NO_CACHE="--no-cache"; shift ;;
        *) shift ;;
    esac
done

# Default names from docker/defaults.env (KEY=VALUE lines, # comments).
DEFAULTS_FILE="$SCRIPT_DIR/docker/defaults.env"
if [ ! -f "$DEFAULTS_FILE" ]; then
    echo "ERROR: Deployment names not found: $DEFAULTS_FILE"
    exit 1
fi
while IFS='=' read -r key value; do
    case "$key" in
        IMAGE_NAME) DEF_IMAGE_NAME="$value" ;;
        IMAGE_TAG) DEF_IMAGE_TAG="$value" ;;
        DATA_VOLUME) DEF_DATA_VOLUME="$value" ;;
        MCP_SERVER_NAME) DEF_MCP_SERVER_NAME="$value" ;;
    esac
done < "$DEFAULTS_FILE"

# Resolve the names: a flag overrides the default.
IMAGE_NAME="${IMAGE_ARG:-$DEF_IMAGE_NAME}"
IMAGE_TAG="$IMAGE_NAME:$DEF_IMAGE_TAG"
if [ -n "$VOLUME_ARG" ]; then
    DATA_VOLUME="$VOLUME_ARG"
elif [ -n "$IMAGE_ARG" ]; then
    DATA_VOLUME="$IMAGE_ARG-data"
else
    DATA_VOLUME="$DEF_DATA_VOLUME"
fi
SERVER_NAME="${SERVER_NAME_ARG:-$DEF_MCP_SERVER_NAME}"
MCP_JSON="$HOME/.kiro/settings/mcp.json"
FAILED_ARGS=()

echo "Detected PROJECTS_ROOT: $PROJECTS_ROOT"
echo "Repo path:            $SCRIPT_DIR"
echo "Image:                $IMAGE_TAG"
echo "Data volume:          $DATA_VOLUME"
echo "MCP server name:      $SERVER_NAME"
echo ""

# Verify Docker is available
if ! docker version >/dev/null 2>&1; then
    echo "ERROR: Docker not found or not running. Start Docker and retry."
    exit 1
fi

echo "[1/4] Building image $IMAGE_TAG ..."
docker build $NO_CACHE -t "$IMAGE_TAG" "$SCRIPT_DIR"

echo ""
echo "[2/4] Discovering projects (container paths under /projects) ..."
# Discovery writes the config INTO the data volume (/app/data/config.yaml),
# seeding from the image's bundled template. The running server reads it from
# there (RAG_CONFIG_PATH), so no repo files are needed at runtime.
# Selection is done on the HOST (no in-container TTY needed): list folders,
# prompt here, then run discovery non-interactively with --select.
if ! docker run --rm \
    -v "$PROJECTS_ROOT":/projects:ro \
    -v "$DATA_VOLUME":/app/data \
    "$IMAGE_TAG" \
    python scripts/setup_discover.py /projects --config /app/data/config.yaml --list; then
    FAILED_ARGS=(--failed discovery)
fi

echo ""
read -r -p "Select folders to index (comma-separated numbers, 'all', or 'none') [all]: " SELECTION
SELECTION="${SELECTION:-all}"

if ! docker run --rm \
    -v "$PROJECTS_ROOT":/projects:ro \
    -v "$DATA_VOLUME":/app/data \
    "$IMAGE_TAG" \
    python scripts/setup_discover.py /projects --config /app/data/config.yaml --select "$SELECTION"; then
    echo "WARNING: Discovery had issues."
    FAILED_ARGS=(--failed discovery)
fi

echo ""
echo "[3/4] Indexing selected projects into volume $DATA_VOLUME ..."
# Messages of the indexer show the command of this run (rag_mcp/commands.py).
if ! docker run --rm \
    -v "$PROJECTS_ROOT":/projects:ro \
    -v "$DATA_VOLUME":/app/data \
    -e "RAG_INDEX_COMMAND=docker run --rm -v \"$PROJECTS_ROOT:/projects:ro\" -v $DATA_VOLUME:/app/data $IMAGE_TAG rag-mcp index" \
    "$IMAGE_TAG" \
    rag-mcp index; then
    echo "WARNING: Indexing had issues. Review the output above."
    FAILED_ARGS+=(--failed indexing)
fi

echo ""
echo "[4/4] Updating mcp.json for Kiro (docker command) ..."
MCP_STATUS="skipped"
if [ -d "$HOME/.kiro" ]; then
    mkdir -p "$HOME/.kiro/settings"
    # Update the user-level mcp.json by mounting ~/.kiro into the container.
    if docker run --rm \
        -v "$HOME/.kiro":/hostkiro \
        "$IMAGE_TAG" \
        python scripts/setup_mcp_config.py --docker \
            --projects-dir "$PROJECTS_ROOT" \
            --image "$IMAGE_TAG" \
            --data-volume "$DATA_VOLUME" \
            --out /hostkiro/settings/mcp.json \
            --server-name "$SERVER_NAME"; then
        MCP_STATUS="written"
    else
        MCP_STATUS="failed"
    fi
else
    echo "[skip] Kiro not detected (~/.kiro not found), skipping mcp.json update."
fi

# One summary for both setup scripts (scripts/setup_summary.py, spec R7).
echo ""
SETUP_EXIT=0
docker run --rm --entrypoint python "$IMAGE_TAG" scripts/setup_summary.py \
    --image "$IMAGE_TAG" \
    --data-volume "$DATA_VOLUME" \
    --projects-root "$PROJECTS_ROOT" \
    --server-name "$SERVER_NAME" \
    --mcp-json "$MCP_JSON" \
    --mcp-status "$MCP_STATUS" "${FAILED_ARGS[@]}" || SETUP_EXIT=$?
echo ""
exit "$SETUP_EXIT"
