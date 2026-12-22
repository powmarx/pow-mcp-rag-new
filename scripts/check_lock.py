"""Check that uv.lock, pyproject.toml and requirements.txt agree.

Spec docker-deploy-hardening, Requirement 14 (tasks 17.3 and 17.4). Run it
after ``uv lock --check``, which only says that the lock is stale:

* every constraint of ``[project].dependencies`` and
  ``[project].optional-dependencies`` is satisfied by the version the lock
  pins (R14.7, R14.9, R14.13)
* the lock holds no CUDA package, so torch is locked from the CPU index (R14.10)
* ``requirements.txt`` holds exact pins only and equals a fresh
  ``uv export`` of the lock (R14.14)
* ``uv.lock`` is the only lock file (R14.5)

Usage: python scripts/check_lock.py [--root DIR]
Exit status 0 when everything agrees, 1 otherwise, with one line per problem.
"""

from __future__ import annotations

import argparse
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path

from packaging.requirements import Requirement
from packaging.utils import canonicalize_name
from packaging.version import Version

EXPORT_COMMAND = ["uv", "export", "--frozen", "--no-hashes", "--no-emit-project"]
EXPORT_HINT = "uv export --frozen --no-hashes --no-emit-project -o requirements.txt"
CUDA_PREFIXES = ("nvidia-", "cuda-")
OTHER_LOCK_FILES = ("poetry.lock", "Pipfile.lock", "pdm.lock", "requirements.lock")


def _declared(pyproject: dict) -> list[tuple[Requirement, str]]:
    project = pyproject.get("project", {})
    out = [(Requirement(r), "[project].dependencies") for r in project.get("dependencies", [])]
    for extra, reqs in project.get("optional-dependencies", {}).items():
        out += [(Requirement(r), f"[project].optional-dependencies.{extra}") for r in reqs]
    return out


def _locked(lock: dict) -> dict[str, list[str]]:
    versions: dict[str, list[str]] = {}
    for package in lock.get("package", []):
        name = canonicalize_name(package["name"])
        version = package.get("version")
        if version is not None:
            versions.setdefault(name, []).append(version)
    return versions


def check_constraints(pyproject: dict, lock: dict) -> list[str]:
    problems = []
    locked = _locked(lock)
    for req, where in _declared(pyproject):
        name = canonicalize_name(req.name)
        if name not in locked:
            problems.append(
                f"uv.lock: {req.name} is required by pyproject.toml ({where}) but has no entry "
                f"in the lock. Run: uv lock"
            )
            continue
        for version in locked[name]:
            if not req.specifier.contains(Version(version), prereleases=True):
                problems.append(
                    f"uv.lock: {req.name} is pinned at {version}, which does not satisfy "
                    f"'{req.specifier}' in pyproject.toml ({where})."
                )
    return problems


def check_no_cuda(lock: dict) -> list[str]:
    return [
        f"uv.lock: contains the CUDA package {name} {', '.join(versions)}. torch must be locked "
        f"from the PyTorch CPU index ([tool.uv.sources] in pyproject.toml)."
        for name, versions in sorted(_locked(lock).items())
        if name.startswith(CUDA_PREFIXES)
    ]


def check_requirements(root: Path) -> list[str]:
    path = root / "requirements.txt"
    if not path.exists():
        return [f"requirements.txt is missing. Generate it with: {EXPORT_HINT}"]
    text = path.read_text(encoding="utf-8").replace("\r\n", "\n")
    problems = []
    for number, line in enumerate(text.splitlines(), 1):
        entry = line.split("#", 1)[0].split(";", 1)[0].strip()
        if entry and "==" not in entry:
            problems.append(f"requirements.txt: line {number} is not an exact pin: {line.strip()}")
    if shutil.which("uv") is None:
        problems.append("uv is not on PATH, so requirements.txt cannot be compared with a fresh export.")
        return problems
    fresh = subprocess.run(
        EXPORT_COMMAND, cwd=root, capture_output=True, text=True, encoding="utf-8"
    )
    if fresh.returncode != 0:
        problems.append(f"uv export failed: {fresh.stderr.strip()}")
    elif _without_command_line(fresh.stdout) != _without_command_line(text):
        problems.append(
            f"requirements.txt differs from a fresh export of uv.lock. Regenerate it with: {EXPORT_HINT}"
        )
    return problems


def _without_command_line(text: str) -> str:
    """The export header repeats the command, with or without ``-o``."""
    lines = text.replace("\r\n", "\n").splitlines()
    return "\n".join(line for line in lines if not line.startswith("#    uv export"))


def check_single_lock(root: Path) -> list[str]:
    return [
        f"{name}: a second lock file. uv.lock is the only one."
        for name in OTHER_LOCK_FILES
        if (root / name).exists()
    ]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parent.parent)
    args = parser.parse_args(argv)
    root = args.root

    lock_path = root / "uv.lock"
    if not lock_path.exists():
        print("uv.lock is missing. Generate it with: uv lock")
        return 1
    pyproject = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
    lock = tomllib.loads(lock_path.read_text(encoding="utf-8"))

    problems = (
        check_constraints(pyproject, lock)
        + check_no_cuda(lock)
        + check_requirements(root)
        + check_single_lock(root)
    )
    for problem in problems:
        print(problem)
    if problems:
        return 1
    print(
        f"uv.lock check passed: {len(_declared(pyproject))} constraints checked against "
        f"{len(_locked(lock))} locked packages."
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
