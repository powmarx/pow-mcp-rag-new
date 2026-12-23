"""Deployment names come from docker/defaults.env (spec docker-deploy-hardening,
Requirement 15, the part pulled into Phase 1 with task 8).

The setup scripts read the file and take flags to override it, and
docker-compose.yml and scripts/setup_mcp_config.py default to the same
values, so every printed command targets the image and volume the run used.
"""

import re
import sys
from pathlib import Path

import pytest
import yaml

_REPO = Path(__file__).parent.parent.parent
sys.path.insert(0, str(_REPO))

KEYS = ("IMAGE_NAME", "IMAGE_TAG", "DATA_VOLUME", "MCP_SERVER_NAME", "DIST_NAME", "COMMAND_NAME")
DOCKER_KEYS = KEYS[:4]
# The image and volume names before docker/defaults.env. The uvx package name
# (rag-mcp-new-pip-mcp) is another name and is not covered here.
RETIRED = ("rag-mcp-new-pip:", "rag-mcp-new-pip-data", "rag-mcp-new-pip-http")
NAME_RE = re.compile(r"[a-z0-9][a-z0-9._-]{0,62}")  # R15.1


def contract() -> dict[str, str]:
    values = {}
    for number, line in enumerate((_REPO / "docker/defaults.env").read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip() or line.startswith("#"):
            continue
        key, sep, value = line.partition("=")
        assert sep and key == key.strip() and value == value.strip(), f"line {number} is not KEY=VALUE: {line!r}"
        assert not value.startswith(("'", '"')) and "#" not in value and "$" not in value, line
        values[key] = value
    return values


def test_the_contract_is_flat_and_every_name_is_valid():
    values = contract()
    assert tuple(values) == KEYS
    for key, value in values.items():
        assert NAME_RE.fullmatch(value), f"{key}={value!r}"


def test_the_contract_file_is_lf():
    assert b"\r" not in (_REPO / "docker/defaults.env").read_bytes()


def test_compose_defaults_are_the_contract_values():
    values = contract()
    compose = yaml.safe_load((_REPO / "docker-compose.yml").read_text(encoding="utf-8"))
    image = f"${{IMAGE_NAME:-{values['IMAGE_NAME']}}}:${{IMAGE_TAG:-{values['IMAGE_TAG']}}}"
    for name, service in compose["services"].items():
        assert service["image"] == image, name
    assert compose["volumes"]["data"]["name"] == f"${{DATA_VOLUME:-{values['DATA_VOLUME']}}}"


def test_setup_mcp_config_defaults_are_the_contract_values():
    values = contract()
    source = (_REPO / "scripts/setup_mcp_config.py").read_text(encoding="utf-8")
    assert f'parser.add_argument("--image", default="{values["IMAGE_NAME"]}:{values["IMAGE_TAG"]}")' in source
    assert f'parser.add_argument("--data-volume", default="{values["DATA_VOLUME"]}")' in source


@pytest.mark.parametrize("script", ["setup-docker.bat", "setup-docker.sh"])
def test_both_setup_scripts_read_the_contract_and_take_the_overrides(script):
    text = (_REPO / script).read_text(encoding="utf-8")
    sep = "\\" if script.endswith(".bat") else "/"
    assert f"docker{sep}defaults.env" in text
    for flag in ("--image", "--data-volume", "--server-name", "--src", "--no-cache"):
        assert flag in text, flag
    for key in DOCKER_KEYS:
        assert f"DEF_{key}" in text, key


@pytest.mark.parametrize(
    "path",
    [
        "setup-docker.bat", "setup-docker.sh", "docker-compose.yml", "Dockerfile", "start-http.ps1",
        "scripts/setup_mcp_config.py", "scripts/diagnose-chromadb.ps1", "scripts/diagnose_chromadb.py",
        "README.md", "doc/DOCKER_GUIDE.md", "doc/TROUBLESHOOTING.md",
    ],
)
def test_no_retired_name_is_left(path):
    text = (_REPO / path).read_text(encoding="utf-8")
    for name in RETIRED:
        assert name not in text, f"{path} still names {name}"


@pytest.mark.parametrize("script", ["setup-docker.bat", "setup-docker.sh"])
def test_both_setup_scripts_print_the_shared_summary(script):
    text = (_REPO / script).read_text(encoding="utf-8")
    assert "--entrypoint python" in text and "scripts/setup_summary.py" in text
    assert "docker compose run --rm indexer" not in text, "the reindex command comes from the summary"
    assert "config/config.yaml" not in text and "config\\config.yaml" not in text


@pytest.mark.parametrize("script, relative", [("start-http.ps1", "docker\\defaults.env"), ("scripts/diagnose-chromadb.ps1", "..\\docker\\defaults.env")])
def test_the_powershell_helpers_take_their_defaults_from_the_contract(script, relative):
    text = (_REPO / script).read_text(encoding="utf-8")
    assert f'Read-DeploymentDefaults (Join-Path $PSScriptRoot "{relative}")' in text
    assert "$defaults['DATA_VOLUME']" in text and "$defaults['IMAGE_NAME']" in text

