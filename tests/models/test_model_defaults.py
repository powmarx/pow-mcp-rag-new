"""Spec docker-deploy-hardening, tasks 11.5 and 12.1 (validation part):
a config.yaml must name its models, and the recommended ids are declared once.

# Feature: docker-deploy-hardening, Property 5: Declared default agreement
"""

import shutil
import sys
from pathlib import Path

import pytest
import yaml

_REPO = Path(__file__).parent.parent.parent
sys.path.insert(0, str(_REPO / "src"))
sys.path.insert(0, str(_REPO))

from rag_mcp.config_loader import (
    ConfigLoader,
    ConfigValueError,
    EmbeddingConfig,
    RerankerConfig,
    reranker_not_configured_warning,
)
from rag_mcp.model_defaults import RECOMMENDED_EMBEDDING_MODEL, RECOMMENDED_RERANKER_MODEL
from rag_mcp.paths import seed_stub_text
from scripts import check_model_defaults


def test_every_location_names_the_recommended_ids(capsys):
    """Validates Requirements 19.1, 19.3 and 19.9."""
    assert check_model_defaults.main(["--root", str(_REPO)]) == 0, capsys.readouterr().out
    assert len(check_model_defaults.locations(_REPO)) == 4


def _copy(tmp_path: Path) -> Path:
    for rel in ("Dockerfile", *check_model_defaults.TEMPLATES):
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(_REPO / rel, tmp_path / rel)
    return tmp_path


def test_a_drifted_template_is_reported_with_its_file_and_value(tmp_path):
    root = _copy(tmp_path)
    path = root / "config/config.template.yaml"
    path.write_text(path.read_text(encoding="utf-8").replace(RECOMMENDED_EMBEDDING_MODEL, "BAAI/bge-small-en-v1.5"), encoding="utf-8")
    assert check_model_defaults.check(root) == [
        "config/config.template.yaml: the config template names embedding model 'BAAI/bge-small-en-v1.5', "
        f"but the recommended id (src/rag_mcp/model_defaults.py) is '{RECOMMENDED_EMBEDDING_MODEL}'."
    ]


def test_a_drifted_dockerfile_build_argument_is_reported(tmp_path):
    root = _copy(tmp_path)
    path = root / "Dockerfile"
    text = path.read_text(encoding="utf-8")
    old = f"ARG RERANK_MODEL={RECOMMENDED_RERANKER_MODEL}"
    assert text.count(old) == 1
    path.write_text(text.replace(old, "ARG RERANK_MODEL=other/reranker"), encoding="utf-8")
    (problem,) = check_model_defaults.check(root)
    assert problem.startswith("Dockerfile: the default build argument names reranker model 'other/reranker'")


def test_a_missing_dockerfile_build_argument_is_reported(tmp_path):
    root = _copy(tmp_path)
    path = root / "Dockerfile"
    text = path.read_text(encoding="utf-8")
    path.write_text(text.replace(f"ARG EMBED_MODEL={RECOMMENDED_EMBEDDING_MODEL}\n", ""), encoding="utf-8")
    (problem,) = check_model_defaults.check(root)
    assert problem.startswith("Dockerfile: the default build argument names embedding model no value")


def test_the_seed_stub_matches_the_bundled_template():
    """R19.3: both seeding paths name the same models and both leave out
    embedding.query_instruction, so they give the same embedding dimension."""
    stub = yaml.safe_load(seed_stub_text())
    template = yaml.safe_load((_REPO / "src/rag_mcp/data/config.template.yaml").read_text(encoding="utf-8"))
    assert stub["embedding"] == {"model": RECOMMENDED_EMBEDDING_MODEL}
    assert "query_instruction" not in template["embedding"]
    assert stub["embedding"]["model"] == template["embedding"]["model"]
    assert stub["reranker"]["model"] == template["reranker"]["model"] == RECOMMENDED_RERANKER_MODEL


def test_no_model_id_is_filled_in_by_the_dataclasses():
    with pytest.raises(TypeError):
        EmbeddingConfig()  # the model is required
    assert RerankerConfig().model is None


# ---------------------------------------------------------------------------
# A config.yaml must name its models (R19.2, R19.4, R19.8)
# ---------------------------------------------------------------------------


def _write(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "config.yaml"
    path.write_text(text + "\nprojects: []\n", encoding="utf-8")
    return path


def _load(tmp_path: Path, text: str):
    return ConfigLoader(_write(tmp_path, text)).load()


GOOD_RERANKER = f"reranker:\n  model: {RECOMMENDED_RERANKER_MODEL}"


@pytest.mark.parametrize(
    "text",
    [GOOD_RERANKER, "embedding:\n" + GOOD_RERANKER, "embedding: {}\n" + GOOD_RERANKER, "embedding:\n  model:\n" + GOOD_RERANKER],
    ids=["absent-section", "null-section", "absent-key", "null-value"],
)
def test_a_missing_embedding_model_is_an_error_naming_the_file_and_an_example(tmp_path, text):
    path = _write(tmp_path, text)
    with pytest.raises(ConfigValueError) as excinfo:
        ConfigLoader(path).load()
    assert str(excinfo.value) == (
        f"embedding.model is not set in {path.as_posix()}. Add the embedding model, for example:  "
        f"embedding: {{model: {RECOMMENDED_EMBEDDING_MODEL}}}"
    )


@pytest.mark.parametrize(
    "text",
    ["embedding:\n  model: m", "embedding:\n  model: m\nreranker:", "embedding:\n  model: m\nreranker:\n  enabled: true"],
    ids=["absent-section", "null-section", "enabled-without-model"],
)
def test_a_missing_reranker_model_loads_without_reranker_and_warns(tmp_path, text):
    path = _write(tmp_path, text)
    config = ConfigLoader(path).load()
    assert (config.reranker.enabled, config.reranker.model, config.reranker.active) == (True, None, False)
    assert reranker_not_configured_warning(config, path) == (
        f"reranker.model is not set in {path.as_posix()}, so search results are not reranked. Add the "
        f"reranker model, for example:  reranker: {{model: {RECOMMENDED_RERANKER_MODEL}}}, or set "
        f"reranker.enabled: false to turn this warning off."
    )


def test_a_disabled_reranker_needs_no_model_gives_no_warning_and_saving_keeps_it_absent(tmp_path):
    path = _write(tmp_path, "embedding:\n  model: m\nreranker:\n  enabled: false")
    loader = ConfigLoader(path)
    config = loader.load()
    assert (config.reranker.enabled, config.reranker.model, config.reranker.active) == (False, None, False)
    assert reranker_not_configured_warning(config, path) is None
    loader.save(config)
    saved = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert "model" not in saved["reranker"]


def test_a_configured_reranker_is_active_and_gives_no_warning(tmp_path):
    path = _write(tmp_path, "embedding:\n  model: m\n" + GOOD_RERANKER)
    config = ConfigLoader(path).load()
    assert config.reranker.active and reranker_not_configured_warning(config, path) is None


def test_the_server_builds_the_reranker_only_when_active_and_prints_the_warning():
    source = (_REPO / "src/rag_mcp/_server.py").read_text(encoding="utf-8")
    assert "Reranker(config.reranker.model) if config.reranker.active else None" in source
    assert "reranker_not_configured_warning(config, " in source
    assert 'print(f"[warning] {_rerank_warning}" if _rerank_warning else "[startup] Reranker disabled"' in source


def test_configured_models_are_used_as_written(tmp_path):
    config = _load(tmp_path, "embedding:\n  model: BAAI/bge-small-en-v1.5\nreranker:\n  model: cross-encoder/ms-marco-MiniLM-L-6-v2")
    assert (config.embedding.model, config.reranker.model) == (
        "BAAI/bge-small-en-v1.5", "cross-encoder/ms-marco-MiniLM-L-6-v2")


@pytest.mark.parametrize("section", ["embedding", "reranker"])
@pytest.mark.parametrize(
    "value, shown",
    [('""', "''"), ('"two words"', "'two words'"), ('"' + "m" * 201 + '"', repr("m" * 201)), ('"tab\\tid"', "'tab\\tid'")],
    ids=["empty", "space", "too-long", "tab"],
)
def test_a_bad_model_id_is_rejected(tmp_path, section, value, shown):
    other = "reranker" if section == "embedding" else "embedding"
    with pytest.raises(ConfigValueError) as excinfo:
        _load(tmp_path, f"{section}:\n  model: {value}\n{other}:\n  model: m")
    assert str(excinfo.value) == (
        f"{section}.model must be a model id of 1 to 200 characters with no whitespace, got {shown}"
    )


def test_a_model_id_of_200_characters_is_accepted(tmp_path):
    assert _load(tmp_path, "embedding:\n  model: " + "m" * 200 + "\n" + GOOD_RERANKER).embedding.model == "m" * 200


@pytest.mark.parametrize("section", ["embedding", "reranker"])
def test_a_non_string_model_id_is_rejected(tmp_path, section):
    other = "reranker" if section == "embedding" else "embedding"
    with pytest.raises(ConfigValueError, match=rf"^{section}\.model must be a string, got int: 5$"):
        _load(tmp_path, f"{section}:\n  model: 5\n{other}:\n  model: m")
