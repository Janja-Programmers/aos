"""Build identity for the private Video Processing protocol (no secrets)."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

CONTRACT_VERSION = 1


def source_digest(root: Path) -> str:
    """Deterministic identity of shipped application code and assets."""
    if not (root / "main.py").is_file() or not (root / "worker.py").is_file():
        raise RuntimeError("Video companion source unavailable")
    digest = hashlib.sha256()
    for path in sorted(root.rglob("*")):
        if not path.is_file() or "__pycache__" in path.parts or path.suffix in {".pyc", ".pyo"}:
            continue
        name = path.relative_to(root).as_posix().encode()
        digest.update(len(name).to_bytes(4, "big"))
        digest.update(name)
        digest.update(hashlib.sha256(path.read_bytes()).digest())
    return digest.hexdigest()


def identity() -> dict:
    return {"contract_version": CONTRACT_VERSION, "source_digest": source_digest(Path(__file__).resolve().parents[2] / "infra" / "video-processing" / "app")}


def canonical_bytes(value: dict) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode()


if __name__ == "__main__":
    print(json.dumps(identity(), sort_keys=True))
