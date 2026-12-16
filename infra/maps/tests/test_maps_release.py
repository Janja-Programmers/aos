"""Offline release lifecycle tests, including races and public-origin failures."""
import gzip
import json
import io
import struct
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from urllib.parse import unquote
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import maps_release as m
import maps_assets as a


class Conflict(Exception):
    def __init__(self, code):
        self.response = {"Error": {"Code": code}}


class MemoryS3:
    def __init__(self):
        self.objects = {}
        self.uploads = {}
        self.events = []

    def head_object(self, Bucket, Key):
        if Key not in self.objects:
            raise Conflict("404")
        data, metadata = self.objects[Key]
        return {"ContentLength": len(data), "ETag": '"' + m.sha(data) + '"', "Metadata": metadata}

    def get_object(self, Bucket, Key):
        return {"Body": io.BytesIO(self.objects[Key][0])}

    def put_object(self, Bucket, Key, Body, **kwargs):
        if kwargs.get("IfNoneMatch") == "*" and Key in self.objects:
            raise Conflict("412")
        if "IfMatch" in kwargs and (Key not in self.objects or self.head_object(Bucket, Key)["ETag"] != kwargs["IfMatch"]):
            raise Conflict("412")
        data = Body.read() if hasattr(Body, "read") else Body
        self.objects[Key] = (data, kwargs.get("Metadata", {}))
        self.events.append(("put", Key))

    def create_multipart_upload(self, **kwargs):
        self.uploads["u"] = (kwargs, [])
        return {"UploadId": "u"}

    def upload_part(self, Body, **kwargs):
        self.uploads["u"][1].append(Body)
        return {"ETag": '"part"'}

    def complete_multipart_upload(self, Bucket, Key, **kwargs):
        metadata, parts = self.uploads["u"]
        self.put_object(Bucket, Key, b"".join(parts), Metadata=metadata["Metadata"], IfNoneMatch=kwargs["IfNoneMatch"])
        del self.uploads["u"]

    def abort_multipart_upload(self, **kwargs):
        self.uploads.pop("u", None)
        self.events.append(("abort", kwargs["Key"]))


def archive(*, compressed=False, layers=None):
    # Synthetic metadata/header fixture, not an actual renderable world archive.
    if layers is None:
        layers = [{"id": name, "fields": {field: "String" for field in fields}} for name, fields in m.LAYER_FIELDS.items()]
    metadata = json.dumps({"vector_layers": layers}).encode()
    if compressed:
        metadata = gzip.compress(metadata, mtime=0)
    raw = bytearray(1048576)
    raw[:8] = b"PMTiles\x03"
    tile_offset = 159 + len(metadata)
    struct.pack_into("<11Q", raw, 8, 127, 32, 159, len(metadata), tile_offset, 0, tile_offset, len(raw)-tile_offset, 1, 1, 1)
    raw[97] = 2 if compressed else 1
    raw[99:102] = bytes((1, 0, 14))
    struct.pack_into("<4i", raw, 102, -1800000000, -850000000, 1800000000, 850000000)
    raw[159:tile_offset] = metadata
    return bytes(raw)


# Synthetic wire-format glyph fixtures only. Not suitable for rendering or publication.
def varint(n):
    result = bytearray()
    while n >= 128:
        result.append((n & 127) | 128)
        n >>= 7
    result.append(n)
    return bytes(result)


def field(n, value):
    if isinstance(value, bytes):
        return varint(n*8+2) + varint(len(value)) + value
    return varint(n*8) + varint(value)


def glyph_range(span, stack="Test Sans", ids=None):
    if ids is None:
        ids = map(ord, "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789") if span == "0-255" else []
    body = field(1, stack.encode()) + field(2, span.encode())
    for cp in ids:
        glyph = b"".join(field(k,v) for k,v in ((1,cp),(2,b"\xff"*49),(3,1),(4,1),(5,0),(6,0),(7,2)))
        body += field(3,glyph)
    return field(1,body)


def glyph_fixture(path):
    path.mkdir()
    (path / "provenance.json").write_bytes(m.canonical({"fontstack":"Test Sans","generator":"synthetic test only","sources":[{"name":"Fixture","url":"https://example.invalid/font","revision":"test","license":"test-only","sha256":"0"*64}]}))
    (path / "NOTICE.txt").write_text("Synthetic test data; not a real font.")
    for span in a.RANGES:
        (path / f"{span}.pbf").write_bytes(glyph_range(span))
    return path


class Response:
    def __init__(self, data, headers, status):
        self.data, self.headers, self.status_code = data, headers, status

    def iter_content(self, chunk_size):
        yield self.data

    def close(self):
        pass


class OriginSession:
    def __init__(self, s3):
        self.s3 = s3
        self.corrupt_range = False
        self.corrupt_bytes = False
        self.cors = "*"

    def get(self, url, headers, **kwargs):
        key = "basemap/" + unquote(url.split("/basemap/", 1)[1])
        data = self.s3.objects[key][0]
        reply = {"Access-Control-Allow-Origin": self.cors, "Content-Type": a.mime(key) if "/assets/" in key else "application/json"}
        if "Range" in headers:
            end = int(headers["Range"].split("-")[1])
            reply.update({"Content-Range": f"bytes 0-{end}/{len(data)}", "Accept-Ranges": "bytes", "Content-Type": "application/vnd.pmtiles", "Access-Control-Expose-Headers": "Content-Range, ETag, Accept-Ranges", "ETag": '"test-range"'})
            probe = data[:end] if self.corrupt_range else data[:end+1]
            if self.corrupt_bytes:
                probe = probe[:-1] + b"x"
            return Response(probe, reply, 206)
        return Response(data, reply, 200)


class ReleaseTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "world.pmtiles"
        self.path.write_bytes(archive())
        self.glyph_dir = glyph_fixture(Path(self.temp.name) / "glyphs")
        self.s3 = MemoryS3()
        self.store = m.Store(self.s3, "maps")
        self.session = OriginSession(self.s3)
        self.origin = m.PublicOrigin("https://maps.example/basemap", "https://web.example", session=self.session)

    def stage(self, version="v1"):
        # The revision_one fixture deliberately has no real MVT tiles. Phase 1 tests
        # exercise the real coverage gate using populated synthetic archives.
        with patch("maps_vector.inspect_global_coverage", return_value={"passed": True}):
            return m.publish(self.store, self.path, version, "https://maps.example/basemap", self.glyph_dir)

    def test_regional_release_requires_explicit_policy_at_every_gate(self):
        raw = bytearray(archive())
        bounds = [339000000, -47000000, 420000000, 52000000]
        struct.pack_into("<4i", raw, 102, *bounds)
        self.path.write_bytes(raw)
        with self.assertRaisesRegex(m.ReleaseError, "Global PMTiles bounds required"):
            self.stage()
        self.assertFalse(self.s3.objects)
        doc = m.publish(self.store, self.path, "kenya", "https://maps.example/basemap", self.glyph_dir, global_required=False)
        self.assertEqual(doc["datasets"]["vector"]["bounds_e7"], bounds)
        self.assertEqual(doc["schema_version"], 7)
        regional = m.PublicOrigin("https://maps.example/basemap", "https://web.example", session=self.session, global_required=False)
        with self.assertRaisesRegex(m.ReleaseError, "Global PMTiles bounds required"):
            m.activate_release(self.store, doc["release_id"], "absent", regional.verify)
        with self.assertRaisesRegex(m.ReleaseError, "Global PMTiles bounds required"):
            m.activate_release(self.store, doc["release_id"], "absent", self.origin.verify, global_required=False)
        self.assertNotIn(m.POINTER, self.s3.objects)
        m.activate_release(self.store, doc["release_id"], "absent", regional.verify, global_required=False)
        self.assertEqual(regional.verify_active(), doc)
        with self.assertRaisesRegex(m.ReleaseError, "Global PMTiles bounds required"):
            self.origin.verify_active()
        etag = self.store.head(m.POINTER)["ETag"]
        with self.assertRaisesRegex(m.ReleaseError, "Global PMTiles bounds required"):
            m.activate_release(self.store, doc["release_id"], etag, regional.verify)
        self.assertEqual(self.store.head(m.POINTER)["ETag"], etag)
        m.activate_release(self.store, doc["release_id"], etag, regional.verify, global_required=False)
        self.assertEqual(regional.verify_active(), doc)

    def test_regional_policy_still_rejects_invalid_bounds(self):
        for bounds in ([420000000, -47000000, 339000000, 52000000], [339000000, -910000000, 420000000, 52000000]):
            raw = bytearray(archive())
            struct.pack_into("<4i", raw, 102, *bounds)
            with self.assertRaises(m.ReleaseError):
                m.inspect_header(raw, len(raw), global_required=False)

    def test_deterministic_and_retryable_stage_does_not_activate(self):
        one = self.stage()
        self.assertEqual(one, self.stage())
        self.assertEqual(len(self.s3.events), 6 + len(one["assets"]["files"]))
        self.assertNotIn(m.POINTER, self.s3.objects)
        self.assertEqual(one["map_types"], m.MAP_TYPES)
        self.assertEqual(set(one["styles"]), set(m.STYLE_PROFILES))

    def test_activation_and_rollback(self):
        one, two = self.stage(), self.stage("v2")
        m.activate_release(self.store, one["release_id"], "absent", self.origin.verify)
        self.assertEqual(self.origin.verify_active(), one)
        etag = self.store.head(m.POINTER)["ETag"]
        m.activate_release(self.store, two["release_id"], etag, self.origin.verify)
        self.assertEqual(self.origin.verify_active(), two)
        with self.assertRaises(Conflict):
            m.activate_release(self.store, one["release_id"], etag, self.origin.verify)
        m.activate_release(self.store, one["release_id"], self.store.head(m.POINTER)["ETag"], self.origin.verify)
        self.assertEqual(self.origin.verify_active(), one)

    def test_bad_public_range_or_cors_blocks_activation(self):
        doc = self.stage()
        self.session.corrupt_range = True
        with self.assertRaises(m.ReleaseError):
            m.activate_release(self.store, doc["release_id"], "absent", self.origin.verify)
        self.session.corrupt_range = False
        self.session.corrupt_bytes = True
        with self.assertRaises(m.ReleaseError):
            m.activate_release(self.store, doc["release_id"], "absent", self.origin.verify)
        self.session.corrupt_bytes = False
        self.session.cors = "https://other.example"
        with self.assertRaises(m.ReleaseError):
            m.activate_release(self.store, doc["release_id"], "absent", self.origin.verify)
        self.assertNotIn(m.POINTER, self.s3.objects)

    def test_remote_corruption_blocks_activation(self):
        doc = self.stage()
        key = doc["datasets"]["vector"]["object"]
        raw, metadata = self.s3.objects[key]
        self.s3.objects[key] = (raw[:-1] + b"x", metadata)
        with self.assertRaises(m.ReleaseError):
            m.activate_release(self.store, doc["release_id"], "absent", self.origin.verify)
        self.assertNotIn(m.POINTER, self.s3.objects)

    def test_manifest_tampering_and_unsafe_paths(self):
        doc = self.stage()
        doc["datasets"]["vector"]["object"] = "https://evil.example/tiles"
        with self.assertRaises(m.ReleaseError):
            m.validate_manifest(doc)
        with self.assertRaises(m.ReleaseError):
            self.stage("../escape")
        with self.assertRaises(m.ReleaseError):
            m.parse_json(b'{"a":1,"a":2}')
        with self.assertRaises(m.ReleaseError):
            m.public_url("https://maps.example/basemap", "basemap/../secret")

    def test_invalid_archive_blocks_upload(self):
        self.path.write_bytes(b"not tiles")
        with self.assertRaises(m.ReleaseError):
            self.stage()
        self.assertFalse(self.s3.objects)

    def test_existing_vector_collision(self):
        doc = self.stage()
        key = doc["datasets"]["vector"]["object"]
        self.s3.objects[key] = (b"wrong", {})
        with self.assertRaises(m.ReleaseError):
            self.stage()
        self.assertEqual(self.s3.objects[key][0], b"wrong")

    def test_multipart_conditional_completion_and_abort(self):
        with patch.object(m, "CHUNK", 524288):
            doc = self.stage()
            key = doc["datasets"]["vector"]["object"]
            self.assertEqual(self.s3.objects[key][0], self.path.read_bytes())
            del self.s3.objects[key]
            original = self.s3.complete_multipart_upload
            def race(**kwargs):
                self.s3.objects[key] = (b"competing writer", {})
                return original(**kwargs)
            with patch.object(self.s3, "complete_multipart_upload", side_effect=race):
                with self.assertRaises(Conflict):
                    self.stage()
            self.assertEqual(self.s3.objects[key][0], b"competing writer")
            self.assertFalse(self.s3.uploads)

    def test_explicit_retired_pointer_replacement_uses_etag_not_old_schema(self):
        self.s3.objects[m.POINTER] = (b'{"version":"old"}', {})
        doc = self.stage()
        with self.assertRaises(Conflict):
            m.activate_release(self.store, doc["release_id"], "absent", self.origin.verify)
        m.activate_release(self.store, doc["release_id"], self.store.head(m.POINTER)["ETag"], self.origin.verify)
        self.assertEqual(self.origin.verify_active(), doc)

    def test_gzip_metadata_and_profile_differences(self):
        self.path.write_bytes(archive(compressed=True))
        doc = self.stage()
        styles = {name: m.validate_style(self.store.read(d["object"]), doc, name) for name, d in doc["styles"].items()}
        self.assertEqual(len({d["sha256"] for d in doc["styles"].values()}), 4)
        def layers(name):
            return {layer["id"]: layer for layer in styles[name]["layers"]}
        self.assertNotEqual(layers("default-light")["background"], layers("default-dark")["background"])
        self.assertGreater(layers("navigation-light")["poi-labels"]["minzoom"], layers("default-light")["poi-labels"]["minzoom"])
        self.assertNotIn("house-number-labels", layers("navigation-light"))
        self.assertNotEqual(layers("default-light")["road-primary"]["paint"], layers("default-light")["road-minor"]["paint"])
        self.assertTrue(all("glyphs" in style and "sprite" in style for style in styles.values()))

    def test_missing_required_layer_or_field_fails_before_upload(self):
        for layers in ([], [{"id": "water", "fields": {}}, {"id": "transportation", "fields": {}}, {"id": "place", "fields": {"name": "String"}}]):
            self.path.write_bytes(archive(layers=layers))
            with self.assertRaises(m.ReleaseError):
                self.stage()
            self.assertFalse(self.s3.objects)

    def test_optional_layers_omitted_and_name_fallback(self):
        self.path.write_bytes(archive(layers=[{"id": "water", "fields": {}}, {"id": "transportation", "fields": {"class": "String"}}, {"id": "place", "fields": {"name:latin": "String"}}]))
        doc = self.stage()
        style = m.validate_style(self.store.read(doc["styles"]["default-light"]["object"]), doc, "default-light")
        layers = {layer["id"]: layer for layer in style["layers"]}
        self.assertNotIn("building", layers)
        self.assertEqual(layers["place-labels"]["layout"]["text-field"], ["get", "name:latin"])

    def test_duplicate_layer_metadata_rejected(self):
        self.path.write_bytes(archive(layers=[{"id": "water", "fields": {}}, {"id": "water", "fields": {}}]))
        with self.assertRaises(m.ReleaseError):
            self.stage()
        self.assertFalse(self.s3.objects)

    def test_style_collision_and_corruption_block_release(self):
        doc = self.stage()
        key = doc["styles"]["default-light"]["object"]
        self.s3.objects[key] = (b"wrong", {})
        with self.assertRaises(Conflict):
            self.stage()
        with self.assertRaises(m.ReleaseError):
            m.activate_release(self.store, doc["release_id"], "absent", self.origin.verify)
        self.assertNotIn(m.POINTER, self.s3.objects)

    def test_public_style_failure_blocks_activation(self):
        doc = self.stage()
        original = self.session.get
        def corrupt(url, headers, **kwargs):
            result = original(url, headers, **kwargs)
            if "/styles/" in url:
                result.data += b"x"
            return result
        with patch.object(self.session, "get", side_effect=corrupt):
            with self.assertRaises(m.ReleaseError):
                m.activate_release(self.store, doc["release_id"], "absent", self.origin.verify)
        self.assertNotIn(m.POINTER, self.s3.objects)

    def test_style_source_and_undeclared_field_rejected_even_with_matching_hash(self):
        doc = self.stage()
        name = "default-light"
        style = m.parse_json(self.store.read(doc["styles"][name]["object"]))
        original = style["sources"]["basemap"]["url"]
        def rehash():
            raw = m.canonical(style)
            doc["styles"][name] = {"object": m.style_key(name, m.sha(raw)), "sha256": m.sha(raw), "bytes": len(raw), "label_mode": "hosted-glyphs"}
            return raw
        style["sources"]["basemap"]["url"] = "pmtiles://https://other.example/vector"
        with self.assertRaises(m.ReleaseError):
            m.validate_style(rehash(), doc, name)
        style["sources"]["basemap"]["url"] = original
        next(layer for layer in style["layers"] if layer["id"] == "place-labels")["layout"]["text-field"] = ["get", "undeclared"]
        with self.assertRaises(m.ReleaseError):
            m.validate_style(rehash(), doc, name)

    def test_public_base_bound_to_release(self):
        doc = self.stage()
        other = m.PublicOrigin("https://elsewhere.example/basemap", "https://web.example", session=self.session)
        with self.assertRaises(m.ReleaseError):
            other.verify(doc)
        with self.assertRaises(m.ReleaseError):
            m.publish(self.store, self.path, "v1", "http://maps.example/basemap", self.glyph_dir)

    def test_schema_v1_rejected(self):
        doc = self.stage()
        pointer = m.pointer_for(doc)
        pointer["schema_version"] = 1
        with self.assertRaises(m.ReleaseError):
            m.validate_pointer(pointer)

    def test_offline_style_builder_uses_same_contract_without_upload(self):
        output = Path(self.temp.name) / "review"
        cmd = [sys.executable, str(Path(m.__file__).with_name("build-styles.py")), str(self.path), "--dataset-version", "v1", "--public-base-url", "https://maps.example/basemap", "--glyph-dir", str(self.glyph_dir), "--output", str(output)]
        result = subprocess.run(cmd, capture_output=True, check=True, text=True, timeout=10)
        candidate = m.validate_pointer(m.parse_json((output / "candidate-pointer.json").read_bytes()))
        doc = m.validate_manifest(m.parse_json((output / candidate["manifest"]).read_bytes()))
        self.assertEqual(json.loads(result.stdout)["release_id"], doc["release_id"])
        self.assertFalse(json.loads(result.stdout)["published"])
        self.assertFalse((output / m.POINTER).exists())
        self.assertFalse(self.s3.objects)
        self.assertEqual(doc, self.stage())
        for name, descriptor in doc["styles"].items():
            self.assertEqual((output / descriptor["object"]).read_bytes(), self.store.read(descriptor["object"]))
        for name in doc["assets"]["files"]:
            key = a.asset_key(doc["assets"], name)
            self.assertEqual((output / key).read_bytes(), self.store.read(key))
        self.assertNotEqual(subprocess.run(cmd, capture_output=True, timeout=10).returncode, 0)


    def test_missing_glyphs_fail_before_publication(self):
        (self.glyph_dir / "256-511.pbf").unlink()
        with self.assertRaises(m.ReleaseError):
            self.stage()
        self.assertFalse(self.s3.objects)

    def test_malformed_glyph_and_wrong_range_fail(self):
        for raw in (b"\xff", glyph_range("512-767"), glyph_range("256-511", ids=[1]), glyph_range("256-511", ids=[300,300])):
            (self.glyph_dir / "256-511.pbf").write_bytes(raw)
            with self.assertRaises(m.ReleaseError):
                self.stage()
            self.assertFalse(self.s3.objects)

    def test_basic_latin_coverage_required(self):
        (self.glyph_dir / "0-255.pbf").write_bytes(glyph_range("0-255", ids=[65]))
        with self.assertRaises(m.ReleaseError):
            self.stage()
        self.assertFalse(self.s3.objects)

    def test_missing_provenance_or_notice_blocks_release(self):
        notice = self.glyph_dir / "NOTICE.txt"
        notice.write_bytes(b"")
        with self.assertRaises(m.ReleaseError):
            self.stage()
        notice.write_text("Synthetic test")
        (self.glyph_dir / "provenance.json").write_text("{}")
        with self.assertRaises(m.ReleaseError):
            self.stage()
        self.assertFalse(self.s3.objects)

    def test_sprite_dimensions_and_reference_binding(self):
        doc = self.stage()
        pack = doc["assets"]
        for suffix, ratio in (("",1),("@2x",2)):
            raw = self.store.read(a.asset_key(pack, f"sprite{suffix}.png"))
            width, height = struct.unpack_from(">II", raw,16)
            index = m.parse_json(self.store.read(a.asset_key(pack, f"sprite{suffix}.json")))
            self.assertEqual(set(index), set(a.ICONS))
            for item in index.values():
                self.assertEqual(item["pixelRatio"],ratio)
                self.assertEqual(item["width"],24*ratio)
                self.assertLessEqual(item["x"] + item["width"],width)
                self.assertLessEqual(item["y"] + item["height"],height)
        style = m.validate_style(self.store.read(doc["styles"]["default-light"]["object"]), doc, "default-light")
        poi = next(layer for layer in style["layers"] if layer["id"] == "poi-labels")
        self.assertEqual(poi["layout"]["text-font"], ["Test Sans"])
        self.assertEqual(poi["layout"]["icon-image"][-1], "poi")
        self.assertIn("/assets/" + pack["id"] + "/", style["glyphs"])
        self.assertIn("Test%20Sans", m.public_url(doc["public_base_url"], a.asset_key(pack, "glyphs/Test Sans/0-255.pbf")))

    def test_remote_glyph_corruption_and_missing_sprite_block_activation(self):
        doc = self.stage()
        pack = doc["assets"]
        key = a.asset_key(pack,"glyphs/Test Sans/0-255.pbf")
        raw, metadata = self.s3.objects[key]
        self.s3.objects[key] = (raw[:-1]+b"x", metadata)
        with self.assertRaises(m.ReleaseError):
            m.activate_release(self.store, doc["release_id"], "absent", self.origin.verify)
        self.s3.objects[key] = (raw,metadata)
        del self.s3.objects[a.asset_key(pack,"sprite.png")]
        with self.assertRaises(KeyError):
            m.activate_release(self.store, doc["release_id"], "absent", self.origin.verify)
        self.assertNotIn(m.POINTER, self.s3.objects)

    def test_public_asset_mime_and_corruption_block_activation(self):
        doc = self.stage()
        original = self.session.get
        def wrong_type(url, headers, **kwargs):
            result = original(url, headers, **kwargs)
            if url.endswith("sprite@2x.png"):
                result.headers["Content-Type"] = "text/html"
            return result
        with patch.object(self.session, "get", side_effect=wrong_type):
            with self.assertRaises(m.ReleaseError):
                m.activate_release(self.store, doc["release_id"], "absent", self.origin.verify)
        def corrupt(url, headers, **kwargs):
            result = original(url, headers, **kwargs)
            if url.endswith("0-255.pbf"):
                result.data = result.data[:-1] + b"x"
            return result
        with patch.object(self.session,"get",side_effect=corrupt):
            with self.assertRaises(m.ReleaseError):
                m.activate_release(self.store, doc["release_id"], "absent", self.origin.verify)
        self.assertNotIn(m.POINTER,self.s3.objects)

    def test_asset_identity_changes_with_notice_and_blocks_unsafe_paths(self):
        one = self.stage()
        (self.glyph_dir / "NOTICE.txt").write_text("Changed synthetic notice")
        two = self.stage()
        self.assertNotEqual(one["assets"]["id"], two["assets"]["id"])
        self.assertNotEqual(one["release_id"],two["release_id"])
        with self.assertRaises(m.ReleaseError):
            m.public_url(one["public_base_url"], f"basemap/assets/{one['assets']['id']}/glyphs/../0-255.pbf")

    def test_v2_pointer_is_retired(self):
        doc = self.stage()
        pointer = m.pointer_for(doc)
        pointer["schema_version"] = 2
        with self.assertRaises(m.ReleaseError):
            m.validate_pointer(pointer)


class Phase7OriginTests(unittest.TestCase):
    def test_range_headers_must_be_browser_visible(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            vector = root / 'world.pmtiles'
            vector.write_bytes(archive())
            store = m.Store(MemoryS3(), 'maps')
            with patch('maps_vector.inspect_global_coverage', return_value={'passed': True}):
                doc = m.publish(store, vector, 'test', 'https://maps.example/basemap', glyph_fixture(root / 'glyphs'))
            for header in ('Access-Control-Expose-Headers', 'ETag'):
                class BrokenOrigin(OriginSession):
                    def get(self, url, headers, **kwargs):
                        response = super().get(url, headers, **kwargs)
                        if 'Range' in headers:
                            response.headers.pop(header, None)
                        return response
                public = m.PublicOrigin('https://maps.example/basemap', 'https://web.example', session=BrokenOrigin(store.client))
                with self.assertRaises(m.ReleaseError):
                    m.activate_release(store, doc['release_id'], 'absent', public.verify)
                self.assertIsNone(store.head(m.POINTER))

    def test_public_url_contract_shared(self):
        self.assertEqual(m.normalize_base('https://MAPS.example:443/basemap/'), 'https://maps.example/basemap')
        with self.assertRaises(m.ReleaseError):
            m.normalize_base('https://maps.example:8443/basemap')
