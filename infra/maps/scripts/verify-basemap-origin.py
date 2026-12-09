#!/usr/bin/env python3
"""Verify the active canonical Maps release through its public origin."""
from __future__ import annotations

import argparse
import json
import os

from maps_release import PublicOrigin, ReleaseError, require


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--expect-release", required=True, help="Expected active release ID")
    parser.add_argument("--scope", choices=("global", "regional"), default="global", help="Regional is an explicit staging-only operator policy")
    args = parser.parse_args()
    origin = PublicOrigin(os.environ.get("MAPS_PUBLIC_BASE_URL", ""), os.environ.get("MAPS_WEB_ORIGIN", ""), global_required=args.scope == "global")
    doc = origin.verify_active()
    require(doc["release_id"] == args.expect_release, "Public pointer has not reached the expected release")
    print(json.dumps({"ok": True, "release_id": doc["release_id"], "datasets": doc["datasets"], "map_types": doc["map_types"], "capabilities": doc["capabilities"], "styles": doc["styles"], "asset_pack_id": doc["assets"]["id"], "asset_file_count": len(doc["assets"]["files"])}, sort_keys=True))


if __name__ == "__main__":
    try:
        main()
    except ReleaseError as exc:
        raise SystemExit(f"Maps verification HOLD: {exc}") from None
    except Exception as exc:
        raise SystemExit(f"Maps verification HOLD: {type(exc).__name__}") from None
