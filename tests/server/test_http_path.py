"""
The HTTP transport settings of rag_mcp._server._http_settings: host, port
and path, and the warning for an address other machines can reach. The live
tests at the end need a container on port 8001 and are skipped without one.
"""

import json
import re
import socket
from pathlib import Path

import pytest

from rag_mcp import _server

SCRIPT_DIR = Path(__file__).parent.parent.parent
assert (SCRIPT_DIR / "pyproject.toml").exists(), (
    f"SCRIPT_DIR did not resolve to the repo root: {SCRIPT_DIR}"
)

_WARNING = "with no authentication"


@pytest.fixture
def http_env(monkeypatch):
    for name in ("MCP_HTTP_HOST", "MCP_HTTP_PORT", "MCP_HTTP_PATH", "RAG_RUNTIME"):
        monkeypatch.delenv(name, raising=False)
    return monkeypatch


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _settings(argv, capsys):
    result = _server._http_settings(argv)
    return result, capsys.readouterr().err


# =============================================================================
# Host
# =============================================================================


def test_default_host_is_loopback_without_a_warning(http_env, capsys):
    port = _free_port()
    (host, got_port, path), err = _settings(["--http", "--port", str(port)], capsys)
    assert (host, got_port, path) == ("127.0.0.1", port, "/mcp")
    assert f"[startup] HTTP transport on 127.0.0.1:{port}/mcp" in err
    assert _WARNING not in err


def test_mcp_http_host_is_used_without_the_flag(http_env, capsys):
    http_env.setenv("MCP_HTTP_HOST", "0.0.0.0")
    http_env.setenv("MCP_HTTP_PORT", "8123")
    (host, _, _), _ = _settings(["--http"], capsys)
    assert host == "0.0.0.0"


def test_the_host_flag_wins_over_the_variable(http_env, capsys):
    """The image sets MCP_HTTP_HOST=0.0.0.0 as a default that a flag overrides."""
    http_env.setenv("MCP_HTTP_HOST", "0.0.0.0")
    http_env.setenv("MCP_HTTP_PORT", "8123")
    (host, _, _), _ = _settings(["--http", "--host", "127.0.0.1"], capsys)
    assert host == "127.0.0.1"


def test_a_host_flag_without_a_value_keeps_the_default(http_env, capsys):
    http_env.setenv("MCP_HTTP_PORT", "8123")
    (host, _, _), _ = _settings(["--http", "--host"], capsys)
    assert host == "127.0.0.1"


def test_an_exposed_host_prints_the_warning(http_env, capsys):
    http_env.setenv("MCP_HTTP_PORT", "8123")
    _, err = _settings(["--http", "--host", "0.0.0.0"], capsys)
    assert (
        "[warning] The HTTP transport listens on 0.0.0.0:8123 with no authentication: any "
        "machine that can reach this port can call every tool, including clear_project_index. "
        "Use --host 127.0.0.1 unless the network is trusted."
    ) in err


@pytest.mark.parametrize("host", ["127.0.0.1", "localhost", "::1"])
def test_loopback_hosts_print_no_warning(http_env, capsys, host):
    http_env.setenv("MCP_HTTP_PORT", "8123")
    _, err = _settings(["--http", "--host", host], capsys)
    assert _WARNING not in err


def test_no_warning_in_the_docker_image(http_env, capsys):
    """In the image, docker run -p decides who can connect."""
    http_env.setenv("RAG_RUNTIME", "docker")
    http_env.setenv("MCP_HTTP_HOST", "0.0.0.0")
    http_env.setenv("MCP_HTTP_PORT", "8000")
    (host, _, _), err = _settings(["--http"], capsys)
    assert host == "0.0.0.0"
    assert _WARNING not in err


# =============================================================================
# Port
# =============================================================================


def test_mcp_http_port_is_used_as_given(http_env, capsys):
    http_env.setenv("MCP_HTTP_PORT", "8123")
    (_, port, _), err = _settings(["--http", "--port", "9000"], capsys)
    assert port == 8123
    assert "[startup] HTTP transport on 127.0.0.1:8123/mcp (MCP_HTTP_PORT)" in err


def test_a_busy_port_moves_to_the_next_free_one(http_env, capsys):
    busy = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        busy.bind(("127.0.0.1", 0))
        busy.listen()
        requested = busy.getsockname()[1]
        (_, port, _), err = _settings(["--http", "--port", str(requested)], capsys)
    finally:
        busy.close()
    assert port != requested
    assert requested < port < requested + 10
    assert f"Port {requested} in use" in err


def test_no_free_port_is_an_error(http_env, monkeypatch):
    class AlwaysBusy(socket.socket):
        def bind(self, address):
            raise OSError("in use")

    monkeypatch.setattr(socket, "socket", AlwaysBusy)
    with pytest.raises(OSError, match=r"No free port found in range 8000.8009"):
        _server._http_settings(["--http"])


# =============================================================================
# Path
# =============================================================================


@pytest.mark.parametrize("value", ["/rag-mcp", "/api/v1/mcp"])
def test_mcp_http_path_sets_the_path(http_env, capsys, value):
    http_env.setenv("MCP_HTTP_PATH", value)
    http_env.setenv("MCP_HTTP_PORT", "8123")
    (_, _, path), err = _settings(["--http"], capsys)
    assert path == value
    assert f"127.0.0.1:8123{value} (MCP_HTTP_PORT)" in err


def test_an_empty_mcp_http_path_is_used_as_given(http_env, capsys):
    http_env.setenv("MCP_HTTP_PATH", "")
    http_env.setenv("MCP_HTTP_PORT", "8123")
    (_, _, path), _ = _settings(["--http"], capsys)
    assert path == ""


# =============================================================================
# Docker: the published port is on 127.0.0.1 by default
# =============================================================================


def test_compose_publishes_the_http_port_on_loopback():
    text = (SCRIPT_DIR / "docker-compose.yml").read_text(encoding="utf-8")
    assert '- "${MCP_HTTP_LISTEN:-127.0.0.1}:8000:8000"' in text
    assert not re.search(r'^\s*- "8000:8000"', text, re.MULTILINE)


def test_start_http_publishes_on_the_listen_address():
    text = (SCRIPT_DIR / "start-http.ps1").read_text(encoding="utf-8")
    assert '[string]$Listen    = "127.0.0.1"' in text
    assert '$portMap = "${Listen}:${port}:8000"' in text


def test_the_image_listens_on_every_interface():
    text = (SCRIPT_DIR / "Dockerfile").read_text(encoding="utf-8")
    assert "ENV MCP_HTTP_HOST=0.0.0.0" in text


# =============================================================================
# 6 & 7. Live HTTP tests against running container
# =============================================================================

LIVE_BASE_URL = "http://localhost:8001"
LIVE_DEFAULT_PATH = "/mcp"


def _mcp_initialize(base_url: str, path: str) -> tuple[int, dict, str]:
    """Send MCP initialize and return (status_code, response_body, session_id)."""
    import urllib.request
    import urllib.error

    url = f"{base_url}{path}"
    payload = json.dumps({
        "jsonrpc": "2.0", "id": 1, "method": "initialize",
        "params": {
            "protocolVersion": "2024-11-05",
            "capabilities": {},
            "clientInfo": {"name": "pytest", "version": "1.0"},
        },
    }).encode()

    req = urllib.request.Request(
        url, data=payload,
        headers={"Content-Type": "application/json", "Accept": "application/json, text/event-stream"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            body = resp.read().decode()
            session_id = resp.headers.get("mcp-session-id", "")
            return resp.status, body, session_id
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode(), ""
    except Exception as e:
        pytest.skip(f"Container not reachable at {url}: {e}")


def test_live_default_path_responds():
    """Running container on port 8001 should respond at /mcp (default path)."""
    status, body, session_id = _mcp_initialize(LIVE_BASE_URL, LIVE_DEFAULT_PATH)
    assert status == 200, f"Expected 200, got {status}. Body: {body[:200]}"
    assert "protocolVersion" in body, "Missing protocolVersion in response"
    assert "rag-mcp" in body, "Server name not in response"
    assert session_id, "No session ID returned"
    print(f"  PASS: {LIVE_BASE_URL}{LIVE_DEFAULT_PATH} → 200, session={session_id[:8]}...")


def test_live_wrong_path_returns_404():
    """A non-existent path should return 404."""
    status, body, _ = _mcp_initialize(LIVE_BASE_URL, "/nonexistent-path")
    assert status == 404, f"Expected 404 for wrong path, got {status}"
    print(f"  PASS: /nonexistent-path → 404 as expected")


def test_live_server_name_is_rag_mcp():
    """Server info in initialize response should have name rag-mcp."""
    status, body, _ = _mcp_initialize(LIVE_BASE_URL, LIVE_DEFAULT_PATH)
    assert status == 200
    # Extract SSE data line
    data_line = next((l for l in body.splitlines() if l.startswith("data:")), None)
    assert data_line, "No data line in SSE response"
    parsed = json.loads(data_line.replace("data:", "").strip())
    server_name = parsed["result"]["serverInfo"]["name"]
    assert server_name == "rag-mcp", f"Expected rag-mcp, got {server_name}"
    print(f"  PASS: serverInfo.name = '{server_name}'")
