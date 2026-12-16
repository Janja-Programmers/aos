"""Phase 1: current cartography, immutable rollback and sampled coverage."""
import struct
import tempfile
import unittest
from unittest.mock import patch
from pathlib import Path

from test_maps_vector import layer, encode_dir, sampled_archive
from test_maps_release import field, glyph_fixture, MemoryS3, OriginSession
import maps_cartography as c
import maps_release as r
import maps_vector as v


def world_fixture(omit=None, duplicate=False, building_layer=None):
    raw = bytearray(sampled_archive())
    plan = v.global_sample_plan()
    metadata_start, metadata_size = struct.unpack_from("<2Q", raw, 24)
    metadata = bytes(raw[metadata_start:metadata_start + metadata_size])
    entries, payload = [], bytearray()
    for index, (_, city, xyz) in sorted(enumerate(plan), key=lambda entry: v.tile_id(*entry[1][2])):
        if omit == (city, xyz[0]):
            continue
        # Distinct tile payloads, with observed attributes at each zoom.
        name = b"fixture" if duplicate else f"fixture {index}".encode()
        data = (layer("place", ["name"], [field(1, name)], [([0, 0], 1)])
                + layer("transportation", ["class"], [field(1, b"primary")], [([0, 0], 2)])
                + (building_layer if building_layer is not None else layer("building", [], [], [([], 3)]))
                + layer("poi", ["name", "class", "subclass"], [field(1, name), field(1, b"other"), field(1, b"museum")], [([0, 0, 1, 1, 2, 2], 1)])
                + layer("transportation_name", ["ref"], [field(1, b"A1")], [([0, 0], 2)]))
        entries.append((v.tile_id(*xyz), 1, len(payload), len(data)))
        payload.extend(data)
    root = encode_dir(entries)
    meta_start = 127 + len(root)
    tile_start = meta_start + len(metadata)
    struct.pack_into("<11Q", raw, 8, 127, len(root), meta_start, len(metadata), tile_start, 0, tile_start, len(payload), len(entries), len(entries), len(entries))
    raw[127:tile_start + len(payload)] = root + metadata + payload
    return bytes(raw)


class Phase1Tests(unittest.TestCase):
    def test_global_plan_and_actual_tiles(self):
        self.assertEqual(len(v.global_sample_plan()), 24)
        self.assertEqual(len({xyz for _, _, xyz in v.global_sample_plan()}), 24)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "world.pmtiles"
            path.write_bytes(world_fixture())
            result = v.inspect_global_coverage(path)
            self.assertTrue(result["passed"], result["failures"])
            self.assertEqual(len(result["continents"]), 6)
            path.write_bytes(world_fixture(omit=("Tokyo", 14)))
            self.assertFalse(v.inspect_global_coverage(path)["passed"])
            path.write_bytes(world_fixture(duplicate=True))
            self.assertFalse(v.inspect_global_coverage(path)["passed"])
            path.write_bytes(sampled_archive())
            self.assertFalse(v.inspect_global_coverage(path)["passed"])

    def test_current_style_and_revision_one_style_rollback(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = root / "world.pmtiles"
            path.write_bytes(world_fixture())
            doc, styles, _ = r.build_release(path, "fixture", "https://maps.example/basemap", glyph_fixture(root / "glyphs"))
            for profile, raw in styles.items():
                current = r.validate_style(raw, doc, profile)
                self.assertEqual(current["metadata"]["aos:cartography-revision"], "2")
                items = {item["id"]: item for item in current["layers"]}
                self.assertEqual(items["road-references"]["layout"]["icon-size"], .65)
                self.assertEqual(items["road-references"]["filter"][-1][-1], 8)
                self.assertEqual(items["building"]["filter"], ["==", ["geometry-type"], "Polygon"])
                self.assertEqual("landmark-labels" in items, profile.startswith("default-"))
                revision_one = r.generate_release_style(profile, doc["datasets"]["vector"], doc["public_base_url"], doc["assets"], revision_one=True)
                revision_one_raw = r.canonical(revision_one)
                checksum = r.sha(revision_one_raw)
                doc["styles"][profile].update(object=r.style_key(profile, checksum), sha256=checksum, bytes=len(revision_one_raw))
                self.assertEqual(r.validate_style(revision_one_raw, doc, profile), revision_one)
                revision_one["layers"][0]["paint"]["background-color"] = "#000000"
                tampered = r.canonical(revision_one)
                doc["styles"][profile].update(sha256=r.sha(tampered), bytes=len(tampered))
                with self.assertRaises(r.ReleaseError):
                    r.validate_style(tampered, doc, profile)

    def test_poi_subclass_priority(self):
        self.assertEqual(c.classify_poi({"class": "other", "subclass": "museum"}), "attraction")
        self.assertEqual(c.classify_poi({"class": "shop", "subclass": "pharmacy"}), "health")
        self.assertEqual(c.classify_poi({"class": "shop", "subclass": "unknown"}), "shop")
        self.assertIsNone(c.classify_poi({"class": "unknown"}))

    def test_global_publish_gate_and_revision_one_pointer_rollback(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = root / "world.pmtiles"
            glyphs = glyph_fixture(root / "glyphs")
            s3 = MemoryS3()
            store = r.Store(s3, "maps")
            origin = r.PublicOrigin("https://maps.example/basemap", "https://web.example", session=OriginSession(s3))
            path.write_bytes(world_fixture(omit=("Tokyo", 14)))
            with self.assertRaisesRegex(r.ReleaseError, "Global tile coverage sample failed"):
                r.publish(store, path, "fixture", "https://maps.example/basemap", glyphs)
            self.assertFalse(s3.objects)
            path.write_bytes(world_fixture())
            with patch.object(r, "generate_style", c.generate_style_v1):
                old = r.publish(store, path, "fixture", "https://maps.example/basemap", glyphs)
            r.activate_release(store, old["release_id"], "absent", origin.verify)
            report = {}
            new = r.publish(store, path, "fixture", "https://maps.example/basemap", glyphs, coverage_report=report)
            self.assertTrue(report["passed"])
            self.assertEqual(report["vector_sha256"], new["datasets"]["vector"]["sha256"])
            self.assertNotEqual(old["release_id"], new["release_id"])
            self.assertEqual(old["datasets"], new["datasets"])
            r.activate_release(store, new["release_id"], store.head(r.POINTER)["ETag"], origin.verify)
            r.activate_release(store, old["release_id"], store.head(r.POINTER)["ETag"], origin.verify)
            self.assertEqual(origin.verify_active(), old)
