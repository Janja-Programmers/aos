"""Phase 3 terrain selection, release integrity and building evidence."""
import copy
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import maps_release as r
import maps_terrain_collection as tc
import maps_vector as v
from test_maps_release import archive, field, glyph_fixture, MemoryS3, OriginSession, varint
from test_maps_terrain import package as terrain_package
from test_maps_phase1 import world_fixture


def package(root, version, coverage):
    root.parent.mkdir(parents=True, exist_ok=True)
    terrain_package(root, coverage)
    cfg = root / "terrain.json"
    doc = r.parse_json(cfg.read_bytes())
    doc["version"] = version
    cfg.write_bytes(r.canonical(doc))
    return root


def building_layer(commands):
    geom = b"".join(map(varint, commands))
    feature = field(2, bytes([0, 0, 1, 1])) + field(3, 3) + field(4, geom)
    layer = (field(1, b"building") + field(2, feature)
             + field(3, b"render_height") + field(3, b"render_min_height")
             + field(4, field(5, 30)) + field(4, field(5, 0))
             + field(5, 4096) + field(15, 2))
    return field(3, layer)


SQUARE = [9, 0, 0, 26, 20, 0, 0, 20, 19, 0, 15]


class BuildingEvidenceTests(unittest.TestCase):
    def test_ring_commands(self):
        self.assertTrue(v.polygon_commands_valid(b"".join(map(varint, SQUARE))))
        for commands in ([], [9, 0, 0], SQUARE[:-1], [9, 0, 0, 18, 20, 0, 20, 0, 15],
                         [9, 0, 0, 26, 0, 20, 20, 0, 0, 19, 15]):
            self.assertFalse(v.polygon_commands_valid(b"".join(map(varint, commands))))
        bad = v.summarize_mvt(building_layer(SQUARE[:-1]), building_geometry=True)
        self.assertEqual(bad["building"]["extrusion_geometry"], {"valid_ring_commands": 0, "invalid_ring_commands": 1})
        self.assertEqual(bad["building"]["building_status"]["extrudable"], 1)

    def test_sampled_building_admission_and_archive_identity(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "world.pmtiles"
            path.write_bytes(world_fixture(building_layer=building_layer(SQUARE)))
            report = v.inspect_building_coverage(path)
            self.assertTrue(report["passed"], report["failures"])
            self.assertEqual(len(report["samples"]), 8)
            self.assertEqual(report["vector_sha256"], r.file_identity(path)[0])
            for raw in (world_fixture(), world_fixture(building_layer=building_layer(SQUARE[:-1])),
                        world_fixture(omit=("Tokyo", 14), building_layer=building_layer(SQUARE)),
                        world_fixture(duplicate=True, building_layer=building_layer(SQUARE))):
                path.write_bytes(raw)
                self.assertFalse(v.inspect_building_coverage(path)["passed"])


class TerrainCollectionTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.vector = self.root / "world.pmtiles"
        self.vector.write_bytes(archive())
        self.glyphs = glyph_fixture(self.root / "glyphs")
        self.s3 = MemoryS3()
        self.store = r.Store(self.s3, "maps")
        self.origin = r.PublicOrigin("https://maps.example/basemap", "https://web.example", session=OriginSession(self.s3))
        self.overview = package(self.root / "terrain", "overview-v1", [0, 0, 0, 0, 0, 2])

    def details(self):
        first = package(self.overview / "details" / "region-a", "region-a", [8, 128, 128, 128, 128, 8])
        second = package(self.overview / "details" / "region-b", "region-b", [8, 129, 128, 129, 128, 8])
        return first, second

    def build(self):
        return r.build_release(self.vector, "test", "https://maps.example/basemap", self.glyphs, self.overview)

    def stage(self):
        # Vector admission has an independent decoded fixture suite.
        with patch("maps_vector.inspect_global_coverage", return_value={"passed": True}):
            return r.publish(self.store, self.vector, "test", "https://maps.example/basemap", self.glyphs, self.overview)

    def test_selection_and_style_contract(self):
        old, old_styles, _ = self.build()
        self.details()
        doc, styles, _ = self.build()
        self.assertEqual(doc["schema_version"], 7)
        self.assertNotEqual(old["release_id"], doc["release_id"])
        cap = doc["capabilities"]["terrain_3d"]
        self.assertEqual(cap["selection_policy"], "one_source_full_viewport")
        self.assertEqual(cap["overview"]["configuration"], {"source": "elevation", "exaggeration": 1})
        self.assertFalse(cap["overview"]["contours_available"])
        self.assertEqual(len(cap["details"]), 2)
        for profile, raw in styles.items():
            style = r.validate_style(raw, doc, profile)
            if not profile.startswith("terrain-"):
                self.assertEqual(raw, old_styles[profile])
                continue
            self.assertNotIn("terrain", style)
            self.assertEqual(style["metadata"]["aos:terrain-collection"], "overview-detail-v1")
            layers = {layer["id"]: layer for layer in style["layers"]}
            self.assertEqual(layers["terrain-contours"]["layout"]["visibility"], "none")
            self.assertEqual(layers["buildings-3d"]["layout"]["visibility"], "none")
            for selected, dataset in zip(cap["details"], doc["datasets"]["terrain"]["details"], strict=True):
                source = style["sources"][selected["configuration"]["source"]]
                self.assertEqual(source["encoding"], "terrarium")
                self.assertEqual(source["bounds"], [v / 1e7 for v in dataset["bounds_e7"]])
                self.assertEqual(source["maxzoom"], selected["max_native_zoom"])
                for key in ("hillshade_layer", "contour_layer", "contour_labels_layer"):
                    self.assertEqual(layers[selected[key]]["layout"]["visibility"], "none")
                self.assertLess(list(layers).index(selected["hillshade_layer"]), list(layers).index("water"))
                self.assertLess(list(layers).index(selected["contour_labels_layer"]), list(layers).index("place-labels"))
        self.assertEqual(doc, self.build()[0])
        for profile, raw in old_styles.items():
            r.validate_style(raw, old, profile)

    def test_invalid_collection_admission(self):
        self.details()
        valid = tc.import_collection(self.overview)
        for mutate in (
            lambda d: d["details"].reverse(),
            lambda d: d["details"].append(copy.deepcopy(d["details"][0])),
            lambda d: d["details"][0]["provenance"].update(vertical_datum="another datum"),
            lambda d: d["details"][0]["provenance"].update(surface="DSM"),
            lambda d: d["details"][0].update(archives=d["archives"]),
            lambda d: d.update(details=[]),
        ):
            bad = copy.deepcopy(valid)
            mutate(bad)
            with self.assertRaises(r.ReleaseError):
                tc.validate_collection(bad)
        package(self.overview / "details" / "region-c", "region-c", [9, 256, 256, 256, 256, 9])
        with self.assertRaisesRegex(r.ReleaseError, "Overlapping"):
            tc.import_collection(self.overview)

    def test_missing_archive_before_upload(self):
        _, second = self.details()
        (second / "dem.pmtiles").unlink()
        with self.assertRaises(r.ReleaseError):
            self.stage()
        self.assertFalse(self.s3.objects)

    def test_all_archives_verified_and_rollback(self):
        first = self.stage()
        r.activate_release(self.store, first["release_id"], "absent", self.origin.verify)
        self.details()
        second = self.stage()
        etag = self.store.head(r.POINTER)["ETag"]
        key = second["datasets"]["terrain"]["details"][1]["archives"]["contours"]["object"]
        raw, meta = self.s3.objects[key]
        self.s3.objects[key] = (raw[:-1] + bytes([raw[-1] ^ 1]), meta)
        with self.assertRaises(r.ReleaseError):
            r.activate_release(self.store, second["release_id"], etag, self.origin.verify)
        self.s3.objects[key] = (raw, meta)

        class BadOrigin(OriginSession):
            def get(self, url, headers, **kwargs):
                response = super().get(url, headers, **kwargs)
                if "/elevation/region-b/" in url:
                    response.data = response.data[:-1] + bytes([response.data[-1] ^ 1])
                return response

        bad = r.PublicOrigin("https://maps.example/basemap", "https://web.example", session=BadOrigin(self.s3))
        with self.assertRaises(r.ReleaseError):
            r.activate_release(self.store, second["release_id"], etag, bad.verify)
        self.assertEqual(self.origin.verify_active(), first)
        r.activate_release(self.store, second["release_id"], etag, self.origin.verify)
        self.assertEqual(self.origin.verify_active(), second)
        r.activate_release(self.store, first["release_id"], self.store.head(r.POINTER)["ETag"], self.origin.verify)
        self.assertEqual(self.origin.verify_active(), first)

    def test_manifest_and_style_selection_tamper_rejected(self):
        self.details()
        doc, styles, _ = self.build()
        changed = copy.deepcopy(doc)
        changed["capabilities"]["terrain_3d"]["details"][0]["configuration"]["source"] = "untrusted"
        changed["release_id"] = r.sha(r.canonical({k: v for k, v in changed.items() if k != "release_id"}))
        with self.assertRaises(r.ReleaseError):
            r.validate_manifest(changed)
        style = json.loads(styles["terrain-dark"])
        next(i for i in style["layers"] if i["id"] == "terrain-hillshade-region-a")["layout"]["visibility"] = "visible"
        raw = r.canonical(style)
        checksum = r.sha(raw)
        changed = copy.deepcopy(doc)
        changed["styles"]["terrain-dark"].update(object=r.style_key("terrain-dark", checksum), sha256=checksum, bytes=len(raw))
        with self.assertRaises(r.ReleaseError):
            r.validate_style(raw, changed, "terrain-dark")
