"""Spec docker-deploy-hardening, task 8.3: the summary printed by the setup
scripts (scripts/setup_summary.py), one test per behaviour of Requirement 7."""

import re
import subprocess
import sys
from pathlib import Path

import pytest

_REPO = Path(__file__).parent.parent.parent
sys.path.insert(0, str(_REPO))

from scripts import setup_summary

BASE = dict(
    image="rag-mcp:latest",
    data_volume="rag-mcp-data",
    projects_root="D:/GitHub",
    server_name="rag-mcp",
    mcp_json="C:\\Users\\me\\.kiro\\settings\\mcp.json",
    mcp_status="written",
)
REINDEX = 'docker run --rm -v "D:/GitHub:/projects:ro" -v rag-mcp-data:/app/data rag-mcp:latest python indexer.py'


def _lines(**overrides):
    return setup_summary.render(**{**BASE, **overrides})


def _item(lines, label):
    (line,) = [line for line in lines if line.startswith(f"{label}:")]
    return line[len(label) + 1:].strip()


def test_a_complete_run():
    assert _lines() == [
        "=== Docker setup complete ===",
        "Image:         rag-mcp:latest",
        "Data volume:   rag-mcp-data",
        "Config:        /app/data/config.yaml in volume rag-mcp-data (RAG_CONFIG_PATH)",
        "Templates:     the config files in this repository only seed a new data volume. "
        "Editing them does not change rag-mcp-data.",
        "Projects root: D:/GitHub (mounted read-only at /projects)",
        "MCP server:    rag-mcp, written to C:\\Users\\me\\.kiro\\settings\\mcp.json",
        f"Reindex:       {REINDEX}",
        f"Reset reindex: {REINDEX} --reset",
        "Next step:     restart Kiro, then ask it about your projects.",
    ]


def test_r7_1_the_config_is_the_in_volume_path_never_a_checkout_path():
    config = _item(_lines(), "Config")
    assert config.startswith("/app/data/config.yaml in volume rag-mcp-data")
    assert "config/config.yaml" not in config.replace("/app/data/config.yaml", "")


def test_r7_2_r7_3_r7_6_a_non_default_image_targets_its_own_volume():
    lines = _lines(image="my-rag:latest", data_volume="my-rag-data", projects_root="E:\\src")
    reindex = _item(lines, "Reindex")
    assert reindex == 'docker run --rm -v "E:/src:/projects:ro" -v my-rag-data:/app/data my-rag:latest python indexer.py'
    assert "rag-mcp-data" not in "\n".join(lines) and "rag-mcp:latest" not in "\n".join(lines)


def test_r7_2_no_placeholder_or_variable_is_left():
    text = "\n".join(_lines())
    assert not re.search(r"\$\{?\w+|%\w+%|<[a-z ]+>", text)


def test_r7_4_the_reset_command_is_the_reindex_command_with_reset():
    lines = _lines()
    assert _item(lines, "Reset reindex") == _item(lines, "Reindex") + " --reset"


def test_r7_5_the_templates_line_says_editing_them_has_no_effect():
    assert _item(_lines(), "Templates") == (
        "the config files in this repository only seed a new data volume. Editing them does not change rag-mcp-data."
    )


@pytest.mark.parametrize(
    "failed, mcp_status, expected",
    [
        (["indexing"], "written", ["indexing (python indexer.py exited with an error)"]),
        (["discovery", "discovery"], "written", ["project discovery (python scripts/setup_discover.py exited with an error)"]),
        (["discovery", "indexing"], "failed", [
            "project discovery (python scripts/setup_discover.py exited with an error)",
            "indexing (python indexer.py exited with an error)",
            "mcp.json update (python scripts/setup_mcp_config.py exited with an error)",
        ]),
    ],
)
def test_r7_7_every_failed_step_is_named_and_the_deployment_is_incomplete(failed, mcp_status, expected):
    lines = _lines(failed=failed, mcp_status=mcp_status)
    assert lines[0] == "=== Docker setup incomplete ==="
    assert [line[len("Failed step:"):].strip() for line in lines if line.startswith("Failed step:")] == [
        f"{step}. Review its output above." for step in expected
    ]
    assert _item(lines, "Next step") == "fix the failed steps, then run setup-docker again. The deployment is incomplete."


def test_kiro_not_found_is_not_a_failure():
    lines = _lines(mcp_status="skipped")
    assert lines[0] == "=== Docker setup complete ==="
    assert _item(lines, "MCP server") == "not configured, because Kiro was not found (~/.kiro does not exist)"
    assert _item(lines, "Next step") == "add the rag-mcp server to your MCP client."


def test_r7_8_one_line_per_item_each_with_a_value():
    for lines in (_lines(), _lines(failed=["indexing"], mcp_status="failed"), _lines(mcp_status="skipped")):
        labels = [line.split(":", 1)[0] for line in lines[1:] if not line.startswith("Failed step:")]
        assert len(labels) == len(set(labels)), labels
        for line in lines[1:]:
            assert line.split(":", 1)[1].strip(), line


@pytest.mark.parametrize("field", ["image", "data_volume", "projects_root", "server_name", "mcp_json"])
def test_r7_8_an_empty_value_is_refused(field):
    with pytest.raises(ValueError, match="is empty"):
        _lines(**{field: " "})


def test_the_command_line_prints_the_summary_and_exits_1_when_incomplete():
    args = [sys.executable, str(_REPO / "scripts/setup_summary.py"), "--image", "rag-mcp:latest",
            "--data-volume", "rag-mcp-data", "--projects-root", "D:/GitHub", "--server-name", "rag-mcp",
            "--mcp-json", "C:/u/.kiro/settings/mcp.json", "--mcp-status", "written"]
    ok = subprocess.run(args, capture_output=True, text=True)
    assert ok.returncode == 0 and ok.stdout.startswith("=== Docker setup complete ===")
    bad = subprocess.run(args + ["--failed", "indexing"], capture_output=True, text=True)
    assert bad.returncode == 1 and "Failed step:   indexing" in bad.stdout
