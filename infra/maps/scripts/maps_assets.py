"""Deterministic AOS sprite generation and validation of licensed SDF glyph inputs.

Font rasterization is an upstream build step; this module never downloads fonts.
All assets are immutable and bound to a release by a complete file inventory.
"""
from __future__ import annotations

from functools import lru_cache

import hashlib
import json
import math
import re
import struct
import zlib
from pathlib import Path
from urllib.parse import urlsplit

MAX_ASSET = 2 * 1024 * 1024
MAX_PACK = 96 * 1024 * 1024
RANGES = tuple(f"{i}-{i+255}" for i in range(0, 65536, 256))
SPRITES = ("sprite.json", "sprite.png", "sprite@2x.json", "sprite@2x.png")
# Original geometric pictograms, not third-party artwork. Coordinates in a 24px cell.
ICONS = {
    "poi": ("#667085", [(10, 10, 14, 10), (12, 10, 12, 16)], [(12, 7, 1.2)]),
    "food": ("#A65C24", [(8, 6, 8, 12), (11, 6, 11, 12), (8, 12, 11, 12), (9.5, 12, 9.5, 18), (16, 6, 16, 18), (16, 6, 14, 12), (14, 12, 16, 12)], []),
    "shop": ("#3465A4", [(7, 9, 17, 9), (7, 9, 8, 18), (17, 9, 16, 18), (8, 18, 16, 18), (10, 9, 10, 6), (10, 6, 14, 6), (14, 6, 14, 9)], []),
    "health": ("#B83C40", [(12, 6, 12, 18), (6, 12, 18, 12)], []),
    "education": ("#596C82", [(5, 10, 12, 6), (12, 6, 19, 10), (19, 10, 12, 14), (12, 14, 5, 10), (8, 12, 8, 16), (8, 16, 16, 16), (16, 16, 16, 12)], []),
    "transport": ("#496B94", [(7, 6, 17, 6), (17, 6, 17, 16), (17, 16, 7, 16), (7, 16, 7, 6), (7, 12, 17, 12)], [(9, 18, 1.2), (15, 18, 1.2)]),
    "park": ("#3F8051", [(12, 5, 6, 13), (6, 13, 9, 13), (9, 13, 6, 17), (6, 17, 18, 17), (18, 17, 15, 13), (15, 13, 18, 13), (18, 13, 12, 5), (12, 17, 12, 20)], []),
    "lodging": ("#785E9B", [(6, 6, 6, 18), (6, 15, 18, 15), (18, 18, 18, 11), (18, 11, 10, 11), (10, 11, 10, 15)], [(8, 10, 1.5)]),
    "fuel": ("#67717C", [(7, 6, 14, 6), (14, 6, 14, 18), (14, 18, 7, 18), (7, 18, 7, 6), (7, 11, 14, 11), (14, 13, 17, 13), (17, 13, 17, 9), (17, 9, 15, 7)], []),
    "bank": ("#67717C", [(5, 9, 12, 5), (12, 5, 19, 9), (5, 9, 19, 9), (7, 10, 7, 17), (12, 10, 12, 17), (17, 10, 17, 17), (5, 18, 19, 18)], []),
    "attraction": ("#785E9B", [(12, 5, 14, 10), (14, 10, 19, 10), (19, 10, 15, 13), (15, 13, 17, 18), (17, 18, 12, 15), (12, 15, 7, 18), (7, 18, 9, 13), (9, 13, 5, 10), (5, 10, 10, 10), (10, 10, 12, 5)], []),
    "shield-light": ("#ffffff", [], []),
    "shield-dark": ("#354352", [], []),
}
POI_MATCH = (
    (["restaurant", "cafe", "fast_food", "bar", "pub", "food"], "food"),
    (["shop", "grocery", "supermarket", "mall"], "shop"),
    (["hospital", "pharmacy", "clinic", "doctors", "health"], "health"),
    (["school", "college", "university", "education", "kindergarten"], "education"),
    (["bus", "railway", "bus_stop", "station", "aerodrome", "airport", "transportation"], "transport"),
    (["park", "garden", "playground"], "park"),
    (["lodging", "hotel", "motel", "hostel"], "lodging"),
    (["fuel"], "fuel"), (["bank", "atm"], "bank"),
    (["attraction", "museum", "monument", "artwork", "castle"], "attraction"),
)


class AssetError(ValueError):
    pass


def need(ok, message):
    if not ok:
        raise AssetError(message)


def canonical(value):
    return (json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False) + "\n").encode()


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def digest(value):
    return isinstance(value, str) and re.fullmatch(r"[a-f0-9]{64}", value) is not None


def stack_name(value):
    return isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9 _-]{0,79}", value) is not None and value == value.strip()


def read_bounded(path, limit=MAX_ASSET):
    need(path.is_file() and not path.is_symlink(), f"Missing or unsafe asset: {path.name}")
    with path.open("rb") as f:
        raw = f.read(limit + 1)
    need(0 < len(raw) <= limit, f"Invalid asset size: {path.name}")
    return raw


def png_chunk(kind, raw):
    return struct.pack(">I", len(raw)) + kind + raw + struct.pack(">I", zlib.crc32(kind + raw))


def distance_sq(x, y, segment):
    a, b, c, d = segment
    dx, dy = c-a, d-b
    t = max(0, min(1, ((x-a)*dx+(y-b)*dy)/(dx*dx+dy*dy)))
    return (x-a-t*dx)**2+(y-b-t*dy)**2


@lru_cache(maxsize=2)
def sprite_sheet(ratio):
    need(ratio in (1, 2), "Unsupported sprite pixel ratio")
    cell = 28 * ratio  # 2px transparent padding around each 24px icon
    width, height = 4*cell, math.ceil(len(ICONS)/4)*cell
    pixels = bytearray(width*height*4)
    index = {}
    for i, (name, (color, segments, dots)) in enumerate(ICONS.items()):
        x0, y0 = (i%4)*cell+2*ratio, (i//4)*cell+2*ratio
        index[name] = {"x": x0, "y": y0, "width": 24*ratio, "height": 24*ratio, "pixelRatio": ratio}
        rgb = tuple(bytes.fromhex(color[1:]))
        shield = name.startswith("shield-")
        if shield:
            # Stretch only the center; keep the border intact when fitting text.
            index[name].update({"stretchX": [[7*ratio, 17*ratio]], "stretchY": [[7*ratio, 17*ratio]],
                                "content": [4*ratio, 4*ratio, 20*ratio, 20*ratio]})
            border = (121, 137, 157) if name == "shield-light" else (151, 165, 182)
        for py in range(24*ratio):
            for px in range(24*ratio):
                # Four subpixel samples, straight alpha, no platform font dependency.
                n = white = edge = 0
                for sx, sy in ((.25,.25),(.25,.75),(.75,.25),(.75,.75)):
                    x, y = (px+sx)/ratio, (py+sy)/ratio
                    if shield:
                        # Rounded rectangle, with a one-pixel border.
                        qx, qy = max(abs(x-12)-7, 0), max(abs(y-12)-7, 0)
                        if qx*qx + qy*qy <= 4**2:
                            n += 1
                            if qx*qx + qy*qy > 3**2:
                                edge += 1
                    elif (x-12)**2+(y-12)**2 <= 11**2:
                        n += 1
                        if any(distance_sq(x,y,s) <= .9**2 for s in segments) or any((x-a)**2+(y-b)**2 <= r*r for a,b,r in dots):
                            white += 1
                if n:
                    offset = ((y0+py)*width+x0+px)*4
                    blend = (round((v*(n-edge)+b*edge)/n) for v, b in zip(rgb, border)) if shield else (round((v*(n-white)+255*white)/n) for v in rgb)
                    pixels[offset:offset+4] = bytes([*blend, round(255*n/4)])
    stride = width*4
    scan = b"".join(b"\0"+pixels[i:i+stride] for i in range(0,len(pixels),stride))
    png = b"\x89PNG\r\n\x1a\n" + png_chunk(b"IHDR", struct.pack(">IIBBBBB",width,height,8,6,0,0,0)) + png_chunk(b"IDAT",zlib.compress(scan,9)) + png_chunk(b"IEND",b"")
    return canonical(index), png


def sprite_files():
    files = {}
    for ratio, suffix in ((1, ""), (2, "@2x")):
        index, image = sprite_sheet(ratio)
        files[f"sprite{suffix}.json"] = index
        files[f"sprite{suffix}.png"] = image
    return files


def varint(data, pos):
    value = 0
    for shift in range(0, 70, 7):
        need(pos < len(data), "Truncated glyph protobuf")
        b = data[pos]; pos += 1
        value |= (b & 127) << shift
        if b < 128:
            need(value < 2**64, "Glyph protobuf integer overflow")
            return value, pos
    raise AssetError("Glyph protobuf integer overflow")


def fields(data):
    pos = 0
    while pos < len(data):
        tag, pos = varint(data, pos)
        field, wire = tag >> 3, tag & 7
        need(field > 0 and wire in (0, 2), "Unexpected glyph protobuf field")
        if wire == 0:
            val, pos = varint(data, pos)
        else:
            length, pos = varint(data, pos)
            need(length <= len(data)-pos, "Truncated glyph protobuf field")
            val = data[pos:pos+length]; pos += length
        yield field, val


def glyph_ids(raw, stack, span):
    """Validate MapLibre glyphs.proto v1 wire structure, range and SDF dimensions."""
    outer = iter(fields(raw))
    first_field = next(outer, None)
    need(first_field is not None and first_field[0] == 1 and isinstance(first_field[1], bytes) and next(outer, None) is None, "Expected exactly one glyph stack")
    header, glyphs = {}, []
    for key, value in fields(first_field[1]):
        need(key in (1,2,3) and isinstance(value, bytes), "Invalid glyph stack field")
        if key == 3:
            glyphs.append(value)
            need(len(glyphs) <= 256, "Too many glyphs in range")
        else:
            need(key not in header, "Duplicate glyph stack field")
            header[key] = value
    need(header == {1: stack.encode(), 2: span.encode()}, "Glyph stack or range mismatch")
    first, last = map(int, span.split("-"))
    ids = set()
    visible = set()
    for raw_glyph in glyphs:
        metrics = {}
        for key, value in fields(raw_glyph):
            need(key in range(1,8) and key not in metrics, "Invalid or duplicate glyph metric")
            need(isinstance(value, bytes) if key == 2 else type(value) is int and value < 2**32, "Invalid glyph metric wire type")
            metrics[key] = value
        need({1,3,4,5,6,7} <= metrics.keys(), "Missing glyph metrics")
        cp, w, h = metrics[1], metrics[3], metrics[4]
        need(first <= cp <= last and cp not in ids and not 0xD800 <= cp <= 0xDFFF, "Invalid or duplicate glyph codepoint")
        need(w <= 256 and h <= 256 and metrics[7] <= 512 and all(metrics[k] <= 1024 for k in (5,6)), "Glyph metrics exceed limits")
        bitmap = metrics.get(2, b"")
        if w and h:
            need(len(bitmap) == (w+6)*(h+6), "Invalid SDF bitmap size")
            if any(bitmap):
                visible.add(cp)
        else:
            need(not bitmap or len(bitmap) == (w+6)*(h+6), "Invalid blank glyph bitmap")
        ids.add(cp)
    if span == "0-255":
        need(set(map(ord,"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789")) <= visible, "Missing visible basic Latin glyphs")
    return ids


def validate_provenance(doc):
    need(isinstance(doc, dict) and set(doc) == {"fontstack", "generator", "sources"}, "Invalid glyph provenance fields")
    need(stack_name(doc["fontstack"]), "Invalid fontstack name")
    need(isinstance(doc["generator"], str) and 1 <= len(doc["generator"]) <= 200 and doc["generator"].isprintable(), "Generator identity/version required")
    sources = doc["sources"]
    need(isinstance(sources, list) and 1 <= len(sources) <= 32, "Font source provenance required")
    for s in sources:
        need(isinstance(s, dict) and set(s) == {"name", "url", "revision", "license", "sha256"}, "Invalid font source fields")
        for key in ("name","revision","license","url"):
            need(isinstance(s[key], str) and 1 <= len(s[key]) <= 500 and s[key].isprintable(), "Invalid source provenance value")
        url = urlsplit(s["url"])
        need(url.scheme == "https" and url.hostname and not url.username and not url.password and not url.query and not url.fragment, "Expected HTTPS source URL")
        need(digest(s["sha256"]), "Source SHA-256 required")
    return doc


def glyph_path(stack, span):
    return f"glyphs/{stack}/{span}.pbf"


def expected_files(stack):
    return set(SPRITES) | {"NOTICE.txt"} | {glyph_path(stack, span) for span in RANGES}


def validate_pack(pack):
    need(isinstance(pack, dict) and set(pack) == {"id", "provenance", "files"}, "Invalid asset pack")
    prov = validate_provenance(pack["provenance"])
    files = pack["files"]
    need(isinstance(files, dict) and set(files) == expected_files(prov["fontstack"]), "Incomplete or unexpected asset inventory")
    total = 0
    for path, desc in files.items():
        keys = {"sha256", "bytes", "glyph_count"} if path.endswith(".pbf") else {"sha256", "bytes"}
        need(isinstance(desc, dict) and set(desc) == keys and digest(desc["sha256"]), "Invalid asset descriptor")
        need(type(desc["bytes"]) is int and 0 < desc["bytes"] <= MAX_ASSET, "Invalid asset size")
        if "glyph_count" in desc:
            need(type(desc["glyph_count"]) is int and 0 <= desc["glyph_count"] <= 256, "Invalid glyph count")
        total += desc["bytes"]
    need(total <= MAX_PACK, "Asset pack exceeds size limit")
    need(pack["id"] == sha(canonical({"provenance": prov, "files": files})), "Asset pack identity mismatch")
    return pack


def build_pack(directory: Path, parse_json):
    need(directory.is_dir(), "Glyph input directory required")
    prov = validate_provenance(parse_json(read_bounded(directory/"provenance.json", 32768)))
    stack = prov["fontstack"]
    files = sprite_files()
    notice = read_bounded(directory/"NOTICE.txt", 262144)
    validate_notice(notice)
    files["NOTICE.txt"] = notice
    descriptors = {p: {"sha256":sha(raw),"bytes":len(raw)} for p, raw in files.items()}
    total = sum(len(raw) for raw in files.values())
    for span in RANGES:
        raw = read_bounded(directory/f"{span}.pbf")
        ids = glyph_ids(raw, stack, span)
        total += len(raw)
        need(total <= MAX_PACK, "Asset pack exceeds size limit")
        path = glyph_path(stack,span)
        files[path] = raw
        descriptors[path] = {"sha256":sha(raw),"bytes":len(raw),"glyph_count":len(ids)}
    payload = {"provenance":prov,"files":descriptors}
    return validate_pack({"id":sha(canonical(payload)),**payload}), files


def validate_notice(raw):
    try:
        text = raw.decode("utf-8")
    except UnicodeError as exc:
        raise AssetError("Notice must be UTF-8") from exc
    need(bool(text.strip()) and len(raw) <= 262144, "License notice required")


def validate_file(pack, path, raw):
    desc = pack["files"][path]
    need(len(raw) == desc["bytes"] and sha(raw) == desc["sha256"], "Asset integrity mismatch")
    if path.endswith(".pbf"):
        span = path.rsplit("/",1)[1][:-4]
        need(len(glyph_ids(raw, pack["provenance"]["fontstack"], span)) == desc["glyph_count"], "Glyph count mismatch")
    elif path == "NOTICE.txt":
        validate_notice(raw)
    elif path in SPRITES:
        # Hashes bind actual bytes. Check geometry without requiring the same zlib
        # compressor version on the publishing and rollback hosts.
        ratio = 2 if "@2x" in path else 1
        if path.endswith(".json"):
            need(raw == sprite_sheet(ratio)[0], "Unexpected sprite index")
        else:
            validate_sprite_png(raw, ratio)



def validate_sprite_png(raw, ratio):
    need(raw.startswith(b"\x89PNG\r\n\x1a\n"), "Invalid sprite PNG signature")
    pos = 8
    chunks = []
    while pos < len(raw):
        need(len(raw)-pos >= 12, "Truncated PNG chunk")
        size = struct.unpack_from(">I",raw,pos)[0]
        need(size <= len(raw)-pos-12, "Truncated PNG data")
        kind = raw[pos+4:pos+8]
        data = raw[pos+8:pos+8+size]
        need(zlib.crc32(kind+data) == struct.unpack_from(">I",raw,pos+8+size)[0], "PNG CRC mismatch")
        chunks.append((kind,data))
        need(len(chunks) <= 3, "Unexpected sprite PNG chunks")
        pos += 12+size
    need([kind for kind,_ in chunks] == [b"IHDR",b"IDAT",b"IEND"], "Unexpected sprite PNG structure")
    width, height = 112*ratio, math.ceil(len(ICONS)/4)*28*ratio
    need(chunks[0][1] == struct.pack(">IIBBBBB",width,height,8,6,0,0,0) and chunks[2][1] == b"", "Unexpected sprite PNG dimensions or encoding")
    stride = 4*width+1
    try:
        decompressor = zlib.decompressobj()
        scan = decompressor.decompress(chunks[1][1],stride*height+1)
    except zlib.error as exc:
        raise AssetError("Invalid PNG compression") from exc
    need(decompressor.eof and not decompressor.unused_data and not decompressor.unconsumed_tail and len(scan) == stride*height, "Invalid sprite PNG raster length")
    need(all(scan[y*stride] == 0 for y in range(height)), "Unexpected sprite PNG filter")


def asset_key(pack, path):
    need(path in pack["files"], "Unknown asset path")
    return f"basemap/assets/{pack['id']}/{path}"


def mime(path):
    return {"json":"application/json", "png":"image/png", "pbf":"application/x-protobuf", "txt":"text/plain"}[path.rsplit(".",1)[1]]
