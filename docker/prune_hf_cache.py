"""Delete the extra weight copies that transformers downloads into the
Hugging Face cache of the image.

When a model repository has only pytorch_model.bin on its main branch,
transformers also downloads a model.safetensors from the conversion pull
request of the repository (refs/pr/<n>). For BAAI/bge-m3 that is a second
2.1 GB copy of the same weights. The model loads offline from its main
snapshot alone (checked with the same vectors), so the pull request
snapshots are deleted when the main snapshot has weights.

Usage: python prune_hf_cache.py [HUB_DIR]   (default: $HF_HOME/hub)
"""

from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path

WEIGHTS = ("model.safetensors", "pytorch_model.bin")


def prune(hub: Path) -> int:
    freed = 0
    for model in sorted(hub.glob("models--*")):
        main_ref = model / "refs" / "main"
        pr_refs = sorted((model / "refs" / "refs" / "pr").glob("*")) if (model / "refs" / "refs" / "pr").is_dir() else []
        if not pr_refs:
            continue
        if not main_ref.is_file():
            print(f"[prune] {model.name}: no main ref, kept", file=sys.stderr)
            continue
        main = model / "snapshots" / main_ref.read_text().strip()
        if not any((main / name).exists() for name in WEIGHTS):
            print(f"[prune] {model.name}: the main snapshot has no weights, kept", file=sys.stderr)
            continue
        keep = {os.path.realpath(p) for p in main.rglob("*") if p.is_file()}
        for ref in pr_refs:
            snapshot = model / "snapshots" / ref.read_text().strip()
            if snapshot == main or not snapshot.is_dir():
                ref.unlink()
                continue
            blobs = {os.path.realpath(p) for p in snapshot.rglob("*") if p.is_file()} - keep
            for blob in blobs:
                freed += os.path.getsize(blob)
                os.remove(blob)
            shutil.rmtree(snapshot)
            ref.unlink()
            print(f"[prune] {model.name}: deleted the snapshot of refs/pr/{ref.name}", file=sys.stderr)
        shutil.rmtree(model / "refs" / "refs", ignore_errors=True)
    return freed


def main() -> None:
    hub = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(os.environ["HF_HOME"]) / "hub"
    freed = prune(hub)
    print(f"[prune] freed {freed / 2**30:.1f} GiB in {hub}", file=sys.stderr)


if __name__ == "__main__":
    main()
