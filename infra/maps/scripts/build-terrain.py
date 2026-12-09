#!/usr/bin/env python3
"""Build an offline regional DEM and contour PMTiles package from a local GeoTIFF."""
import argparse
from pathlib import Path
from maps_release import canonical, parse_json, ReleaseError
from maps_terrain import build_package


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('source',type=Path)
    p.add_argument('--config',type=Path,required=True)
    p.add_argument('--output',type=Path,required=True)
    args=p.parse_args()
    with args.config.open('rb') as f: config=parse_json(f.read(65537))
    print(canonical(build_package(args.source,config,args.output)).decode(),end='')

if __name__=='__main__':
    try: main()
    except (ReleaseError,OSError,ImportError) as exc: raise SystemExit(f'Terrain build HOLD: {exc}') from None
