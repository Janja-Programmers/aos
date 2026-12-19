"""Worldwide imagery overview with bounded, independently reviewed detail regions."""
from __future__ import annotations

from maps_release import exact, public_url, require
from maps_regional import MAX_TILES, coverage_count
from maps_imagery import FILENAME, import_package, validate_registry

MAX_DETAIL_REGIONS = 8
MIN_OVERVIEW_ZOOM = 2
REGISTRY_FIELDS = ("version", "coverage", "bounds_e7", "tile_size", "encoding", "provenance", "archive")


def global_overview(dataset):
    return dataset["coverage"][:5] == [0, 0, 0, 0, 0]


def validate_collection(doc):
    require(isinstance(doc, dict), "Invalid imagery collection")
    if "details" not in doc:
        return validate_registry(doc)
    exact(doc, (*REGISTRY_FIELDS, "details"))
    overview = validate_registry({key: doc[key] for key in REGISTRY_FIELDS})
    require(global_overview(overview) and overview["coverage"][-1] >= MIN_OVERVIEW_ZOOM,
            "Detail collections require a complete world overview pyramid")
    details = doc["details"]
    require(isinstance(details, list) and 1 <= len(details) <= MAX_DETAIL_REGIONS,
            "Invalid imagery detail region count")
    versions = []
    bounds = []
    for detail in details:
        validate_registry(detail)
        require(coverage_count(detail["coverage"], max_zoom=19) <= MAX_TILES,
                "Country-scale archives must be published as a single imagery package")
        require(detail["version"] != overview["version"], "Duplicate imagery dataset version")
        require(detail["coverage"][0] > overview["coverage"][-1],
                "Detail minimum zoom must exceed overview maximum zoom")
        require(detail["provenance"]["native_resolution_mm"] < overview["provenance"]["native_resolution_mm"],
                "Detail source must have finer reviewed ground resolution")
        west, south, east, north = detail["bounds_e7"]
        ow, os, oe, on = overview["bounds_e7"]
        require(ow <= west < east <= oe and os <= south < north <= on,
                "Detail region lies outside overview coverage")
        require(not any(west < e and east > w and south < n and north > s for w, s, e, n in bounds),
                "Overlapping imagery detail regions are not supported")
        bounds.append(detail["bounds_e7"])
        versions.append(detail["version"])
    require(versions == sorted(set(versions)), "Detail dataset versions must be unique and sorted")
    return doc


def import_collection(root):
    overview, _ = import_package(root)
    directory = root / "details"
    if directory.exists() or directory.is_symlink():
        require(directory.is_dir() and not directory.is_symlink(), "Unsafe imagery detail directory")
        entries = sorted(directory.iterdir())
        require(1 <= len(entries) <= MAX_DETAIL_REGIONS, "Invalid imagery detail region count")
        details = []
        for entry in entries:
            detail, _ = import_package(entry)
            require(entry.name == detail["version"], "Detail directory must equal dataset version")
            require(not (entry / "details").exists() and not (entry / "details").is_symlink(),
                    "Nested imagery collections are not supported")
            details.append(detail)
        overview["details"] = details
    return validate_collection(overview)


def datasets(collection):
    yield collection
    yield from collection.get("details", [])


def archive_paths(root, collection):
    yield root / FILENAME, collection["archive"]
    for detail in collection.get("details", []):
        yield root / "details" / detail["version"] / FILENAME, detail["archive"]


def detail_capabilities(collection):
    if "details" not in collection:
        return {}
    return {
        "coverage_mode": "global_overview_with_regional_detail",
        "details": [
            {"version": item["version"], "bounds_e7": item["bounds_e7"],
             "min_zoom": item["coverage"][0], "max_native_zoom": item["coverage"][-1],
             "native_resolution_mm": item["provenance"]["native_resolution_mm"]}
            for item in collection["details"]
        ],
    }


def add_detail_layers(style, collection, base):
    """Keep the overview underneath detail at every zoom; never hide vector labels."""
    if "details" not in collection:
        return style
    layers = []
    for detail in collection["details"]:
        source_id = "imagery-detail-" + detail["version"]
        z, *_, max_z = detail["coverage"]
        style["sources"][source_id] = {
            "type": "raster", "url": "pmtiles://" + public_url(base, detail["archive"]["object"]),
            "tileSize": 256, "bounds": [v / 1e7 for v in detail["bounds_e7"]],
            "minzoom": z, "maxzoom": max_z, "attribution": detail["provenance"]["attribution"],
        }
        layers.append({"id": source_id, "type": "raster", "source": source_id,
                       "minzoom": z, "paint": {"raster-opacity": 1, "raster-fade-duration": 0}})
    style["layers"][2:2] = layers
    style["metadata"]["aos:imagery-collection"] = "overview-detail-v1"
    return style
