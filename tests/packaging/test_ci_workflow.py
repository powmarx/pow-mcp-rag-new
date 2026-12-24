"""The CI workflow runs with the uv.lock versions or the newest versions
allowed by pyproject.toml: chosen by the release (workflow_call) and by a
run by hand (workflow_dispatch). Nothing else reads ci.yml before GitHub.
"""

from pathlib import Path

import yaml

_CI = Path(__file__).resolve().parent.parent.parent / ".github" / "workflows" / "ci.yml"


def _ci() -> dict:
    data = yaml.safe_load(_CI.read_text(encoding="utf-8"))
    # YAML 1.1 reads the key "on" as the boolean True.
    data["on"] = data.get("on", data.get(True))
    return data


def test_a_run_by_hand_chooses_locked_or_latest():
    deps = _ci()["on"]["workflow_dispatch"]["inputs"]["deps"]
    assert deps["type"] == "choice"
    assert deps["options"] == ["locked", "latest"]
    assert deps["default"] == "locked"


def test_the_release_still_passes_deps():
    deps = _ci()["on"]["workflow_call"]["inputs"]["deps"]
    assert deps["type"] == "string" and deps["default"] == "locked"


def test_a_push_runs_the_locked_versions():
    data = _ci()
    assert data["on"]["push"]["branches"] == ["**"]
    assert data["jobs"]["test"]["env"]["DEPS"] == "${{ inputs.deps || 'locked' }}"


def test_both_modes_have_an_install_step():
    conditions = [s.get("if") for s in _ci()["jobs"]["test"]["steps"]]
    assert "env.DEPS == 'locked'" in conditions
    assert "env.DEPS == 'latest'" in conditions
