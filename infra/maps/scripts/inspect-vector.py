#!/usr/bin/env python3
"""Inspect actual attributes and compressed sizes of selected PMTiles XYZ tiles offline."""
import argparse
import json
from pathlib import Path

from maps_release import ReleaseError
from maps_vector import inspect_building_coverage, inspect_global_coverage, inspect_samples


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
    mode.add_argument('--global-coverage', action='store_true', help='Decode and assess 24 fixed multi-continent tiles')
    mode.add_argument('--building-coverage', action='store_true', help='Assess urban building heights and polygon commands; hash entire archive')
    args = parser.parse_args()
    if args.building_coverage:
        if args.scope != "global":
            parser.error("--building-coverage requires global scope")
        report = inspect_building_coverage(args.archive)
        print(json.dumps(report, sort_keys=True, indent=2))
        if not report["passed"]:
            raise ReleaseError("3D building coverage sample failed")
    elif args.global_coverage:
        if args.scope != "global":
            parser.error("--global-coverage requires global scope")
        report = inspect_global_coverage(args.archive)
        print(json.dumps(report, sort_keys=True, indent=2))
        if not report["passed"]:
            raise ReleaseError("Global tile coverage sample failed")
    else:
        print(json.dumps(inspect_samples(args.archive, args.tile or [], global_required=args.scope == "global"), sort_keys=True, indent=2))


if __name__ == '__main__':
    try:
        main()
    except (ReleaseError, OSError) as exc:
        raise SystemExit(f'Vector inspection HOLD: {exc}') from None
