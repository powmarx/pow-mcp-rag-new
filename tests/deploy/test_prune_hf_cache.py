"""docker/prune_hf_cache.py: the image keeps one copy of each model's weights.

A real Hugging Face cache links snapshot files to blobs. These tests use
plain files (no symlinks, which need privileges on Windows), so a snapshot
file is its own blob.
"""

import importlib.util
from pathlib import Path

_SCRIPT = Path(__file__).resolve().parent.parent.parent / "docker" / "prune_hf_cache.py"
_spec = importlib.util.spec_from_file_location("prune_hf_cache", _SCRIPT)
prune_hf_cache = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(prune_hf_cache)


def _model(hub: Path, name: str, main_files: list[str], pr_files: list[str] | None) -> Path:
    model = hub / f"models--{name}"
    (model / "refs").mkdir(parents=True)
    (model / "refs" / "main").write_text("aaa", encoding="utf-8")
    main = model / "snapshots" / "aaa"
    main.mkdir(parents=True)
    for f in main_files:
        (main / f).write_bytes(b"x" * 10)
    if pr_files is not None:
        (model / "refs" / "refs" / "pr").mkdir(parents=True)
        (model / "refs" / "refs" / "pr" / "130").write_text("bbb", encoding="utf-8")
        pr = model / "snapshots" / "bbb"
        pr.mkdir(parents=True)
        for f in pr_files:
            (pr / f).write_bytes(b"y" * 20)
    return model


def test_the_pull_request_copy_is_deleted_when_main_has_weights(tmp_path):
    model = _model(tmp_path, "BAAI--bge-m3", ["pytorch_model.bin", "config.json"], ["model.safetensors"])
    assert prune_hf_cache.prune(tmp_path) == 20
    assert sorted(p.name for p in (model / "snapshots").iterdir()) == ["aaa"]
    assert not (model / "refs" / "refs").exists()
    assert (model / "snapshots" / "aaa" / "pytorch_model.bin").exists()


def test_the_pull_request_copy_is_kept_when_main_has_no_weights(tmp_path):
    model = _model(tmp_path, "some--model", ["config.json"], ["model.safetensors"])
    assert prune_hf_cache.prune(tmp_path) == 0
    assert (model / "snapshots" / "bbb" / "model.safetensors").exists()


def test_a_model_without_a_pull_request_is_untouched(tmp_path):
    model = _model(tmp_path, "BAAI--bge-reranker-v2-m3", ["model.safetensors"], None)
    assert prune_hf_cache.prune(tmp_path) == 0
    assert (model / "snapshots" / "aaa" / "model.safetensors").exists()
