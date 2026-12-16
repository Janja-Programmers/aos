"""Canonical Maps release contract and storage operations (operator tooling).

No Frappe dependency. Immutable keys are content-addressed; every write uses
server-side preconditions. The mutable pointer is changed only by activation.
"""
from __future__ import annotations

import copy
import gzip
import hashlib
import io
import json
import re
import struct
import sys
from pathlib import Path
from urllib.parse import quote

# Share the public URL contract with the application, even for standalone CLIs.
sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
from aos.services.maps.public_url import normalize_public_base

import maps_assets as assets

from maps_cartography import CARTOGRAPHY_REVISION, generate_style_v1, ATTRIBUTION, LAYER_FIELDS, NAME_FIELDS, REQUIRED_LAYERS, STYLE_PROFILES, generate_style, buildings_3d_declared, BUILDING_3D_LAYER, BUILDING_3D_MIN_ZOOM

SCHEMA_VERSION = 7
POINTER = "basemap/current.json"
IMMUTABLE_CACHE = "public,max-age=31536000,immutable"
POINTER_CACHE = "public,max-age=60,must-revalidate"
MAX_JSON = 65536
MAX_METADATA = 4 * 1024 * 1024
HEADER_BYTES = 127
PROBE_BYTES = 16384
CHUNK = 64 * 1024 * 1024


ReleaseError = assets.AssetError


def require(condition, message):
    if not condition:
        raise ReleaseError(message)


def canonical(value):
    return (json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False) + "\n").encode()


def sha(data):
    return hashlib.sha256(data).hexdigest()


def digest(value):
    require(isinstance(value, str) and re.fullmatch(r"[a-f0-9]{64}", value), "Invalid SHA-256")
    return value


def version(value):
    require(isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,79}", value), "Invalid dataset version")
    return value


def exact(value, keys):
    require(isinstance(value, dict) and set(value) == set(keys), "Unexpected or missing contract fields")


def integer(value, low, high):
    require(type(value) is int and low <= value <= high, "Invalid integer field")
    return value


def parse_json(data, *, limit=MAX_JSON):
    require(len(data) <= limit, "Release JSON exceeds size limit")

    def unique(pairs):
        result = {}
        for key, val in pairs:
            require(key not in result, "Duplicate JSON field")
            result[key] = val
        return result

    try:
        return json.loads(data, object_pairs_hook=unique, parse_constant=lambda value: require(False, "Invalid JSON constant"))
    except (UnicodeError, json.JSONDecodeError, RecursionError, ValueError) as exc:
        raise ReleaseError("Malformed release JSON") from exc


def vector_key(dataset_version, checksum):
    return f"basemap/vector/{version(dataset_version)}/{digest(checksum)}/world.pmtiles"


def manifest_key(release_id):
    return f"basemap/releases/{digest(release_id)}/manifest.json"


def validate_vector_bounds(bounds, *, global_required=True):
    require(type(global_required) is bool, "Invalid vector coverage policy")
    require(isinstance(bounds, list) and len(bounds) == 4, "Invalid bounds")
    for n, limit in zip(bounds, (180, 90, 180, 90), strict=True):
        integer(n, -limit * 10**7, limit * 10**7)
    require(bounds[0] < bounds[2] and bounds[1] < bounds[3], "Invalid bounds ordering")
    if global_required:
        require(bounds[0] <= -1700000000 and bounds[2] >= 1700000000 and bounds[1] <= -800000000 and bounds[3] >= 800000000, "Global PMTiles bounds required")


def validate_manifest(doc):
    exact(doc, ("schema_version", "release_id", "public_base_url", "datasets", "map_types", "styles", "assets", "capabilities"))
    integer(doc["schema_version"], SCHEMA_VERSION, SCHEMA_VERSION)
    require(doc["public_base_url"] == normalize_base(doc["public_base_url"]), "Noncanonical base URL")
    release_id = digest(doc["release_id"])
    require(isinstance(doc["datasets"], dict) and "vector" in doc["datasets"] and set(doc["datasets"]) <= {"vector", "terrain", "imagery"}, "Invalid dataset registry")
    terrain = doc["datasets"].get("terrain")
    if "terrain" in doc["datasets"]:
        from maps_terrain_collection import validate_collection
        validate_collection(terrain)
    imagery = doc["datasets"].get("imagery")
    if "imagery" in doc["datasets"]:
        from maps_imagery_collection import validate_collection
        validate_collection(imagery)
    v = doc["datasets"]["vector"]
    exact(v, ("version", "format", "schema", "object", "sha256", "probe_sha256", "bytes", "attribution", "min_zoom", "max_zoom", "bounds_e7", "layers"))
    require(v["format"] == "pmtiles" and v["schema"] == "openmaptiles", "Unsupported vector format/schema")
    require(v["object"] == vector_key(v["version"], v["sha256"]), "Invalid vector object path")
    digest(v["probe_sha256"])
    integer(v["bytes"], HEADER_BYTES, 5 * 1024**4)
    integer(v["min_zoom"], 0, 30)
    integer(v["max_zoom"], v["min_zoom"], 30)
    # Schema V7 already carries actual coverage. Structural validation is independent
    # of the operator's geographic admission policy, applied at lifecycle entrypoints.
    validate_vector_bounds(v["bounds_e7"], global_required=False)
    require(v["attribution"] == "© OpenStreetMap contributors", "Missing required attribution")
    validate_layers(v["layers"])
    require(doc["capabilities"] == capabilities(v, terrain, imagery), "Invalid geographic capabilities")
    assets.validate_pack(doc["assets"])
    require(doc["map_types"] == map_types(terrain, imagery), "Invalid map type registry")
    exact(doc["styles"], profiles(terrain, imagery))
    for profile, descriptor in doc["styles"].items():
        exact(descriptor, ("object", "sha256", "bytes", "label_mode"))
        require(descriptor["object"] == style_key(profile, descriptor["sha256"]), "Invalid style path")
        integer(descriptor["bytes"], 1, MAX_JSON)
        require(descriptor["label_mode"] == ("none" if profile == "satellite" else "hosted-glyphs"), "Invalid label mode")
    payload = {k: val for k, val in doc.items() if k != "release_id"}
    require(sha(canonical(payload)) == release_id, "Release identity mismatch")
    return doc


def pointer_for(doc):
    validate_manifest(doc)
    return {"schema_version": SCHEMA_VERSION, "release_id": doc["release_id"], "manifest": manifest_key(doc["release_id"]), "sha256": sha(canonical(doc))}


def validate_pointer(doc):
    exact(doc, ("schema_version", "release_id", "manifest", "sha256"))
    integer(doc["schema_version"], SCHEMA_VERSION, SCHEMA_VERSION)
    require(doc["manifest"] == manifest_key(doc["release_id"]), "Invalid manifest reference")
    digest(doc["sha256"])
    return doc


def inspect_header(data, size, *, minimum=1048576, global_required=True):
    require(len(data) >= HEADER_BYTES and data[:8] == b"PMTiles\x03", "Invalid PMTiles v3 header")
    require(size >= minimum, "PMTiles archive below minimum size")
    fields = struct.unpack_from("<11Q", data, 8)
    root_offset, root_length, meta_offset, meta_length, leaf_offset, leaf_length, tile_offset, tile_length, addressed, entries, contents = fields
    require(root_offset >= HEADER_BYTES and root_length > 0 and root_offset + root_length <= min(PROBE_BYTES, size), "Invalid root directory")
    for offset, length in ((meta_offset, meta_length), (leaf_offset, leaf_length), (tile_offset, tile_length)):
        require(offset <= size and offset + length <= size and (not length or offset >= HEADER_BYTES), "Invalid PMTiles section")
    require(tile_length > 0 and addressed > 0 and entries > 0 and contents > 0 and data[99] == 1, "PMTiles must contain MVT tile data")
    min_zoom, max_zoom = data[100:102]
    integer(min_zoom, 0, 30)
    integer(max_zoom, min_zoom, 30)
    bounds = list(struct.unpack_from("<4i", data, 102))
    validate_vector_bounds(bounds, global_required=global_required)
    return {"min_zoom": min_zoom, "max_zoom": max_zoom, "bounds_e7": bounds}


def file_identity(path):
    h = hashlib.sha256()
    size = 0
    with path.open("rb") as stream:
        while chunk := stream.read(CHUNK):
            h.update(chunk)
            size += len(chunk)
    return h.hexdigest(), size


MAP_TYPES = {"default": {"styles": {"light": "default-light", "dark": "default-dark"}, "navigation_styles": {"light": "navigation-light", "dark": "navigation-dark"}}}


def profiles(terrain, imagery=None):
    return STYLE_PROFILES + (("terrain-light", "terrain-dark") if terrain is not None else ()) + (("satellite", "hybrid-light", "hybrid-dark") if imagery is not None else ())


def map_types(terrain, imagery=None):
    result = copy.deepcopy(MAP_TYPES)
    if terrain is not None:
        result["terrain"] = {"styles": {"light": "terrain-light", "dark": "terrain-dark"}}
    if imagery is not None:
        result["satellite"] = {"styles": {"light": "satellite", "dark": "satellite"}}
        result["hybrid"] = {"styles": {"light": "hybrid-light", "dark": "hybrid-dark"}}
    return result


def capabilities(vector, terrain=None, imagery=None):
    from maps_imagery_collection import detail_capabilities
    from maps_terrain_collection import detail_capabilities as terrain_detail_capabilities
    declared = buildings_3d_declared(vector)
    return {"buildings_3d": {"dataset_declared": declared,
                             "layer_id": BUILDING_3D_LAYER if declared else None,
                             "min_zoom": BUILDING_3D_MIN_ZOOM if declared else None,
                             "map_types": (["default"] + (["terrain"] if terrain is not None else [])) if declared else []},
            "terrain_3d": None if terrain is None else {
                "dataset_declared": True, "map_type": "terrain", "bounds_e7": terrain["bounds_e7"],
                "min_zoom": terrain["coverage"][0], "configuration": {"source": "elevation", "exaggeration": 1},
                "renderer_acceptance_required": True, **terrain_detail_capabilities(terrain)},
            "imagery": None if imagery is None else {"map_types": ["satellite", "hybrid"], "bounds_e7": imagery["bounds_e7"], "min_zoom": imagery["coverage"][0], "max_native_zoom": imagery["coverage"][-1], "native_resolution_mm": imagery["provenance"]["native_resolution_mm"], "renderer_acceptance_required": True, **detail_capabilities(imagery)}}


def style_key(profile, checksum):
    require(profile in profiles(True, True), "Unknown style profile")
    return f"basemap/styles/{digest(checksum)}/{profile}.json"


def validate_layers(layers):
    require(isinstance(layers, dict) and set(layers) <= set(LAYER_FIELDS), "Invalid layer registry")
    for name, fields in layers.items():
        require(isinstance(fields, list) and all(isinstance(x, str) for x in fields), "Invalid layer fields")
        require(fields == sorted(set(fields)) and set(fields) <= set(LAYER_FIELDS[name]), "Invalid layer fields")
    require(all(name in layers for name in REQUIRED_LAYERS), "Required vector layers absent")
    require("class" in layers["transportation"], "Road class field absent")
    require(any(name in layers["place"] for name in NAME_FIELDS), "Place name fields absent")
    return layers


def read_vector_layers(stream, probe):
    offset, length = struct.unpack_from("<2Q", probe, 24)
    require(0 < length <= MAX_METADATA, "Invalid metadata size")
    stream.seek(offset)
    data = stream.read(length)
    require(len(data) == length, "Truncated vector metadata")
    compression = probe[97]
    if compression == 2:
        try:
            with gzip.GzipFile(fileobj=io.BytesIO(data)) as compressed:
                data = compressed.read(MAX_METADATA + 1)
        except (OSError, EOFError) as exc:
            raise ReleaseError("Malformed gzip metadata") from exc
    else:
        require(compression == 1, "Unsupported PMTiles metadata compression")
    meta = parse_json(data, limit=MAX_METADATA)
    require(isinstance(meta, dict) and isinstance(meta.get("vector_layers"), list), "Missing vector_layers metadata")
    layers, seen = {}, set()
    for layer in meta["vector_layers"]:
        require(isinstance(layer, dict) and isinstance(layer.get("id"), str) and isinstance(layer.get("fields"), dict), "Invalid vector layer metadata")
        name = layer["id"]
        require(name not in seen, "Duplicate vector layer")
        seen.add(name)
        if name in LAYER_FIELDS:
            layers[name] = sorted(set(layer["fields"]) & set(LAYER_FIELDS[name]))
    return validate_layers(layers)


def generate_release_style(profile, vector, base, pack, terrain=None, imagery=None, *, revision_one=False):
    asset_base = base + "/assets/" + pack["id"]
    is_terrain = profile.startswith("terrain-")
    is_imagery = profile == "satellite" or profile.startswith("hybrid-")
    base_profile = "default-light" if profile == "satellite" else profile.replace("terrain-", "default-", 1).replace("hybrid-", "default-", 1)
    generator = generate_style_v1 if revision_one else generate_style
    style = generator(base_profile,
                           vector, public_url(base, vector["object"]), asset_base, pack["provenance"]["fontstack"])
    if is_terrain:
        from maps_terrain import add_terrain
        require(terrain is not None, "Terrain data missing")
        style["name"] = f"AOS {profile}"
        style["metadata"]["aos:profile"] = profile
        add_terrain(style, terrain, base)
        from maps_terrain_collection import add_detail_layers
        add_detail_layers(style, terrain, base)
    if is_imagery:
        from maps_imagery import add_imagery
        require(imagery is not None, "Imagery data missing")
        add_imagery(style, imagery, base, profile)
        from maps_imagery_collection import add_detail_layers
        add_detail_layers(style, imagery, base)
    return style


def validate_style(raw, doc, profile):
    descriptor = doc["styles"][profile]
    require(len(raw) == descriptor["bytes"] and sha(raw) == descriptor["sha256"], "Style integrity mismatch")
    style = parse_json(raw)
    require(raw == canonical(style), "Noncanonical style JSON")
    metadata = style.get("metadata") if isinstance(style, dict) else None
    require(isinstance(metadata, dict), "Missing style metadata")
    revision_one = "aos:cartography-revision" not in metadata
    require(revision_one or metadata["aos:cartography-revision"] == CARTOGRAPHY_REVISION, "Unknown cartography revision")
    if profile.startswith(("terrain-", "hybrid-")) or profile == "satellite":
        require(style == generate_release_style(profile, doc["datasets"]["vector"], doc["public_base_url"], doc["assets"], doc["datasets"].get("terrain"), doc["datasets"].get("imagery"), revision_one=revision_one), "Additional style differs from canonical cartography")
        return style
    exact(style, ("version", "name", "sources", "layers", "metadata", "glyphs", "sprite"))
    pack = doc["assets"]
    asset_base = doc["public_base_url"] + "/assets/" + pack["id"]
    require(style["glyphs"] == asset_base + "/glyphs/{fontstack}/{range}.pbf" and style["sprite"] == asset_base + "/sprite", "Invalid style asset references")
    require(style["version"] == 8 and style["name"] == f"AOS {profile}", "Invalid style identity")
    vector = doc["datasets"]["vector"]
    require(style["sources"] == {"basemap": {"type": "vector", "url": "pmtiles://" + public_url(doc["public_base_url"], vector["object"]), "attribution": ATTRIBUTION}}, "Invalid style source")
    require(style["metadata"] == {"aos:profile": profile, "aos:basemap-version": vector["version"], "aos:basemap-sha256": vector["sha256"], "aos:label-mode": "hosted-glyphs", "aos:language-policy": "local-name", **({} if revision_one else {"aos:cartography-revision": CARTOGRAPHY_REVISION})}, "Invalid style metadata")
    require(isinstance(style["layers"], list) and bool(style["layers"]), "Missing style layers")
    seen = set()
    def check_fields(value, allowed):
        if isinstance(value, list):
            if value and value[0] == "get":
                require(len(value) == 2 and isinstance(value[1], str) and value[1] in allowed, "Style references undeclared property")
            for item in value:
                check_fields(item, allowed)
        elif isinstance(value, dict):
            for item in value.values():
                check_fields(item, allowed)
    for i, layer in enumerate(style["layers"]):
        require(isinstance(layer, dict) and isinstance(layer.get("id"), str) and layer["id"] not in seen, "Invalid or duplicate style layer")
        seen.add(layer["id"])
        if i == 0:
            require(layer["id"] == "background" and layer.get("type") == "background" and set(layer) == {"id", "type", "paint"}, "Invalid background layer")
            continue
        require(set(layer) <= {"id", "type", "source", "source-layer", "paint", "layout", "minzoom", "filter"}, "Unsupported style layer field")
        require(layer.get("type") in ("fill", "line", "symbol", "fill-extrusion") and layer.get("source") == "basemap" and isinstance(layer.get("source-layer"), str) and layer["source-layer"] in vector["layers"], "Invalid geographic layer")
        check_fields(layer, vector["layers"][layer["source-layer"]])
        if layer["type"] == "symbol":
            require(layer.get("layout", {}).get("text-font") == [pack["provenance"]["fontstack"]], "Invalid style fontstack")
            if "icon-image" in layer["layout"]:
                icon = layer["layout"]["icon-image"]
                if isinstance(icon, list):
                    require(len(icon) >= 5 and len(icon) % 2 == 1 and icon[0] == "match" and all(isinstance(x, str) and x in assets.ICONS for x in icon[3::2] + [icon[-1]]), "Invalid sprite icon expression")
                else:
                    require(isinstance(icon, str) and icon in assets.ICONS, "Unknown sprite icon")
        if layer["type"] == "fill-extrusion":
            require(layer["id"] == BUILDING_3D_LAYER and buildings_3d_declared(vector), "Undeclared 3D building layer")
    require((BUILDING_3D_LAYER in seen) == buildings_3d_declared(vector), "3D layer capability mismatch")
    # The extrusion is a safety-sensitive opt-in contract: validate its exact
    # generated rules instead of accepting arbitrary heights or visibility.
    generator = generate_style_v1 if revision_one else generate_style
    expected = generator(profile, vector, public_url(doc["public_base_url"], vector["object"]), asset_base, pack["provenance"]["fontstack"])
    require(style == expected, "Style differs from canonical cartography")
    require({"water", "place-labels", "road-primary"} <= seen, "Required style layers absent")
    return style


def build_release(path: Path, dataset_version: str, public_base_url: str, glyph_dir: Path, terrain_dir: Path | None = None, imagery_dir: Path | None = None, *, global_required=True):
    base = normalize_base(public_base_url)
    checksum, size = file_identity(path)
    with path.open("rb") as stream:
        probe = stream.read(PROBE_BYTES)
        header = inspect_header(probe, size, global_required=global_required)
        layers = read_vector_layers(stream, probe)
    vector = {"version": version(dataset_version), "format": "pmtiles", "schema": "openmaptiles", "object": vector_key(dataset_version, checksum), "sha256": checksum, "probe_sha256": sha(probe), "bytes": size, "attribution": "© OpenStreetMap contributors", "layers": layers, **header}
    pack, files = assets.build_pack(glyph_dir, parse_json)
    terrain = None
    if terrain_dir is not None:
        from maps_terrain_collection import import_collection
        terrain = import_collection(terrain_dir)
    imagery = None
    if imagery_dir is not None:
        from maps_imagery_collection import import_collection
        imagery = import_collection(imagery_dir)
    styles = {profile: canonical(generate_release_style(profile, vector, base, pack, terrain, imagery)) for profile in profiles(terrain, imagery)}
    descriptors = {profile: {"object": style_key(profile, sha(raw)), "sha256": sha(raw), "bytes": len(raw), "label_mode": "none" if profile == "satellite" else "hosted-glyphs"} for profile, raw in styles.items()}
    payload = {"schema_version": SCHEMA_VERSION, "public_base_url": base, "datasets": {"vector": vector, **({"terrain": terrain} if terrain is not None else {}), **({"imagery": imagery} if imagery is not None else {})}, "map_types": map_types(terrain, imagery), "styles": descriptors, "assets": pack, "capabilities": capabilities(vector, terrain, imagery)}
    doc = validate_manifest({**payload, "release_id": sha(canonical(payload))})
    require(len(canonical(doc)) <= MAX_JSON, "Manifest exceeds size limit")
    for profile, raw in styles.items():
        validate_style(raw, doc, profile)
    return doc, styles, files


def error_code(exc):
    return getattr(exc, "response", {}).get("Error", {}).get("Code", "")


class Store:
    def __init__(self, client, bucket):
        self.client = client
        self.bucket = bucket

    def head(self, key):
        try:
            return self.client.head_object(Bucket=self.bucket, Key=key)
        except Exception as exc:
            if error_code(exc) in ("404", "NoSuchKey", "NotFound"):
                return None
            raise

    def read(self, key, *, limit=MAX_JSON):
        response = self.client.get_object(Bucket=self.bucket, Key=key)
        body = response["Body"]
        try:
            data = body.read(limit + 1)
            require(len(data) <= limit, "Object exceeds size limit")
            return data
        finally:
            body.close()

    def put_immutable(self, key, data, content_type):
        # Retry/resume only if the exact existing bytes match; never overwrite.
        try:
            self.client.put_object(Bucket=self.bucket, Key=key, Body=data, ContentType=content_type, CacheControl=IMMUTABLE_CACHE, IfNoneMatch="*")
        except Exception as exc:
            if error_code(exc) not in ("412", "PreconditionFailed") or self.read(key, limit=max(MAX_JSON, len(data))) != data:
                raise

    def upload_vector(self, path, vector):
        key = vector["object"]
        size = vector["bytes"]
        existing = self.head(key)
        if existing is not None:
            require(existing["ContentLength"] == size and existing.get("Metadata", {}).get("sha256") == vector["sha256"], "Immutable vector collision")
            return
        args = {"Bucket": self.bucket, "Key": key}
        headers = {"ContentType": "application/vnd.pmtiles", "CacheControl": IMMUTABLE_CACHE, "Metadata": {"sha256": vector["sha256"]}}
        if size <= CHUNK:
            with path.open("rb") as stream:
                self.client.put_object(**args, **headers, Body=stream, ContentLength=size, IfNoneMatch="*")
            return
        part_size = max(CHUNK, (size + 9999) // 10000)
        upload = self.client.create_multipart_upload(**args, **headers)["UploadId"]
        try:
            parts = []
            with path.open("rb") as stream:
                while data := stream.read(part_size):
                    number = len(parts) + 1
                    result = self.client.upload_part(**args, UploadId=upload, PartNumber=number, Body=data)
                    parts.append({"PartNumber": number, "ETag": result["ETag"]})
            self.client.complete_multipart_upload(**args, UploadId=upload, MultipartUpload={"Parts": parts}, IfNoneMatch="*")
        except BaseException:
            self.client.abort_multipart_upload(**args, UploadId=upload)
            raise

    def verify_vector(self, vector):
        response = self.client.get_object(Bucket=self.bucket, Key=vector["object"])
        body = response["Body"]
        h = hashlib.sha256()
        size = 0
        try:
            while chunk := body.read(CHUNK):
                size += len(chunk)
                require(size <= vector["bytes"], "Remote vector exceeds declared size")
                h.update(chunk)
        finally:
            body.close()
        require(size == vector["bytes"] and h.hexdigest() == vector["sha256"], "Remote vector integrity mismatch")

    def activate(self, doc, expected_etag):
        require(isinstance(expected_etag, str) and (expected_etag == "absent" or re.fullmatch(r'"[A-Za-z0-9-]+"', expected_etag)), "Supply the exact quoted current ETag or absent")
        condition = {"IfNoneMatch": "*"} if expected_etag == "absent" else {"IfMatch": expected_etag}
        self.client.put_object(Bucket=self.bucket, Key=POINTER, Body=canonical(pointer_for(doc)), ContentType="application/json", CacheControl=POINTER_CACHE, **condition)


def normalize_base(base):
    try:
        return normalize_public_base(base)
    except ValueError as exc:
        raise ReleaseError(str(exc)) from exc


def public_url(base, key):
    base = normalize_base(base)
    asset_match = re.fullmatch(r"basemap/assets/[a-f0-9]{64}/(.+)", key)
    if asset_match:
        path = asset_match[1]
        glyph = re.fullmatch(r"glyphs/([^/]+)/([0-9]+-[0-9]+)\.pbf", path)
        require(path in assets.SPRITES or path == "NOTICE.txt" or (glyph and assets.stack_name(glyph[1]) and glyph[2] in assets.RANGES), "Invalid public asset key")
        return base + "/" + quote(key.removeprefix("basemap/"), safe="/@")
    require(key == POINTER or re.fullmatch(r"basemap/releases/[a-f0-9]{64}/manifest\.json", key) or re.fullmatch(r"basemap/vector/[A-Za-z0-9_-]+/[a-f0-9]{64}/world\.pmtiles", key) or re.fullmatch(r"basemap/elevation/[A-Za-z0-9_-]+/[a-f0-9]{64}/(?:dem|contours)\.pmtiles", key) or re.fullmatch(r"basemap/imagery/[A-Za-z0-9_-]+/[a-f0-9]{64}/imagery\.pmtiles", key) or re.fullmatch(r"basemap/styles/[a-f0-9]{64}/(?:(?:default|navigation|terrain|hybrid)-(?:light|dark)|satellite)\.json", key), "Invalid public object key")
    return base + "/" + key.removeprefix("basemap/")


def publish(store, path, dataset_version, public_base_url, glyph_dir, terrain_dir=None, imagery_dir=None, *, global_required=True, coverage_report=None):
    # Bind the sampling evidence to the local archive used to compute the release
    # descriptor. Detect ordinary replacement or modification during preparation.
    def identity():
        st = path.stat()
        return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns

    before = identity()
    doc, styles, files = build_release(path, dataset_version, public_base_url, glyph_dir, terrain_dir, imagery_dir, global_required=global_required)
    if global_required:
        from maps_vector import inspect_global_coverage
        report = inspect_global_coverage(path)
        if not report["passed"]:
            raise ReleaseError("Global tile coverage sample failed: " + "; ".join(report["failures"]))
        if coverage_report is not None:
            coverage_report.update(report, vector_sha256=doc["datasets"]["vector"]["sha256"])
    require(identity() == before, "Vector changed during release preparation")
    store.upload_vector(path, doc["datasets"]["vector"])
    if terrain_dir is not None:
        from maps_terrain_collection import archive_paths
        for local, descriptor in archive_paths(terrain_dir, doc["datasets"]["terrain"]):
            require(file_identity(local) == (descriptor["sha256"], descriptor["bytes"]), "Terrain changed after validation")
            store.upload_vector(local, descriptor)
    if imagery_dir is not None:
        from maps_imagery_collection import archive_paths
        for local, descriptor in archive_paths(imagery_dir, doc["datasets"]["imagery"]):
            require(file_identity(local) == (descriptor["sha256"], descriptor["bytes"]), "Imagery changed after validation")
            store.upload_vector(local, descriptor)
    for path, raw in files.items():
        store.put_immutable(assets.asset_key(doc["assets"], path), raw, assets.mime(path))
    for profile, raw in styles.items():
        store.put_immutable(doc["styles"][profile]["object"], raw, "application/json")
    store.put_immutable(manifest_key(doc["release_id"]), canonical(doc), "application/json")
    return doc


def load_release(store, release_id):
    raw = store.read(manifest_key(release_id))
    doc = validate_manifest(parse_json(raw))
    require(doc["release_id"] == release_id and raw == canonical(doc), "Stored manifest identity mismatch")
    return doc


def activate_release(store, release_id, expected_etag, verify_public, *, global_required=True):
    doc = load_release(store, release_id)
    validate_vector_bounds(doc["datasets"]["vector"]["bounds_e7"], global_required=global_required)
    store.verify_vector(doc["datasets"]["vector"])
    if "terrain" in doc["datasets"]:
        from maps_terrain_collection import datasets
        for terrain in datasets(doc["datasets"]["terrain"]):
            for descriptor in terrain["archives"].values():
                store.verify_vector(descriptor)
    if "imagery" in doc["datasets"]:
        from maps_imagery_collection import datasets
        for imagery in datasets(doc["datasets"]["imagery"]):
            store.verify_vector(imagery["archive"])
    for profile, descriptor in doc["styles"].items():
        validate_style(store.read(descriptor["object"]), doc, profile)
    pack = doc["assets"]
    for path, descriptor in pack["files"].items():
        assets.validate_file(pack, path, store.read(assets.asset_key(pack, path), limit=descriptor["bytes"]))
    verify_public(doc)
    store.activate(doc, expected_etag)
    return doc


class PublicOrigin:
    def __init__(self, base, origin, timeout=15, session=None, *, global_required=True):
        require(type(global_required) is bool, "Invalid vector coverage policy")
        self.global_required = global_required
        require(isinstance(origin, str) and bool(origin), "MAPS_WEB_ORIGIN is required for CORS verification")
        self.base, self.origin, self.timeout = normalize_base(base), origin, timeout
        if session is None:
            import requests

            session = requests.Session()
        self.session = session

    def get(self, key, *, byte_range=None, limit=MAX_JSON):
        headers = {"Origin": self.origin, "Accept-Encoding": "identity", "Cache-Control": "no-cache"}
        if byte_range:
            headers["Range"] = byte_range
        response = self.session.get(public_url(self.base, key), headers=headers, timeout=self.timeout, allow_redirects=False, stream=True)
        try:
            require(response.status_code == (206 if byte_range else 200), f"Unexpected public HTTP status {response.status_code}")
            require(response.headers.get("Access-Control-Allow-Origin") in ("*", self.origin), "Public CORS rejected")
            require(response.headers.get("Content-Encoding", "identity") == "identity", "Unexpected content encoding")
            limit = PROBE_BYTES if byte_range else limit
            data = bytearray()
            for chunk in response.iter_content(chunk_size=8192):
                data.extend(chunk)
                require(len(data) <= limit, "Public response exceeds size limit")
            return bytes(data), response.headers
        finally:
            response.close()

    def verify(self, doc):
        validate_manifest(doc)
        validate_vector_bounds(doc["datasets"]["vector"]["bounds_e7"], global_required=self.global_required)
        require(doc["public_base_url"] == self.base, "Release public base differs from verifier")
        manifest, headers = self.get(manifest_key(doc["release_id"]))
        require(manifest == canonical(doc), "Public manifest differs from canonical release")
        require(headers.get("Content-Type", "").split(";", 1)[0].lower() == "application/json", "Incorrect manifest MIME type")
        for profile, descriptor in doc["styles"].items():
            raw, style_headers = self.get(descriptor["object"])
            require(style_headers.get("Content-Type", "").split(";", 1)[0].lower() == "application/json", "Incorrect style MIME type")
            validate_style(raw, doc, profile)
        pack = doc["assets"]
        for path, descriptor in pack["files"].items():
            raw, asset_headers = self.get(assets.asset_key(pack, path), limit=descriptor["bytes"])
            require(asset_headers.get("Content-Type", "").split(";", 1)[0].lower() == assets.mime(path), "Incorrect public asset MIME type")
            assets.validate_file(pack, path, raw)
        vector = doc["datasets"]["vector"]
        data = self.verify_range(vector)
        metadata = inspect_header(data, vector["bytes"], global_required=self.global_required)
        require(all(vector[k] == val for k, val in metadata.items()), "Public PMTiles header differs from manifest")
        if "terrain" in doc["datasets"]:
            from maps_terrain import inspect_header as terrain_header
            from maps_terrain_collection import datasets
            for terrain in datasets(doc["datasets"]["terrain"]):
                for kind, descriptor in terrain["archives"].items():
                    terrain_header(self.verify_range(descriptor), descriptor["bytes"], kind, terrain["coverage"])

        if "imagery" in doc["datasets"]:
            from maps_imagery import inspect_header as imagery_header
            from maps_imagery_collection import datasets
            for imagery in datasets(doc["datasets"]["imagery"]):
                descriptor = imagery["archive"]
                imagery_header(self.verify_range(descriptor), descriptor["bytes"], imagery["coverage"])

    def verify_range(self, vector):
        end = min(PROBE_BYTES, vector["bytes"]) - 1
        data, headers = self.get(vector["object"], byte_range=f"bytes=0-{end}")
        require(headers.get("Content-Range") == f"bytes 0-{end}/{vector['bytes']}", "Incorrect public Content-Range")
        require(headers.get("Accept-Ranges", "").lower() == "bytes", "Public byte ranges unavailable")
        exposed = {header.strip().lower() for header in headers.get("Access-Control-Expose-Headers", "").split(",")}
        require("*" in exposed or {"content-range", "etag"} <= exposed, "Public range headers are not exposed to browser clients")
        require(bool(headers.get("ETag")), "Public range ETag is missing")
        require(headers.get("Content-Type", "").split(";", 1)[0].lower() in ("application/vnd.pmtiles", "application/octet-stream"), "Incorrect PMTiles MIME type")
        require(len(data) == end + 1, "Incomplete public range")
        require(sha(data) == vector["probe_sha256"], "Public range integrity mismatch")
        return data

    def verify_active(self):
        data, headers = self.get(POINTER)
        require(headers.get("Content-Type", "").split(";", 1)[0].lower() == "application/json", "Incorrect pointer MIME type")
        pointer = validate_pointer(parse_json(data))
        raw, _ = self.get(pointer["manifest"])
        require(sha(raw) == pointer["sha256"], "Active manifest checksum mismatch")
        doc = validate_manifest(parse_json(raw))
        require(doc["release_id"] == pointer["release_id"], "Active release identity mismatch")
        self.verify(doc)
        return doc
