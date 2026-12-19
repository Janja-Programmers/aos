# Kenya-wide Satellite, Hybrid and Terrain — Phase 1

## Objective and boundary

Prepare the existing Schema V7 single-package release pipeline to accept a
country-sized satellite mosaic and a country-sized terrain package without
losing Nairobi's present source resolution or introducing client-specific
dataset formats. This phase does not acquire source data, publish artifacts,
change any release pointer, modify the vector basemap/routing graph, or
authorize activation. Production HOLD.

## Bounded archive policy

Normal regional and world-overview packages retain the 8,192-tile limit.
A single archive may exceed it, up to 400,000 tiles, only when its minimum
tile zoom is at least 6 and both dimensions of the base rectangle,
expressed in projected degrees, are at most 15. The integer condition is
`max(width, height) * 360 <= 15 * 2**minzoom`. The country-scale limit
does not apply to detail packages inside existing overview/detail collections.
The imagery max native tile zoom remains 19; terrain remains 15.
No regional budget, per-tile 2 MiB cap, complete inventory check, coverage
bounds, PNG/DEM/MVT validation, content hash, immutable storage or
conditional release-pointer requirement is removed.

A large archive uses up to 1,024 entries per PMTiles leaf directory,
rather than 256, with the original 16,384-byte root probe limit. Small
packages retain their previous layout and byte generation. Header/registry
checks calculate tile counts without allocating tile IDs. A full archive
check still visits every tile and reconciles the exact expected Hilbert
inventory. Terrain pixel validation retains the exact inclusive physical
elevation range; scanline matching reduces Python per-pixel overhead.

The Web client mirrors the integer budget and verifies the unchanged
Schema V7 manifest, style objects, archive hashes for the bounded prefixes,
and 64-bit header counts/byte lengths. A successful browser prefix probe is
not a full archive verification. Flutter must separately admit the same
contract before a new pointer is activated for that client.

## Reviewed planning inputs

The supplied staging fixture declares vector bounds in E7:
`[338679000,-48162760,419768500,46299310]`. The proposed staging scope uses
the same Kenya extent and does not imply that this bounding box is itself
proof of geographic completeness.

| Candidate | XYZ coverage [minzoom,xmin,ymin,xmax,ymax,maxzoom] | Tile count per archive |
| --- | --- | ---: |
| Satellite / Hybrid shared imagery | [6,38,31,39,32,14] | 349,524 |
| Terrain DEM | [6,38,31,39,32,13] | 87,380 |
| Terrain contours | [6,38,31,39,32,13] | 87,380 |

The four z6 base tiles enclose the vector bounds with tile-aligned extent
`[33.75, -5.6159858, 45.0, 5.6159858]` (west, south, east, north).
This preserves the existing imagery z14 (~9.55 m display pixels at the
equator, source 10 m) and terrain z13 (~19.1 m display pixels, source 30 m)
and permits a zoomed-out country overview. Overzoom does not increase
source detail. A z6 rectangle includes neighbouring land and offshore
water; it is not a Kenyan boundary polygon. The reviewed inputs must
cover the entire declared tile rectangle, including its padding and
contour sample edges. Do not fill absent imagery or unknown elevation
with fabricated black pixels or sea-level data. If genuine complete input
cannot be obtained, stop and review a tighter or alternate coverage
contract. Do not silently change the extent or native resolution.

Current regional compressed fixture sizes used only for an initial
capacity estimate are imagery ~30.4 MB / 189 tiles, DEM ~14.6 MB / 100
tiles and contours ~0.39 MB / 100 tiles. Linear extrapolation gives
roughly 56 GB imagery, 13 GB DEM and 0.34 GB contours. These are not
measured national object sizes; actual texture, resampling, terrain and
compression can differ substantially. Build disk requirements also include
source scenes, normalized mosaics, temporary streams, final archives and
retained rollback data. Run builds on an approved offline build host;
set TMPDIR to an adequately sized approved scratch filesystem, verify
free disk, RAM, CPU, I/O, upload quota and time budget before downloads
and full builds. Do not run raster builds in Frappe request containers or
consume production resources without approval.

## Validation and rollout sequence

1. Backend: run the existing geographic infrastructure tests, including
   `test_maps_country_coverage.py` (full synthetic 349,524-entry index,
   invalid coverage/counts and exact terrain range tests).
2. Web: run the existing map-style staging tests and project quality gate;
   verify the captured original nine-style release still admits and the
   synthetic national manifest/64-bit probe passes; no pixels are captured
   by the synthetic fixtures.
3. Flutter: inspect the actual current source, align coverage limits,
   PMTiles range handling and rendering eligibility, and test the current
   release plus country-level synthetic fixtures.
4. Acquire and normalize reviewed Sentinel-2 L2A imagery (10m) and Copernicus
   DEM GLO-30 (30m, same DSM/EGM2008 metre datum as current fixture).
   Confirm provenance, dates, commercial display, redistribution and
   attribution rights; preserve upstream/normalized digests. Satellite
   quality cannot be assumed from a cloud mask alone.
5. Use the existing build/package scripts with the approved source and
   country coverage, validate every tile and inspect matched views including
   Nairobi, Mombasa, Kisumu, Lodwar, Mandera and the outer tile boundaries.
6. Stage the new immutable release on the explicitly separate staging scope
   with existing vector and glyph packages. Independently verify complete
   object checksums, public range/CORS delivery, real-device rendering
   and source/provider acceptance. Activate only after all clients accept
   the release and the actual current pointer ETag is independently reviewed.
   Retain the current release for rollback. Production HOLD.
