"""Spec docker-deploy-hardening, task 12.5 (the Requirement 13 part):
``embedding.query_instruction`` keeps "absent" distinct from "present and
empty", is rejected when it is not a string or is too long, and survives a
``save()`` round trip as it was loaded."""

import sys
from pathlib import Path

import pytest
import yaml

sys.path.insert(0, str(Path(__file__).parent.parent.parent / "src"))

from rag_mcp.config_loader import ConfigLoader, ConfigValueError

_ABSENT = object()


def _config(tmp_path: Path, value=_ABSENT) -> Path:
    embedding = {"model": "BAAI/bge-m3"}
    if value is not _ABSENT:
        embedding["query_instruction"] = value
    path = tmp_path / "config.yaml"
    path.write_text(
        yaml.safe_dump({"embedding": embedding, "reranker": {"enabled": False}, "storage": {"path": str(tmp_path / "data")}, "projects": []}),
        encoding="utf-8",
    )
    return path


@pytest.mark.parametrize(
    "value, expected",
    [(_ABSENT, None), (None, None), ("", ""), ("query: ", "query: "), ("  spaced  ", "  spaced  ")],
    ids=["absent", "null", "empty", "text", "verbatim"],
)
def test_absent_and_null_load_as_none_and_a_string_is_kept_verbatim(tmp_path, value, expected):
    assert ConfigLoader(_config(tmp_path, value)).load().embedding.query_instruction == expected


@pytest.mark.parametrize(
    "value, expected_key",
    [(_ABSENT, False), (None, False), ("", True), ("query: ", True)],
    ids=["absent", "null", "empty", "text"],
)
def test_save_keeps_an_absent_key_absent_and_a_present_value_unchanged(tmp_path, value, expected_key):
    loader = ConfigLoader(_config(tmp_path, value))
    loader.save(loader.load())
    saved = yaml.safe_load((tmp_path / "config.yaml").read_text(encoding="utf-8"))["embedding"]
    assert ("query_instruction" in saved) is expected_key
    if expected_key:
        assert saved["query_instruction"] == value
    assert ConfigLoader(tmp_path / "config.yaml").load().embedding.query_instruction == (
        value if expected_key else None
    )


@pytest.mark.parametrize("value", [5, True, ["a"], {"a": 1}], ids=["int", "bool", "list", "dict"])
def test_a_non_string_value_is_rejected_naming_the_key(tmp_path, value):
    with pytest.raises(ConfigValueError) as excinfo:
        ConfigLoader(_config(tmp_path, value)).load()
    assert "embedding.query_instruction must be a string" in str(excinfo.value)


def test_a_value_over_512_characters_is_rejected_naming_the_key_and_the_limit(tmp_path):
    ConfigLoader(_config(tmp_path, "x" * 512)).load()  # the limit itself is accepted
    with pytest.raises(ConfigValueError) as excinfo:
        ConfigLoader(_config(tmp_path, "x" * 513)).load()
    assert str(excinfo.value) == "embedding.query_instruction must be at most 512 characters, got 513"


def test_config_value_error_is_a_value_error():
    """Existing callers catch ValueError for a bad config file."""
    assert issubclass(ConfigValueError, ValueError)
