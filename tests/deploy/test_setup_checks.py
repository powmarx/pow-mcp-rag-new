"""Checks inside the setup scripts:

* setup.bat and setup.sh stop on a Python older than 3.12, with one shared
  check line (no ``%``: cmd would expand it in a .bat file)
* their last step runs ``server.py --list-tools`` (the old pytest smoke test
  pointed at a moved file and needed pytest, which requirements.txt lacks)
* the indexing step of setup-docker.* passes RAG_INDEX_COMMAND in the form of
  rag_mcp.commands.docker_index_command
"""

import re
import subprocess
import sys
from pathlib import Path

import pytest

from rag_mcp.commands import docker_index_command

_REPO = Path(__file__).resolve().parent.parent.parent


def _text(name: str) -> str:
    return (_REPO / name).read_text(encoding="utf-8")


def _version_check(name: str) -> str:
    match = re.search(r'"\$?\{?%?PYTHON%?\}?" -c "(import sys;[^"]*)"', _text(name))
    assert match, name
    return match.group(1)


# ---------------------------------------------------------------------------
# Python version
# ---------------------------------------------------------------------------


def test_both_setups_share_one_version_check_without_percent_signs():
    bat, sh = _version_check("setup.bat"), _version_check("setup.sh")
    assert bat == sh
    assert "%" not in bat
    assert "(3, 12)" in bat


@pytest.mark.parametrize("name", ["setup.bat", "setup.sh"])
def test_the_version_check_runs_before_the_venv(name):
    text = _text(name)
    assert text.index('-c "import sys;') < text.index("-m venv")
    assert "ERROR: Python 3.12 or later is required (checked: " in text


def test_the_version_check_passes_on_this_python():
    assert sys.version_info >= (3, 12)
    run = subprocess.run([sys.executable, "-c", _version_check("setup.sh")], capture_output=True, text=True)
    assert run.returncode == 0
    assert run.stdout == ""


def test_setup_sh_reports_the_failure_before_set_e_stops_it():
    assert 'if ! "$PYTHON" -c "import sys;' in _text("setup.sh")


def test_setup_bat_reports_the_failure_outside_a_block():
    """%PYTHON% can hold parentheses (C:\\Program Files (x86)), which end a
    parenthesized if block: the error line is reached with goto."""
    text = _text("setup.bat")
    assert "if not errorlevel 1 goto python_ok" in text
    assert "\n:python_ok\n" in text


# ---------------------------------------------------------------------------
# The last step
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("name", ["setup.bat", "setup.sh"])
def test_the_last_step_lists_the_tools(name):
    text = _text(name)
    assert "test_mcp_connection" not in text
    assert "pytest" not in text
    assert "server.py\" --list-tools" in text
    assert "[OK] The server starts: it loads the config, opens the index and lists its tools." in text
    assert "[WARN] The server did not start. The error is above." in text


@pytest.mark.parametrize("name", ["setup.bat", "setup.sh"])
def test_the_setups_write_no_kiro_hook(name):
    """The Re-index RAG hook was in the Kiro 0.x format, inside the checkout,
    with a 300 s timeout shorter than a full index: the setups no longer
    write it."""
    text = _text(name)
    for needle in ("kiro.hook", ".kiro/hooks", ".kiro\\hooks", "Re-index RAG"):
        assert needle not in text, needle
    assert "skipping MCP config." in text


# ---------------------------------------------------------------------------
# RAG_INDEX_COMMAND of the Docker indexing step
# ---------------------------------------------------------------------------

_NAMES = {"PROJECTS_FWD": "D:/A&B (old)", "PROJECTS_ROOT": "D:/A&B (old)", "DATA_VOLUME": "my-data", "IMAGE_TAG": "my-image:1"}


def _expected() -> str:
    return docker_index_command("my-image:1", "my-data", "D:/A&B (old)")


def test_setup_docker_bat_passes_the_index_command():
    text = _text("setup-docker.bat")
    value = re.search(r'set "INDEX_COMMAND=(.*)"\r?\n', text).group(1)
    value = value.replace('\\"', '"')
    value = re.sub(r"!(\w+)!", lambda m: _NAMES[m.group(1)], value)
    assert value == _expected()
    block = text[text.index('set "INDEX_COMMAND='):]
    # read_text turns CRLF into \n.
    assert block.index('-e "RAG_INDEX_COMMAND=!INDEX_COMMAND!"') < block.index("rag-mcp index\n")


def test_setup_docker_sh_passes_the_index_command():
    text = _text("setup-docker.sh")
    value = re.search(r'-e "RAG_INDEX_COMMAND=(.*)" \\\n', text).group(1)
    value = value.replace('\\"', '"')
    value = re.sub(r"\$(\w+)", lambda m: _NAMES[m.group(1)], value)
    assert value == _expected()
