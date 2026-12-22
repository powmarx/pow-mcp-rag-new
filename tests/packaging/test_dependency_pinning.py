"""Spec docker-deploy-hardening, task 17.3: the pinned inference stack.

The daemon-free tests read pyproject.toml, uv.lock and requirements.txt and
run ``scripts/check_lock.py`` against the repository and against broken
copies of it. The image test needs a Docker daemon and an image built from
this Dockerfile, and is skipped with the reason otherwise.
"""

import os
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest
from packaging.requirements import Requirement
from packaging.version import Version

_REPO = Path(__file__).parent.parent.parent
sys.path.insert(0, str(_REPO))

from scripts import check_lock  # noqa: E402

needs_uv = pytest.mark.skipif(shutil.which("uv") is None, reason="uv is not on PATH")


def _pyproject() -> dict:
    return tomllib.loads((_REPO / "pyproject.toml").read_text(encoding="utf-8"))


def _lock() -> dict:
    return tomllib.loads((_REPO / "uv.lock").read_text(encoding="utf-8"))


def _dependencies() -> dict[str, Requirement]:
    return {Requirement(r).name: Requirement(r) for r in _pyproject()["project"]["dependencies"]}


def _locked_version(name: str) -> Version:
    versions = check_lock._locked(_lock())[name]
    return Version(versions[0].split("+")[0])


@needs_uv
def test_the_repository_passes_the_lock_check(capsys):
    assert check_lock.main(["--root", str(_REPO)]) == 0, capsys.readouterr().out


@pytest.mark.parametrize("name", ["sentence-transformers", "transformers", "torch"])
def test_inference_stack_is_declared_with_bounds_around_the_locked_version(name):
    """R14.1 and R14.11: lower bound at or below the pin, upper bound no
    higher than the next major version above it."""
    req = _dependencies()[name]
    locked = _locked_version(name)
    lower = [Version(s.version) for s in req.specifier if s.operator == ">="]
    upper = [Version(s.version) for s in req.specifier if s.operator == "<"]
    assert lower and lower[0] <= locked
    assert upper and upper[0] <= Version(f"{locked.major + 1}")


def test_sentence_transformers_floor_is_the_version_checked_for_prompt_handling():
    """R14.12: 5.6.1 is the oldest version checked for encode(prompt="")."""
    req = _dependencies()["sentence-transformers"]
    assert any(s.operator == ">=" and Version(s.version) >= Version("5.6.1") for s in req.specifier)


def test_the_lock_holds_no_cuda_package_and_torch_comes_from_the_cpu_index():
    assert check_lock.check_no_cuda(_lock()) == []
    torch = [p for p in _lock()["package"] if p["name"] == "torch"]
    assert torch and all("download.pytorch.org/whl/cpu" in p["source"]["registry"] for p in torch)


def test_every_locked_package_has_an_exact_version():
    for package in _lock()["package"]:
        if package["name"] == "pow-rag-mcp":
            continue
        Version(package["version"])  # raises for anything but one exact version


def test_requirements_txt_holds_exact_pins_and_declares_no_range():
    """R14.7: pyproject.toml is the only file with ranges."""
    lines = (_REPO / "requirements.txt").read_text(encoding="utf-8").splitlines()
    entries = [line.split(";")[0].strip() for line in lines if line.strip() and not line.lstrip().startswith("#")]
    assert entries and all("==" in entry for entry in entries)


def test_uv_lock_is_the_only_lock_file():
    assert check_lock.check_single_lock(_REPO) == []


# ---------------------------------------------------------------------------
# The check reports what is wrong (R14.9, R14.13, R14.14)
# ---------------------------------------------------------------------------


def _copy(tmp_path: Path) -> Path:
    for name in ("pyproject.toml", "uv.lock", "requirements.txt"):
        shutil.copy(_REPO / name, tmp_path / name)
    return tmp_path


def test_a_violated_constraint_names_the_package_the_pin_and_the_constraint(tmp_path, capsys):
    root = _copy(tmp_path)
    text = (root / "pyproject.toml").read_text(encoding="utf-8")
    (root / "pyproject.toml").write_text(text.replace('"rich>=13.0.0"', '"rich>=99.0"'), encoding="utf-8")
    pyproject = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
    rich = check_lock._locked(_lock())["rich"][0]
    assert check_lock.check_constraints(pyproject, _lock()) == [
        f"uv.lock: rich is pinned at {rich}, which does not satisfy '>=99.0' in pyproject.toml "
        "([project].dependencies)."
    ]


def test_a_cuda_package_in_the_lock_is_reported():
    lock = {"package": [{"name": "nvidia-cublas-cu13", "version": "13.0.0"}]}
    assert check_lock.check_no_cuda(lock) == [
        "uv.lock: contains the CUDA package nvidia-cublas-cu13 13.0.0. torch must be locked from "
        "the PyTorch CPU index ([tool.uv.sources] in pyproject.toml)."
    ]


@needs_uv
def test_a_hand_edited_requirements_txt_is_reported(tmp_path):
    root = _copy(tmp_path)
    path = root / "requirements.txt"
    path.write_text(path.read_text(encoding="utf-8") + "extra-package>=1.0\n", encoding="utf-8")
    problems = check_lock.check_requirements(root)
    assert any("is not an exact pin: extra-package>=1.0" in p for p in problems)
    assert any(p.startswith("requirements.txt differs from a fresh export of uv.lock.") for p in problems)


def test_a_missing_lock_fails(tmp_path, capsys):
    (tmp_path / "pyproject.toml").write_text("[project]\nname = 'x'\n", encoding="utf-8")
    assert check_lock.main(["--root", str(tmp_path)]) == 1
    assert capsys.readouterr().out == "uv.lock is missing. Generate it with: uv lock\n"


# ---------------------------------------------------------------------------
# The built image (R14.10), needs a Docker daemon
# ---------------------------------------------------------------------------

_IMAGE = os.environ.get("RAG_MCP_IMAGE", "rag-mcp-new-pip:latest")


def _docker(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["docker", *args], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=300)


@pytest.mark.docker
def test_no_cuda_packages_in_image():
    if shutil.which("docker") is None or _docker("version", "--format", "{{.Server.Version}}").returncode != 0:
        pytest.skip("no Docker daemon is reachable")
    if _docker("image", "inspect", _IMAGE).returncode != 0:
        pytest.skip(f"the image {_IMAGE} is not built (set RAG_MCP_IMAGE to test another one)")
    script = (
        "import importlib.metadata as m, torch;"
        "names=sorted(d.metadata['Name'].lower() for d in m.distributions());"
        "print([n for n in names if n.startswith(('nvidia','cuda','triton'))]);"
        "print(torch.__version__, torch.version.cuda)"
    )
    run = _docker("run", "--rm", "--entrypoint", "python", _IMAGE, "-c", script)
    assert run.returncode == 0, run.stderr
    cuda_packages, torch_line = run.stdout.strip().splitlines()[-2:]
    assert cuda_packages == "[]"
    assert torch_line.endswith(" None") and "+cpu" in torch_line
