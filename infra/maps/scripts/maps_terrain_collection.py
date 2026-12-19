"""Bounded elevation collections with explicit, mutually exclusive terrain selections."""
from __future__ import annotations

from maps_release import exact, public_url, require
from maps_regional import MAX_TILES, coverage_count
from maps_terrain import SOURCES, import_package, validate_registry

REGISTRY_FIELDS = ("version", "coverage", "bounds_e7", "tile_size", "encoding",
                   "contour_interval_meters", "provenance", "archives")
MAX_DETAIL_REGIONS = 8


def validate_collection(doc):
    require(isinstance(doc, dict), "Invalid terrain collection")
    if "details" not in doc:
        return validate_registry(doc)
    exact(doc, (*REGISTRY_FIELDS, "details"))
    overview = validate_registry({key: doc[key] for key in REGISTRY_FIELDS})
    require(overview["coverage"][:5] == [0, 0, 0, 0, 0] and overview["coverage"][-1] >= 2,
            "Terrain details require a complete world overview pyramid")
    details = doc["details"]
    require(isinstance(details, list) and 1 <= len(details) <= MAX_DETAIL_REGIONS,
            "Invalid terrain detail region count")
    versions, bounds = [], []
    for detail in details:
        validate_registry(detail)
        require(coverage_count(detail["coverage"], max_zoom=15) <= MAX_TILES,
                "Country-scale archives must be published as a single terrain package")
        require(detail["version"] != overview["version"], "Duplicate terrain dataset version")
        require(detail["coverage"][0] > overview["coverage"][-1],
                "Terrain detail minimum zoom must exceed overview maximum zoom")
        require(all(detail["provenance"][key] == overview["provenance"][key]
                    for key in ("vertical_datum", "surface", "units")),
                "Terrain collection requires consistent vertical datum, surface and units")
        west, south, east, north = detail["bounds_e7"]
        ow, os, oe, on = overview["bounds_e7"]
        require(ow <= west < east <= oe and os <= south < north <= on,
                "Terrain detail outside overview coverage")
        require(not any(west < e and east > w and south < n and north > s for w, s, e, n in bounds),
                "Overlapping terrain detail regions are not supported")
        versions.append(detail["version"])
        bounds.append(detail["bounds_e7"])
    require(versions == sorted(set(versions)), "Terrain detail versions must be unique and sorted")
    return doc


def import_collection(root):
    overview, _ = import_package(root)
    directory = root / "details"
    if directory.exists() or directory.is_symlink():
        require(directory.is_dir() and not directory.is_symlink(), "Unsafe terrain detail directory")
        entries = sorted(directory.iterdir())
        require(1 <= len(entries) <= MAX_DETAIL_REGIONS, "Invalid terrain detail region count")
        details = []
        for entry in entries:
            detail, _ = import_package(entry)
            require(entry.name == detail["version"], "Terrain detail directory must equal dataset version")
            require(not (entry / "details").exists() and not (entry / "details").is_symlink(),
                    "Nested terrain collections are not supported")
            details.append(detail)
        overview["details"] = details
    return validate_collection(overview)


def datasets(collection):
    yield collection
    yield from collection.get("details", [])


def archive_paths(root, collection):
    for index, dataset in enumerate(datasets(collection)):
        directory = root if index == 0 else root / "details" / dataset["version"]
        for kind, descriptor in dataset["archives"].items():
            yield directory / SOURCES[kind][1], descriptor


def selection(dataset, suffix=""):
    z, *_, max_z = dataset["coverage"]
    return {
        "version": dataset["version"], "bounds_e7": dataset["bounds_e7"],
        "min_zoom": z, "max_native_zoom": max_z,
        "configuration": {"source": "elevation" + suffix, "exaggeration": 1},
        "hillshade_layer": "terrain-hillshade" + suffix,
        "contour_layer": "terrain-contours" + suffix,
        "contour_labels_layer": "terrain-contour-labels" + suffix if max_z >= 8 else None,
        "contours_available": max_z >= 8,
    }


def detail_capabilities(collection):
    if "details" not in collection:
        return {}
    return {
        "coverage_mode": "global_overview_with_regional_detail",
        "selection_policy": "one_source_full_viewport",
        "overview": selection(collection),
        "details": [selection(item, "-" + item["version"]) for item in collection["details"]],
    }


def add_detail_layers(style, collection, base):
    """Add dormant regional relief layers; clients select one elevation source."""
    if "details" not in collection:
        return style
    dark = style["name"].endswith("-dark")
    root_selection = selection(collection)
    layers = {layer["id"]: layer for layer in style["layers"]}
    if not root_selection["contours_available"]:
        layers["terrain-contours"]["layout"] = {"visibility": "none"}
    relief, labels = [], []
    # Label only accepted detailed contours, using the existing hosted fontstack.
    font = next(layer["layout"]["text-font"] for layer in style["layers"]
                if layer["type"] == "symbol" and "text-font" in layer.get("layout", {}))

    def contour_label(selected, source, *, hidden):
        return {
            "id": selected["contour_labels_layer"], "type": "symbol",
            "source": source, "source-layer": "contour",
            "minzoom": max(11, selected["min_zoom"]),
            "filter": ["==", ["%", ["get", "elevation"], 500], 0],
            "layout": {"visibility": "none" if hidden else "visible",
                       "symbol-placement": "line", "symbol-spacing": 450,
                       "text-field": ["concat", ["to-string", ["get", "elevation"]], " m"],
                       "text-size": 10, "text-font": font, "text-max-angle": 30},
            "paint": {"text-color": "#d1d9ce" if dark else "#535d48",
                      "text-halo-color": "#202a26" if dark else "#f2f1e7",
                      "text-halo-width": 1},
        }

    if root_selection["contours_available"]:
        labels.append(contour_label(root_selection, "contours", hidden=False))
    for detail in collection["details"]:
        suffix = "-" + detail["version"]
        selected = selection(detail, suffix)
        z, *_, max_z = detail["coverage"]
        bounds = [v / 1e7 for v in detail["bounds_e7"]]
        for kind, (source, _, _) in SOURCES.items():
            desc = {
                "type": "raster-dem" if kind == "dem" else "vector",
                "url": "pmtiles://" + public_url(base, detail["archives"][kind]["object"]),
                "bounds": bounds, "minzoom": z, "maxzoom": max_z,
                "attribution": detail["provenance"]["attribution"],
            }
            if kind == "dem":
                desc.update(encoding="terrarium", tileSize=256)
            style["sources"][source + suffix] = desc
        for root_id, source in (("terrain-hillshade", "elevation"), ("terrain-contours", "contours")):
            original = layers[root_id]
            layer = {**original, "id": root_id + suffix, "source": source + suffix,
                     "minzoom": z if source == "elevation" else max(z, 8),
                     "layout": {"visibility": "none"}}
            relief.append(layer)
        if selected["contours_available"]:
            labels.append(contour_label(selected, "contours" + suffix, hidden=True))
    water = next(i for i, layer in enumerate(style["layers"]) if layer["id"] == "water")
    style["layers"][water:water] = relief
    # Contour labels have lower placement priority than all existing geographic symbols.
    index = next(i for i, layer in enumerate(style["layers"]) if layer["type"] == "symbol")
    style["layers"][index:index] = labels
    style["metadata"]["aos:terrain-collection"] = "overview-detail-v1"
    return style
