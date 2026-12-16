#!/usr/bin/env python3
"""Build an offline Maps style review bundle without accessing object storage."""
from __future__ import annotations

import argparse
import json
from pathlib import Path

from maps_assets import asset_key
from maps_release import ReleaseError, build_release, canonical, pointer_for


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path)
    parser.add_argument("--scope", choices=("global", "regional"), default="global", help="Regional is an explicit staging-only operator policy")
    parser.add_argument("--dataset-version", required=True)
    parser.add_argument("--public-base-url", required=True)
    parser.add_argument("--glyph-dir", type=Path, required=True, help="Verified glyph ranges and provenance")
    parser.add_argument("--terrain-dir", type=Path, help="Optional validated terrain package or overview/detail collection")
    parser.add_argument("--imagery-dir", type=Path, help="Optional validated imagery package or overview/detail collection")
    parser.add_argument("--output", type=Path, required=True, help="New directory (must not exist)")
    args = parser.parse_args()
    doc, styles, files = build_release(args.archive, args.dataset_version, args.public_base_url, args.glyph_dir, args.terrain_dir, args.imagery_dir, global_required=args.scope == "global")
    args.output.mkdir(parents=False, exist_ok=False)
    for profile, raw in styles.items():
        path = args.output / doc["styles"][profile]["object"]
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(raw)
    for name, raw in files.items():
        path = args.output / asset_key(doc["assets"], name)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(raw)
    pointer = pointer_for(doc)
    path = args.output / pointer["manifest"]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(canonical(doc))
    # This is a candidate descriptor, never a live current.json.
    (args.output / "candidate-pointer.json").write_bytes(canonical(pointer))
    print(json.dumps({"release_id": doc["release_id"], "styles": sorted(styles), "published": False}))


if __name__ == "__main__":
    try:
        main()
    except (ReleaseError, OSError) as exc:
        raise SystemExit(f"Maps style build failed: {exc}") from None
