#!/usr/bin/env python3
"""Inspect actual attributes and compressed sizes of selected PMTiles XYZ tiles offline."""
import argparse
import json
from pathlib import Path

from maps_release import ReleaseError
from maps_vector import inspect_samples


def xyz(value):
    try:
        z, x, y = map(int, value.split('/'))
    except ValueError as exc:
        raise argparse.ArgumentTypeError('Expected z/x/y') from exc
    return z, x, y


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('archive', type=Path)
    parser.add_argument("--scope", choices=("global", "regional"), default="global", help="Regional is an explicit staging-only operator policy")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--tile', type=xyz, action='append', help='XYZ tile z/x/y; repeat up to 32 times')
    mode.add_argument('--metadata-only', action='store_true', help='Check header, metadata and root directory without decoding tile contents')
    args = parser.parse_args()
    print(json.dumps(inspect_samples(args.archive, args.tile or [], global_required=args.scope == "global"), sort_keys=True, indent=2))


if __name__ == '__main__':
    try:
        main()
    except (ReleaseError, OSError) as exc:
        raise SystemExit(f'Vector inspection HOLD: {exc}') from None
