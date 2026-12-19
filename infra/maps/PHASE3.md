# Phase 3 — Terrain and 3D

Phase 3 extends existing Terrarium DEM and 100 m contour PMTiles packages
with bounded worldwide overview and independently versioned regional detail.
Default, navigation, Satellite and Hybrid do not acquire elevation sources.
Buildings remain opt-in extrusions on Default/Terrain using declared vector
height fields, not fabricated heights. No 3D photogrammetry or textured mesh
is generated.

## Elevation composition

A single terrain package retains the exact existing contract. A collection
has a complete Web Mercator overview pyramid from z0 through at least z2
(up to z6 within the 8,192 tile budget), plus up to eight disjoint detail
rectangles. Each detail starts above the overview maximum zoom. Every
package includes its own DEM and contour archives, provenance and coverage;
all must share vertical datum, DSM/DTM surface type and metre units.
The current builder does not transform vertical datums, prove the true
source resolution or blend DEM seams. Review these independently.
Each collection package remains limited to 8,192 tiles and maximum native tile z15.
Single country-scale packages have a separate bounded policy; see [Kenya coverage](PHASE_KENYA_COUNTRY.md).

Schema V7 adds optional sorted terrain `details` and derived capability
fields `coverage_mode`, `selection_policy`, `overview` and `details`.
Every selection exposes bounds, native zoom range, the elevation source
configuration and hillshade, contour and optional contour-label layer IDs.
Collection styles mark `aos:terrain-collection: overview-detail-v1`.
Detail relief and labels are hidden by default. Low-zoom overview contours
are hidden because overzooming coarse contours would imply detail not
present in the archive. Contour labels identify 500 m multiples in metres
at zoom 11+ in eligible detail sources; contour interval stays 100 m.

### Renderer selection contract

Only one raster-dem source can drive 3D terrain at a time. Select a detail
only when the full visible viewport is within its bounds, the camera meets
its minimum zoom and renderer/data acceptance has passed. Otherwise select
overview if accepted, or Default if terrain is unavailable. Before switching,
disable terrain, hide the old hillshade, contour and label layers, select
the new source, show its hillshade and eligible contour/label layers and
enable the selected terrain configuration only if the user opted in.
Keep exaggeration at 1. Do not combine DEMs or display double contours.
Repeat after style reload; reset terrain on leaving Terrain. Test camera
pitch, source switching, edge seams, relief and contour label readability.
Client implementation is outside this backend phase.

## Build and admission

Use reviewed, self-contained, gap-free DEM GeoTIFFs with explicit nodata;
source rights, vertical datum, elevation units and DSM/DTM must be reviewed.
The normalized input SHA-256 is not an upstream authenticity proof. Do not
invent sea-level data to conceal gaps. Build each independently:

    python infra/maps/scripts/build-terrain.py /data/overview-dem.tif --config /data/overview.json --output /data/terrain-collection
    mkdir /data/terrain-collection/details
    python infra/maps/scripts/build-terrain.py /data/region-a-dem.tif --config /data/region-a.json --output /data/terrain-collection/details/region-a

Detail directory basenames equal dataset versions. Existing build-styles
and publish-basemap stage commands accept the collection through
`--terrain-dir` with their existing required vector/glyph inputs.
Every DEM/contour archive is checked for complete tile inventory and
encoding before staging; all immutable identities are validated and all
authenticated full archive hashes and public initial range probes checked
during activation/rollback. Public range probes are not full CDN hashes.

### Independent 3D building evidence

On the target build host:

    python3 -B infra/maps/scripts/inspect-vector.py /data/world.pmtiles --building-coverage

The command decodes eight fixed urban z14 samples across six inhabited
continents, requires actual extrudable features with valid polygon ring
command structure and nonzero winding area, rejects malformed eligible
rings and duplicate sample payloads, checks declared height fields and
binds the report to the complete vector archive SHA-256. It does not
validate self-intersection, hole containment, building topology, surveyed
heights or renderer performance. Retain the report with the release ID.
A failed report blocks 3D acceptance, not standard-map use; it is separate
from the Phase 1 standard geographic sampling gate. Metadata-only
capabilities remain declarations, never a proof of 3D readiness.

## Acceptance boundary

Synthetic coverage, style selection, malformed polygons, per-archive
integrity, tampering and rollback tests are source-level evidence.
Real DEM acquisition and rights, vertical datum consistency, actual
geographic coverage, native resolution, contour seam checks, building
sample reports, MapLibre compatibility and browser/device GPU acceptance
remain target-host tasks. Worldwide high-resolution terrain needs a
scaled dataset pipeline. No server, frontend or production activation.
Production HOLD.
