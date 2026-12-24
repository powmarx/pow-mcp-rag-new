"""Spec docker-deploy-hardening, task 7.5: docker-compose.yml and the Dockerfile.

The static tests read the files and need no daemon: one declared data volume
mounted at /app/data by every service, a default for every variable, every
service running the installed rag-mcp command, the project installed as a
wheel after the models, and no leftover pip uninstall step. The
``docker`` tests ask ``docker compose`` itself and are skipped without a
daemon (tests/conftest.py).
"""

import json
import os
import re
import subprocess
from pathlib import Path

import pytest
import yaml

_REPO = Path(__file__).parent.parent.parent
SERVICES = ("indexer", "server", "server-http")
DATA_TARGET = "/app/data"


def _compose() -> dict:
    return yaml.safe_load((_REPO / "docker-compose.yml").read_text(encoding="utf-8"))


def _data_volume(service: dict) -> str:
    (source,) = [v.split(":")[0] for v in service["volumes"] if v.split(":")[1] == DATA_TARGET]
    return source


def test_every_service_mounts_the_one_declared_data_volume():
    """R6.1, R6.2, R6.4: the regression of commit 5e1c3bf (a leading hyphen in
    the volume name of the server service). The volume's Docker name comes
    from DATA_VOLUME, with the docker/defaults.env value as default."""
    compose = _compose()
    names = {service: _data_volume(compose["services"][service]) for service in SERVICES}
    assert len(set(names.values())) == 1, names
    (key,) = set(names.values())
    declared = (compose.get("volumes") or {}).get(key)
    assert declared is not None, f"{key} is not declared under volumes:"
    assert declared["name"] == "${DATA_VOLUME:-rag-mcp-data}"


def test_every_variable_has_an_inline_default():
    """R6.8: docker compose config must pass with an empty environment."""
    text = (_REPO / "docker-compose.yml").read_text(encoding="utf-8")
    without_comments = "\n".join(line.split("#", 1)[0] for line in text.splitlines())
    references = re.findall(r"\$\{([^}]*)\}", without_comments)
    assert references
    for ref in references:
        assert ":-" in ref, f"${{{ref}}} has no default"


@pytest.mark.parametrize(
    "service, command",
    [("indexer", ["rag-mcp", "index"]), ("server", ["rag-mcp", "serve"]), ("server-http", ["rag-mcp", "serve", "--http"])],
)
def test_the_compose_services_run_the_rag_mcp_command(service, command):
    """The server does not re-index at startup without --reindex, so no
    --no-reindex is needed."""
    assert _compose()["services"][service]["command"] == command


def test_the_dockerfile_cmd_runs_rag_mcp_serve():
    """R6.9: a plain ``docker run`` of the image starts the server the way
    compose does."""
    cmds = [line for line in (_REPO / "Dockerfile").read_text(encoding="utf-8").splitlines() if line.startswith("CMD ")]
    assert cmds == ['CMD ["rag-mcp", "serve"]']


def _stages() -> dict[str, list[str]]:
    """Dockerfile instructions per stage name (continuation lines joined)."""
    text = (_REPO / "Dockerfile").read_text(encoding="utf-8").replace("\\\n", " ")
    stages: dict[str, list[str]] = {}
    current = None
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("FROM "):
            current = line.split(" AS ")[-1]
            stages[current] = []
        elif current is not None:
            stages[current].append(line)
    return stages


def test_the_dependencies_and_models_come_before_the_code():
    """The deps stage holds the locked dependencies and the models, and has
    no project code: a code change keeps its layers."""
    stages = _stages()
    deps = stages["deps"]
    sync = deps.index("RUN uv sync --locked --no-install-project --no-cache")
    models = next(i for i, line in enumerate(deps) if "SentenceTransformer(" in line)
    assert sync < models
    assert "python /tmp/prune_hf_cache.py" in deps[models], "the extra weight copy goes in the same layer"
    assert not any(line.startswith("COPY src/") for line in deps)
    assert "RUN uv build --wheel --out-dir /wheels --no-cache" in stages["wheel"]


def test_the_runtime_copies_the_large_layers_before_the_wheel():
    """The models, then the dependencies, then the wheel: a code change
    rebuilds only the wheel layer and the ones after it. An editable install
    would point at /build, which the runtime stage lacks."""
    runtime = _stages()["runtime"]
    models = runtime.index("COPY --from=deps /opt/hf-cache /opt/hf-cache")
    venv = runtime.index("COPY --from=deps /opt/venv /opt/venv")
    wheel = next(i for i, line in enumerate(runtime) if "uv pip install --python /opt/venv/bin/python --no-deps" in line)
    assert models < venv < wheel
    assert "--mount=from=wheel,source=/wheels,target=/wheels" in runtime[wheel]
    assert not any(line.startswith("COPY src/") for line in runtime), "the code comes from /opt/venv"
    assert "COPY server.py indexer.py ./" in runtime, "mcp.json entries and docs run python server.py / indexer.py"


def test_the_models_are_build_arguments_and_name_the_seeded_config():
    """D1: --build-arg EMBED_MODEL / RERANK_MODEL choose the baked models, and
    the template that seeds a new volume names them."""
    stages = _stages()
    for stage in ("deps", "runtime"):
        assert "ARG EMBED_MODEL" in stages[stage] and "ARG RERANK_MODEL" in stages[stage], stage
    runtime = stages["runtime"]
    assert any(line.startswith("LABEL rag-mcp.embedding-model=") and "rag-mcp.reranker-model=" in line for line in runtime)
    seed = next(line for line in runtime if line.startswith("RUN sed -i"))
    assert "config/config.template.yaml" in seed and seed.count("grep -qx") == 2
    assert not any("EMBED_MODEL=" in line for line in runtime if line.startswith("ENV "))


def test_the_build_context_keeps_the_readme():
    """pyproject.toml names README.md as the readme, and *.md is ignored."""
    lines = (_REPO / ".dockerignore").read_text(encoding="utf-8").splitlines()
    assert lines.index("!README.md") > lines.index("*.md")


def test_no_pip_uninstall_step_and_no_test_package_installed():
    """R6.10: the image installs from uv.lock without dev extras, so there is
    nothing to uninstall."""
    dockerfile = (_REPO / "Dockerfile").read_text(encoding="utf-8")
    assert "pip uninstall" not in dockerfile
    pins = (_REPO / "requirements.txt").read_text(encoding="utf-8").splitlines()
    for package in ("pytest", "pytest-asyncio", "pytest-randomly", "hypothesis"):
        assert not any(line.startswith(f"{package}==") for line in pins), package


# ---------------------------------------------------------------------------
# Asked of docker compose itself
# ---------------------------------------------------------------------------


def _compose_cli(*args: str) -> subprocess.CompletedProcess:
    env = {k: v for k, v in os.environ.items() if k not in ("PROJECTS_DIR", "MCP_HTTP_PATH")}
    return subprocess.run(
        ["docker", "compose", *args], cwd=_REPO, env=env, capture_output=True,
        text=True, encoding="utf-8", errors="replace", timeout=120,
    )


@pytest.mark.docker
def test_real_validation():
    """R6.3, R6.8: docker compose accepts the file with an empty environment."""
    run = _compose_cli("config", "-q")
    assert run.returncode == 0, run.stderr


@pytest.mark.docker
def test_documented_reindex_command():
    """R6.5, R6.7: ``docker compose run --rm indexer`` (printed by
    setup-docker) names a service that runs the indexer on the data volume."""
    run = _compose_cli("config", "--format", "json")
    assert run.returncode == 0, run.stderr
    indexer = json.loads(run.stdout)["services"]["indexer"]
    assert indexer["command"] == ["rag-mcp", "index"]
    targets = {v["target"]: v for v in indexer["volumes"]}
    assert targets[DATA_TARGET]["type"] == "volume"
