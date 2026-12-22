"""Check that every location naming a model id names the recommended one.

Spec docker-deploy-hardening, Requirement 19 (task 11.4). The recommended
values live in ``src/rag_mcp/model_defaults.py``. A config.yaml must name its
models (nothing is filled in), so the locations that matter are the ones that
write or bake a model id:

* ``config/config.template.yaml`` and ``src/rag_mcp/data/config.template.yaml``
* the seed stub of ``src/rag_mcp/paths.py`` (used when no template is found)
* ``ENV EMBED_MODEL`` and ``ENV RERANK_MODEL`` in each ``Dockerfile`` stage

Usage: python scripts/check_model_defaults.py [--root DIR]
Exit status 0 when every location agrees, 1 otherwise, with one line per
disagreeing location naming its file and value.
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

import yaml

_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT / "src"))

DECLARED = "src/rag_mcp/model_defaults.py"
TEMPLATES = ("config/config.template.yaml", "src/rag_mcp/data/config.template.yaml")
_FROM_RE = re.compile(r"^\s*FROM\s+\S+(?:\s+AS\s+(\S+))?", re.IGNORECASE)
_ENV_RE = re.compile(r"\b(EMBED_MODEL|RERANK_MODEL)=(\S+)")


def _defaults() -> dict[str, str]:
    from rag_mcp.model_defaults import RECOMMENDED_EMBEDDING_MODEL, RECOMMENDED_RERANKER_MODEL

    return {"embedding": RECOMMENDED_EMBEDDING_MODEL, "reranker": RECOMMENDED_RERANKER_MODEL}


def _yaml_models(text: str) -> dict[str, object]:
    data = yaml.safe_load(text) or {}
    return {kind: (data.get(kind) or {}).get("model") for kind in ("embedding", "reranker")}


def locations(root: Path) -> list[tuple[str, str, dict[str, object]]]:
    """``(file, what, {"embedding": value, "reranker": value})`` per location."""
    found = []
    for template in TEMPLATES:
        found.append((template, "the config template", _yaml_models((root / template).read_text(encoding="utf-8"))))

    from rag_mcp.paths import seed_stub_text

    found.append(("src/rag_mcp/paths.py", "the seed stub", _yaml_models(seed_stub_text())))

    stage, values = None, {}
    stages: list[tuple[str, dict[str, object]]] = []
    for line in (root / "Dockerfile").read_text(encoding="utf-8").splitlines():
        start = _FROM_RE.match(line)
        if start:
            if stage is not None:
                stages.append((stage, values))
            stage, values = start.group(1) or f"stage {len(stages) + 1}", {}
            continue
        for name, value in _ENV_RE.findall(line):
            values["embedding" if name == "EMBED_MODEL" else "reranker"] = value.strip("\"'")
    if stage is not None:
        stages.append((stage, values))
    for name, stage_values in stages:
        found.append(("Dockerfile", f"the {name} stage ENV", {
            "embedding": stage_values.get("embedding"), "reranker": stage_values.get("reranker"),
        }))
    return found


def check(root: Path) -> list[str]:
    defaults = _defaults()
    problems = []
    for path, what, values in locations(root):
        for kind, default in defaults.items():
            value = values.get(kind)
            if value != default:
                shown = "no value" if value is None else repr(value)
                problems.append(
                    f"{path}: {what} names {kind} model {shown}, but the recommended id ({DECLARED}) "
                    f"is {default!r}."
                )
    return problems


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--root", type=Path, default=_ROOT)
    args = parser.parse_args(argv)
    problems = check(args.root)
    for problem in problems:
        print(problem)
    if problems:
        return 1
    print(f"Model ids agree in {len(locations(args.root))} locations.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
