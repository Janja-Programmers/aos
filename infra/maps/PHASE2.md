# Phase 2 — Satellite and hybrid imagery

Phase 2 extends the existing independently licensed RGB PNG PMTiles packages.
Satellite is photographic only; Hybrid uses the same imagery with Phase 1
vector roads, boundaries and geographic labels above it. Standard/navigation
and terrain styles remain independent. There is no external runtime tile
provider and no Google imagery or service dependency.

## Coverage model

A single package retains its existing contract. A collection consists of
one full Web Mercator overview pyramid and up to eight disjoint regional
detail pyramids. Every package is independently built and validated. Overview
coverage is `[0,0,0,0,0,Z]` with Z >= 2 (recommend Z=6 for the existing
8,192-tile budget, giving 5,461 tiles). This is a coarse worldwide overview,
not high-resolution worldwide photography. Detail minimum zoom must exceed
overview maximum zoom and each detail source must have a finer reviewed
ground sampling distance; overlapping detail rectangles are rejected.
Each collection region has a maximum of 8,192 tiles and maximum tile zoom 19.
Single country-scale packages have a separate bounded policy; see [Kenya coverage](PHASE_KENYA_COUNTRY.md).
The renderer overzooms the overview between detail regions and zoom levels;
no higher source resolution is implied.

Each dataset retains its own reviewed attribution, dates, license, source
checksum, version, coverage and immutable PMTiles identity. Schema V7 imagery
registry gains optional `details` (sorted full regional dataset descriptors);
capabilities gain `coverage_mode: global_overview_with_regional_detail` and
`details` with version, bounds, minimum zoom, maximum native tile zoom and
native source resolution. The root fields always describe the overview,
not the most detailed regional package. A collection does not change the
canonical bytes of an existing single-package release. New collection styles
declare `aos:imagery-collection: overview-detail-v1`. Source bounds and
min/max native tile zoom are explicit; detail raster layers appear above
the overview but below vector overlays. The overview stays visible outside
detail coverage. No raster attribution may be hidden.

## Target-host inputs and build

Choose sources only after independent review of commercial use, derivative
processing, caching, public redistribution and attribution rights. A global
true-color mosaic must be cloud/gap-normalized upstream with legitimate
opaque pixels; local aerial/satellite imagery must have independent rights.
No supplier, acquisition cost, resolution or data freshness is approved by
this implementation. Retain upstream checksums and evidence separately from
the normalized input checksum. A normalized RGBA GeoTIFF can be built with
the existing isolated raster environment and build-imagery.py:

    python infra/maps/scripts/build-imagery.py /data/overview.tif --config /data/overview.json --output /data/imagery-collection
    mkdir /data/imagery-collection/details
    python infra/maps/scripts/build-imagery.py /data/region-a.tif --config /data/region-a.json --output /data/imagery-collection/details/region-a

The detail directory basename must equal its version. Run each build with
a separate reviewed config and use new output paths. The existing
`build-styles.py --imagery-dir /data/imagery-collection` and
`publish-basemap.py stage --imagery-dir /data/imagery-collection` accept
the collection alongside their usual required vector and glyph inputs.
Publication validates all tile inventories and PNGs, binds every archive
to the manifest and verifies all authenticated checksums and public range
probes before conditional activation or rollback. The range probe is not
a full public content checksum. No pointer is changed by staging.

## Acceptance boundary

Synthetic tests exercise multi-region composition, deterministic releases,
exact canonical style and metadata validation, corrupt/incomplete detail,
licensing and bounds failures, object upload, public range rejection and
pointer rollback. Real global imagery, actual high-resolution regional
sources, resource budgets, renderer style validation, transitions and seams,
all-source attribution, storage/CDN interoperability and device acceptance
remain target-host tasks. Test the overview at multiple latitudes and detail
at both its zoom and viewport boundaries. Frontends must distinguish source
resolution from overzoom and avoid promising detail outside its coverage.
This bounded PNG pipeline is not a high-resolution planet tiler. Scaling
to worldwide street-level imagery needs licensed source coverage and a
separately benchmarked large-scale storage/build strategy. Production HOLD.
