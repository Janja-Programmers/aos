"""Bounded, offline PMTiles v3 / MVT attribute sampler.

Reads explicitly selected XYZ tiles; no network, no extraction, no geometry
rendering. Sample evidence is not an archive-wide integrity or coverage proof.
"""
from __future__ import annotations

import bisect
import gzip
import hashlib
import io
import math
import struct
from pathlib import Path

from maps_release import ReleaseError, file_identity, inspect_header, read_vector_layers, require
from maps_cartography import MAX_BUILDING_HEIGHT, ROAD_GROUPS, NAME_FIELDS, classify_poi

MAX_BLOCK = 8 * 1024 * 1024
MAX_ENTRIES = 100_000
MAX_SAMPLES = 32


def varint(data, pos):
    value = 0
    for shift in range(0, 70, 7):
        require(pos < len(data), "Truncated vector varint")
        byte = data[pos]
        pos += 1
        value |= (byte & 127) << shift
        if byte < 128:
            require(value < 2**64, "Vector varint overflow")
            return value, pos
    raise ReleaseError("Vector varint overflow")


def unpack_block(raw, compression):
    require(0 < len(raw) <= MAX_BLOCK, "Invalid vector block size")
    if compression == 2:
        try:
            with gzip.GzipFile(fileobj=io.BytesIO(raw)) as stream:
                raw = stream.read(MAX_BLOCK + 1)
        except (OSError, EOFError) as exc:
            raise ReleaseError("Invalid compressed vector block") from exc
    else:
        require(compression == 1, "Unsupported vector compression (require none or gzip)")
    require(len(raw) <= MAX_BLOCK, "Decoded vector block exceeds limit")
    return raw


def tile_id(z, x, y):
    require(type(z) is int and 0 <= z <= 30 and all(type(v) is int and 0 <= v < 2**z for v in (x, y)), "Invalid XYZ tile")
    n = 1 << z
    d = 0
    # Hilbert index, with the zoom-level offset defined by PMTiles v3.
    s = n >> 1
    while s:
        rx, ry = int(bool(x & s)), int(bool(y & s))
        d += s * s * ((3 * rx) ^ ry)
        if not ry:
            if rx:
                x, y = n - 1 - x, n - 1 - y
            x, y = y, x
        s >>= 1
    return ((1 << (2 * z)) - 1) // 3 + d


def directory(raw):
    count, pos = varint(raw, 0)
    require(0 < count <= MAX_ENTRIES, "Invalid directory entry count")
    columns = []
    for _ in range(4):
        col = []
        for _ in range(count):
            value, pos = varint(raw, pos)
            col.append(value)
        columns.append(col)
    require(pos == len(raw), "Unexpected directory trailing bytes")
    entries = []
    tid = 0
    for i, (delta, run, length, stored) in enumerate(zip(*columns, strict=True)):
        tid += delta
        require((i == 0 or delta > 0) and length > 0, "Invalid directory ordering or length")
        require(stored > 0 or i > 0, "Invalid initial directory offset")
        offset = stored - 1 if stored else entries[-1][2] + entries[-1][3]
        if entries:
            previous = entries[-1]
            require(previous[0] + previous[1] <= tid, "Overlapping directory runs")
        entries.append((tid, run, offset, length))
    return entries


def protobuf(raw):
    pos = 0
    while pos < len(raw):
        key, pos = varint(raw, pos)
        field, wire = key >> 3, key & 7
        require(field > 0 and wire in (0, 1, 2, 5), "Invalid MVT protobuf field")
        if wire == 0:
            value, pos = varint(raw, pos)
        else:
            length = 8 if wire == 1 else 4 if wire == 5 else None
            if length is None:
                length, pos = varint(raw, pos)
            require(length <= len(raw) - pos, "Truncated MVT protobuf field")
            value = raw[pos:pos + length]
            pos += length
        yield field, wire, value


def text(raw):
    try:
        return raw.decode("utf-8")
    except UnicodeError as exc:
        raise ReleaseError("Invalid MVT UTF-8") from exc


def mvt_value(raw):
    parts = list(protobuf(raw))
    require(len(parts) == 1, "Invalid MVT value")
    field, wire, val = parts[0]
    if (field, wire) == (1, 2):
        return text(val)
    if (field, wire) in ((2, 5), (3, 1)):
        return struct.unpack("<f" if field == 2 else "<d", val)[0]
    if (field, wire) == (4, 0):
        return val - 2**64 if val >= 2**63 else val
    if (field, wire) == (5, 0):
        return val
    if (field, wire) == (6, 0):
        return (val >> 1) ^ -(val & 1)
    if (field, wire) == (7, 0):
        require(val in (0, 1), "Invalid MVT boolean")
        return bool(val)
    raise ReleaseError("Unknown MVT value type")


def tags(raw):
    pos = 0
    while pos < len(raw):
        value, pos = varint(raw, pos)
        yield value


def numeric(value):
    return type(value) in (int, float) and math.isfinite(value)


def building_status(props, geometry):
    if geometry != 3:
        return "non_polygon"
    hidden = props.get("hide_3d", False)
    if hidden is True or (numeric(hidden) and hidden == 1) or (isinstance(hidden, str) and hidden.lower() in ("true", "1", "yes")):
        return "hidden_outline"
    height, base = props.get("render_height"), props.get("render_min_height", 0)
    if not numeric(height) or not numeric(base) or not 0 <= base < height <= MAX_BUILDING_HEIGHT:
        return "missing_or_invalid_height"
    return "extrudable"


def polygon_commands_valid(raw):
    """Check MVT ring command structure and nonzero signed area; not topology."""
    commands = iter(tags(raw))
    x = y = 0
    exterior = False
    rings = 0
    while (move := next(commands, None)) is not None:
        if move != 9:
            return False
        dx, dy = next(commands, None), next(commands, None)
        if dx is None or dy is None or max(dx, dy) >= 2**32:
            return False
        x += (dx >> 1) ^ -(dx & 1)
        y += (dy >> 1) ^ -(dy & 1)
        start_x, start_y = x, y
        line = next(commands, 0)
        count = line >> 3
        if line & 7 != 2 or count < 2:
            return False
        area = 0
        for _ in range(count):
            dx, dy = next(commands, None), next(commands, None)
            if dx is None or dy is None or max(dx, dy) >= 2**32:
                return False
            nx, ny = x + ((dx >> 1) ^ -(dx & 1)), y + ((dy >> 1) ^ -(dy & 1))
            if (nx, ny) == (x, y):
                return False
            area += x * ny - nx * y
            x, y = nx, ny
        if (x, y) == (start_x, start_y) or next(commands, None) != 15:
            return False
        area += x * start_y - start_x * y
        if not area or (area < 0 and not exterior):
            return False
        exterior = exterior or area > 0
        rings += 1
    return rings > 0 and exterior


def summarize_mvt(raw, *, building_geometry=False):
    """Report counts, fields, classes and height validity; never return feature IDs/geometry."""
    summary = {}
    for field, wire, layer in protobuf(raw):
        if (field, wire) != (3, 2):
            continue
        name = None
        keys, values, features = [], [], []
        for f, w, value in protobuf(layer):
            if (f, w) == (1, 2):
                require(name is None, "Duplicate MVT layer name field")
                name = text(value)
            elif (f, w) == (2, 2):
                features.append(value)
            elif (f, w) == (3, 2):
                keys.append(text(value))
            elif (f, w) == (4, 2):
                values.append(mvt_value(value))
        require(bool(name) and name not in summary, "Missing or duplicate MVT layer")
        require(len(keys) == len(set(keys)), "Duplicate MVT keys")
        used, classes = set(), {}
        named = referenced = classified = polygons = 0
        geometry_counts = {}
        counts = {k: 0 for k in ("extrudable", "hidden_outline", "missing_or_invalid_height", "non_polygon")}
        valid_rings = invalid_rings = 0
        for feature in features:
            indices, geometry, commands = [], 0, []
            for f, w, value in protobuf(feature):
                if (f, w) == (2, 2):
                    indices.extend(tags(value))
                elif (f, w) == (2, 0):
                    indices.append(value)
                elif (f, w) == (3, 0):
                    geometry = value
                elif building_geometry and name == "building" and (f, w) == (4, 2):
                    commands.append(value)
            require(len(indices) % 2 == 0, "Invalid MVT tag pairs")
            props = {}
            for k, v in zip(indices[::2], indices[1::2], strict=True):
                require(k < len(keys) and v < len(values) and keys[k] not in props, "Invalid MVT tag index")
                props[keys[k]] = values[v]
            used.update(props)
            geometry_counts[str(geometry)] = geometry_counts.get(str(geometry), 0) + 1
            named += any(isinstance(props.get(k), str) and props[k].strip() for k in NAME_FIELDS)
            referenced += isinstance(props.get('ref'), str) and bool(props['ref'].strip())
            classified += name == 'poi' and classify_poi(props) is not None
            polygons += geometry == 3
            if name == "building":
                status = building_status(props, geometry)
                counts[status] += 1
                if building_geometry and status == "extrudable":
                    if commands and polygon_commands_valid(b"".join(commands)):
                        valid_rings += 1
                    else:
                        invalid_rings += 1
            if name == "transportation":
                cls = props.get("class")
                if isinstance(cls, str):
                    classes[cls] = classes.get(cls, 0) + 1
        record = {"features": len(features), "observed_fields": sorted(used),
                  "named_features": named, "referenced_features": referenced,
                  "geometry_types": geometry_counts, "polygon_features": polygons}
        if name == "poi":
            record["classified_features"] = classified
        if name == "building":
            record["building_status"] = counts
            if building_geometry:
                record["extrusion_geometry"] = {"valid_ring_commands": valid_rings, "invalid_ring_commands": invalid_rings}
        if name == "transportation":
            known = {cls for _, group, *_ in ROAD_GROUPS for cls in group} | {"rail", "transit", "path", "footway", "pedestrian", "steps", "cycleway", "ferry"}
            record["road_classes"] = classes
            record["unclassified_road_values"] = sorted(set(classes) - known)
        summary[name] = record
    require(bool(summary), "MVT contains no layers")
    return summary


class Archive:
    def __init__(self, stream, size, *, global_required=True):
        self.stream = stream
        self.size = size
        probe = stream.read(16384)
        self.header = inspect_header(probe, size, global_required=global_required)
        self.layers = read_vector_layers(stream, probe)
        self.sections = struct.unpack_from("<8Q", probe, 8)
        self.internal, self.tile_compression = probe[97:99]
        require(self.internal in (1, 2) and self.tile_compression in (1, 2), "Unsupported vector compression (require none or gzip)")
        occupied = sorted((off, off + length) for off, length in zip(self.sections[::2], self.sections[1::2], strict=True) if length)
        require(all(a[1] <= b[0] for a, b in zip(occupied, occupied[1:])), "Overlapping PMTiles sections")
        self.root = self.read_directory(*self.sections[:2])

    def read_block(self, offset, length, compression):
        require(0 < length <= MAX_BLOCK and 127 <= offset <= self.size - length, "Invalid vector block range")
        self.stream.seek(offset)
        raw = self.stream.read(length)
        require(len(raw) == length, "Truncated vector block")
        return unpack_block(raw, compression)

    def read_directory(self, offset, length):
        return directory(self.read_block(offset, length, self.internal))

    def sample(self, z, x, y, *, building_geometry=False):
        tid = tile_id(z, x, y)
        require(self.header["min_zoom"] <= z <= self.header["max_zoom"], "Sample zoom outside archive range")
        entries = self.root
        visited = set()
        for _ in range(4):
            idx = bisect.bisect_right(entries, (tid, 2**64, 2**64, 2**64)) - 1
            if idx < 0:
                return None
            first, run, offset, length = entries[idx]
            if run:
                if tid >= first + run:
                    return None
                start, span = self.sections[6:8]
                require(offset + length <= span, "Tile outside tile-data section")
                raw = self.read_block(start + offset, length, self.tile_compression)
                return {"compressed_bytes": length, "decoded_sha256": hashlib.sha256(raw).hexdigest(), "layers": summarize_mvt(raw, building_geometry=building_geometry)}
            start, span = self.sections[4:6]
            require(offset + length <= span and (offset, length) not in visited, "Invalid leaf directory range or cycle")
            visited.add((offset, length))
            entries = self.read_directory(start + offset, length)
        raise ReleaseError("Vector directory nesting exceeds limit")


def inspect_samples(path: Path, samples, *, global_required=True, building_geometry=False):
    require(len(samples) <= MAX_SAMPLES and len(set(samples)) == len(samples), "Require at most 32 distinct XYZ samples")
    with path.open("rb") as stream:
        import os
        size = os.fstat(stream.fileno()).st_size
        archive = Archive(stream, size, global_required=global_required)
        records = [{"xyz": list(xyz), "tile": archive.sample(*xyz, building_geometry=building_geometry)} for xyz in samples]
    return {"scope": "sampled_attributes_only" if samples else "metadata_and_root_only", "archive_bytes": size, "header": archive.header,
            "root_entries": len(archive.root),
            "declared_layers": archive.layers, "samples": records}


# Fixed independent urban anchors across six inhabited continents. Three zooms
# check overview labels, regional roads and actual high-zoom urban detail.
GLOBAL_ANCHORS = (
    ("Africa", "Nairobi", -1.2864, 36.8172),
    ("Africa", "Cape Town", -33.9249, 18.4241),
    ("Africa", "Cairo", 30.0444, 31.2357),
    ("Europe", "London", 51.5074, -.1278),
    ("Asia", "Tokyo", 35.6762, 139.6503),
    ("North America", "New York", 40.7128, -74.0060),
    ("South America", "Sao Paulo", -23.5505, -46.6333),
    ("Oceania", "Sydney", -33.8688, 151.2093),
)
GLOBAL_ZOOMS = (6, 10, 14)


def xyz_at(z, lat, lon):
    n = 1 << z
    return (z, int((lon + 180) / 360 * n),
            int((1 - math.asinh(math.tan(math.radians(lat))) / math.pi) / 2 * n))


def global_sample_plan():
    return [(continent, city, xyz_at(z, lat, lon))
            for continent, city, lat, lon in GLOBAL_ANCHORS for z in GLOBAL_ZOOMS]


def inspect_global_coverage(path):
    plan = global_sample_plan()
    report = inspect_samples(path, [xyz for _, _, xyz in plan])
    failures, urban_hashes = [], set()
    for record, (continent, city, xyz) in zip(report["samples"], plan, strict=True):
        record.update(continent=continent, city=city)
        tile = record["tile"]
        z = xyz[0]
        missing = []
        if tile is None:
            missing.append("missing tile")
        else:
            layers = tile["layers"]
            if z == 6 and not layers.get("place", {}).get("named_features"):
                missing.append("named overview place")
            if z >= 10:
                roads = layers.get("transportation", {}).get("road_classes", {})
                if not any(roads.get(cls, 0) for _, group, *_ in ROAD_GROUPS for cls in group):
                    missing.append("classified road")
            if z == 14:
                if not layers.get("building", {}).get("polygon_features"):
                    missing.append("building polygon")
                poi = layers.get("poi", {})
                if not poi.get("classified_features") or not poi.get("named_features"):
                    missing.append("classified and named POI evidence")
                names = layers.get("transportation_name", {})
                if not (names.get("named_features") or names.get("referenced_features")):
                    missing.append("road label or reference")
                if tile["decoded_sha256"] in urban_hashes:
                    missing.append("duplicate urban tile payload")
                urban_hashes.add(tile["decoded_sha256"])
        record["missing"] = missing
        if missing:
            failures.append(f"{city} z{z}: {', '.join(missing)}")
    report.update(scope="global_sampled_coverage", passed=not failures, failures=failures,
                  policy="urban-anchors-v1", continents=sorted({c for c, *_ in GLOBAL_ANCHORS}))
    return report


def inspect_building_coverage(path):
    """Independent target-host 3D admission evidence, bound to exact archive bytes."""
    def identity():
        st = path.stat()
        return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns

    require(path.is_file() and not path.is_symlink(), "Unsafe vector archive")
    before = identity()
    plan = [(continent, city, xyz) for continent, city, xyz in global_sample_plan() if xyz[0] == 14]
    report = inspect_samples(path, [xyz for _, _, xyz in plan], building_geometry=True)
    failures, hashes = [], set()
    for record, (continent, city, _) in zip(report["samples"], plan, strict=True):
        record.update(continent=continent, city=city)
        tile = record["tile"]
        if not tile:
            failures.append(city + ": missing urban tile")
            continue
        geometry = tile["layers"].get("building", {}).get("extrusion_geometry", {})
        if not geometry.get("valid_ring_commands"):
            failures.append(city + ": no eligible building with valid ring commands")
        if geometry.get("invalid_ring_commands"):
            failures.append(city + ": invalid eligible building ring commands")
        if tile["decoded_sha256"] in hashes:
            failures.append(city + ": duplicate urban tile payload")
        hashes.add(tile["decoded_sha256"])
    if not {"render_height", "render_min_height"} <= set(report["declared_layers"].get("building", [])):
        failures.append("Missing declared building height fields")
    checksum, size = file_identity(path)
    require(identity() == before and size == report["archive_bytes"], "Vector changed during 3D inspection")
    report.update(scope="sampled_building_height_and_ring_commands", policy="urban-buildings-v1",
                  passed=not failures, failures=failures, vector_sha256=checksum)
    return report
