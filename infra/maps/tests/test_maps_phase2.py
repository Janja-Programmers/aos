"""Phase 2 coverage composition and immutable imagery release lifecycle."""
import copy
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import maps_imagery as im
import maps_imagery_collection as collection
import maps_regional as reg
import maps_release as r
from test_maps_imagery import config
from test_maps_release import archive, glyph_fixture, MemoryS3, OriginSession


def package(root, version, coverage, resolution):
    root.mkdir(parents=True)
    cfg = config()
    cfg.update(version=version, coverage=coverage)
    cfg["provenance"].update(native_resolution_mm=resolution, attribution=version + " imagery")
    (root / "imagery.json").write_bytes(r.canonical(cfg))
    writer = reg.Writer(io.BytesIO())
    raw = reg.rgb_png(bytes((33, 120, 75))*256*256)
    for tid, *_ in reg.coverage_tiles(coverage, max_zoom=im.MAX_ZOOM):
        writer.add(tid, raw)
    writer.finish(root / im.FILENAME, im.TILE_TYPE, coverage, im.metadata(coverage), max_zoom=im.MAX_ZOOM)
    return root


class ImageryCollectionTests(unittest.TestCase):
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
        self.overview = package(self.root / "world", "overview-v1", [0, 0, 0, 0, 0, 2], 10000)

    def details(self):
        first = package(self.overview / "details" / "region-a", "region-a", [3, 4, 4, 4, 4, 4], 500)
        second = package(self.overview / "details" / "region-b", "region-b", [3, 5, 4, 5, 4, 4], 1000)
        return first, second

    def build(self, root):
        return r.build_release(self.vector, "test", "https://maps.example/basemap", self.glyphs, imagery_dir=root)

    def stage(self, root):
        # Vector sampling is independently exercised in the Phase 1 suite.
        with patch("maps_vector.inspect_global_coverage", return_value={"passed": True}):
            return r.publish(self.store, self.vector, "test", "https://maps.example/basemap", self.glyphs, imagery_dir=root)

    def test_world_overview_and_two_detail_regions(self):
        old, old_styles, _ = self.build(self.overview)
        self.details()
        doc, styles, _ = self.build(self.overview)
        self.assertEqual(doc["schema_version"], 7)
        self.assertNotEqual(doc["release_id"], old["release_id"])
        self.assertEqual(doc["datasets"]["imagery"]["archive"], old["datasets"]["imagery"]["archive"])
        self.assertEqual(doc["capabilities"]["imagery"]["coverage_mode"], "global_overview_with_regional_detail")
        self.assertEqual(doc["capabilities"]["imagery"]["max_native_zoom"], 2)
        self.assertEqual([i["version"] for i in doc["capabilities"]["imagery"]["details"]], ["region-a", "region-b"])
        self.assertEqual([i["native_resolution_mm"] for i in doc["capabilities"]["imagery"]["details"]], [500, 1000])
        for profile, raw in styles.items():
            style = r.validate_style(raw, doc, profile)
            if profile not in im.PROFILES:
                self.assertEqual(raw, old_styles[profile])
                continue
            self.assertEqual(style["metadata"]["aos:imagery-collection"], "overview-detail-v1")
            self.assertEqual([i["id"] for i in style["layers"][:4]], ["background", "satellite-imagery", "imagery-detail-region-a", "imagery-detail-region-b"])
            for i, detail in enumerate(doc["datasets"]["imagery"]["details"], 2):
                layer = style["layers"][i]
                source = style["sources"][layer["source"]]
                self.assertEqual(source["url"], "pmtiles://" + r.public_url(doc["public_base_url"], detail["archive"]["object"]))
                self.assertEqual(source["bounds"], [v / 1e7 for v in detail["bounds_e7"]])
                self.assertEqual(source["attribution"], detail["provenance"]["attribution"])
                self.assertEqual(layer["minzoom"], source["minzoom"])
                self.assertEqual(source["maxzoom"], 4)
                self.assertNotIn("maxzoom", layer)
            if profile == "satellite":
                self.assertEqual(len(style["layers"]), 4)
                self.assertNotIn("glyphs", style)
                self.assertNotIn("sprite", style)
            else:
                self.assertTrue(all(i["type"] in ("line", "symbol") for i in style["layers"][4:]))
                self.assertIn("place-labels", [i["id"] for i in style["layers"]])
        self.assertEqual(doc, self.build(self.overview)[0])
        for profile, raw in old_styles.items():
            r.validate_style(raw, old, profile)

    def test_invalid_collection_rejected(self):
        self.details()
        valid = collection.import_collection(self.overview)
        for mutate in (
            lambda d: d["details"].reverse(),
            lambda d: d["details"].append(copy.deepcopy(d["details"][0])),
            lambda d: d["details"][0]["provenance"].update(native_resolution_mm=10000),
            lambda d: d["details"][0]["provenance"].update(redistribution_approved=False),
            lambda d: d["details"][0].update(archive=d["archive"]),
            lambda d: d.update(details=[]),
            lambda d: d.update(details=d["details"] * 5),
        ):
            bad = copy.deepcopy(valid)
            mutate(bad)
            with self.assertRaises(r.ReleaseError):
                collection.validate_collection(bad)
        # Independently valid packages with overlapping geographic coverage.
        package(self.overview / "details" / "region-c", "region-c", [4, 8, 8, 8, 8, 4], 400)
        with self.assertRaisesRegex(r.ReleaseError, "Overlapping"):
            collection.import_collection(self.overview)

    def test_regional_overview_and_nested_packages_rejected(self):
        regional = package(self.root / "regional", "regional-v1", [2, 2, 2, 2, 2, 2], 10000)
        package(regional / "details" / "region-a", "region-a", [3, 4, 4, 4, 4, 4], 500)
        with self.assertRaisesRegex(r.ReleaseError, "world overview"):
            collection.import_collection(regional)
        first, _ = self.details()
        (first / "details").mkdir()
        with self.assertRaisesRegex(r.ReleaseError, "Nested"):
            collection.import_collection(self.overview)

    def test_corrupt_detail_rejected_before_upload(self):
        first, _ = self.details()
        path = first / im.FILENAME
        raw = path.read_bytes()
        path.write_bytes(raw[:-1] + bytes([raw[-1] ^ 1]))
        with self.assertRaises(r.ReleaseError):
            self.stage(self.overview)
        self.assertFalse(self.s3.objects)

    def test_publication_and_rollback_verify_every_detail(self):
        first = self.stage(self.overview)
        r.activate_release(self.store, first["release_id"], "absent", self.origin.verify)
        self.details()
        second = self.stage(self.overview)
        etag = self.store.head(r.POINTER)["ETag"]
        key = second["datasets"]["imagery"]["details"][1]["archive"]["object"]
        raw, meta = self.s3.objects[key]
        self.s3.objects[key] = (raw[:-1] + bytes([raw[-1] ^ 1]), meta)
        with self.assertRaises(r.ReleaseError):
            r.activate_release(self.store, second["release_id"], etag, self.origin.verify)
        self.s3.objects[key] = (raw, meta)

        class BadDetailOrigin(OriginSession):
            def get(self, url, headers, **kwargs):
                response = super().get(url, headers, **kwargs)
                if "/imagery/region-b/" in url:
                    response.data = response.data[:-1] + bytes([response.data[-1] ^ 1])
                return response

        bad = r.PublicOrigin("https://maps.example/basemap", "https://web.example", session=BadDetailOrigin(self.s3))
        with self.assertRaises(r.ReleaseError):
            r.activate_release(self.store, second["release_id"], etag, bad.verify)
        self.assertEqual(self.origin.verify_active(), first)
        r.activate_release(self.store, second["release_id"], etag, self.origin.verify)
        self.assertEqual(self.origin.verify_active(), second)
        r.activate_release(self.store, first["release_id"], self.store.head(r.POINTER)["ETag"], self.origin.verify)
        self.assertEqual(self.origin.verify_active(), first)

    def test_manifest_and_style_bind_detail(self):
        self.details()
        doc, styles, _ = self.build(self.overview)
        changed = copy.deepcopy(doc)
        changed["capabilities"]["imagery"]["details"][0]["max_native_zoom"] = 19
        changed["release_id"] = r.sha(r.canonical({k: v for k, v in changed.items() if k != "release_id"}))
        with self.assertRaises(r.ReleaseError):
            r.validate_manifest(changed)
        changed = copy.deepcopy(doc)
        style = json.loads(styles["hybrid-light"])
        style["sources"]["imagery-detail-region-a"]["attribution"] = "incorrect"
        raw = r.canonical(style)
        checksum = r.sha(raw)
        changed["styles"]["hybrid-light"].update(object=r.style_key("hybrid-light", checksum), sha256=checksum, bytes=len(raw))
        with self.assertRaises(r.ReleaseError):
            r.validate_style(raw, changed, "hybrid-light")
