"""The summary that setup-docker.bat and setup-docker.sh print at the end.

Spec docker-deploy-hardening, Requirement 7 (task 8.1). One implementation for
both scripts: they run it inside the image they just built, with the values
resolved for the run, so the printed config location and commands are the
ones that apply to this deployment.

Usage (inside the image):
  python scripts/setup_summary.py --image rag-mcp:latest --data-volume rag-mcp-data
      --projects-root D:/GitHub --server-name rag-mcp
      --mcp-json "C:/Users/me/.kiro/settings/mcp.json" --mcp-status written
      [--failed discovery --failed indexing]
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

# rag_mcp.commands has no dependencies: import it from this checkout, or from
# the installed package inside the image (where src/ is not copied).
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

CONFIG_PATH = "/app/data/config.yaml"  # RAG_CONFIG_PATH in the image

STEPS = {
    "discovery": "project discovery (python scripts/setup_discover.py exited with an error)",
    "indexing": "indexing (rag-mcp index exited with an error)",
    "mcp": "mcp.json update (python scripts/setup_mcp_config.py exited with an error)",
}
MCP_STATUSES = ("written", "skipped", "failed")


def index_command(image: str, data_volume: str, projects_root: str, reset: bool = False) -> str:
    """The reindex command for this deployment (R7.2, R7.4), the same one the
    server and indexer messages show (rag_mcp.commands)."""
    from rag_mcp.commands import docker_index_command

    command = docker_index_command(image, data_volume, projects_root)
    return command + " --reset" if reset else command


def render(
    image: str,
    data_volume: str,
    projects_root: str,
    server_name: str,
    mcp_json: str,
    mcp_status: str,
    failed: list[str] | tuple[str, ...] = (),
) -> list[str]:
    """The summary lines: one per item, each with a resolved value (R7.8)."""
    values = {
        "image": image, "data volume": data_volume, "projects root": projects_root,
        "server name": server_name, "mcp.json path": mcp_json,
    }
    for label, value in values.items():
        if not value or not value.strip():
            raise ValueError(f"the {label} is empty")
    if mcp_status not in MCP_STATUSES:
        raise ValueError(f"mcp status must be one of {MCP_STATUSES}, got {mcp_status!r}")
    unknown = [step for step in failed if step not in STEPS]
    if unknown:
        raise ValueError(f"unknown failed step: {', '.join(unknown)}")
    failed = list(dict.fromkeys(failed))  # once each, in order
    if mcp_status == "failed" and "mcp" not in failed:
        failed.append("mcp")

    lines = ["=== Docker setup incomplete ===" if failed else "=== Docker setup complete ==="]
    for step in failed:
        lines.append(f"Failed step:   {STEPS[step]}. Review its output above.")
    lines += [
        f"Image:         {image}",
        f"Data volume:   {data_volume}",
        f"Config:        {CONFIG_PATH} in volume {data_volume} (RAG_CONFIG_PATH)",
        f"Templates:     the config files in this repository only seed a new data volume. "
        f"Editing them does not change {data_volume}.",
        f"Projects root: {projects_root} (mounted read-only at /projects)",
    ]
    if mcp_status == "written":
        lines.append(f"MCP server:    {server_name}, written to {mcp_json}")
    elif mcp_status == "skipped":
        lines.append("MCP server:    not configured, because Kiro was not found (~/.kiro does not exist)")
    else:
        lines.append(f"MCP server:    {server_name} was not written to {mcp_json}")
    lines += [
        f"Reindex:       {index_command(image, data_volume, projects_root)}",
        f"Reset reindex: {index_command(image, data_volume, projects_root, reset=True)}",
    ]
    if failed:
        lines.append("Next step:     fix the failed steps, then run setup-docker again. The deployment is incomplete.")
    elif mcp_status == "written":
        lines.append("Next step:     restart Kiro, then ask it about your projects.")
    else:
        lines.append(f"Next step:     add the {server_name} server to your MCP client.")
    return lines


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--image", required=True)
    parser.add_argument("--data-volume", required=True)
    parser.add_argument("--projects-root", required=True)
    parser.add_argument("--server-name", required=True)
    parser.add_argument("--mcp-json", required=True)
    parser.add_argument("--mcp-status", required=True, choices=MCP_STATUSES)
    parser.add_argument("--failed", action="append", default=[], choices=sorted(STEPS))
    args = parser.parse_args(argv)
    lines = render(
        args.image, args.data_volume, args.projects_root, args.server_name,
        args.mcp_json, args.mcp_status, args.failed,
    )
    print("\n".join(lines))
    return 1 if (args.failed or args.mcp_status == "failed") else 0


if __name__ == "__main__":
    sys.exit(main())
