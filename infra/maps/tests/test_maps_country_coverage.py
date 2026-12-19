"""Kenya-scale bounded PMTiles indexing; no real geographic content in fixtures."""
import struct
import tempfile
import unittest
from pathlib import Path

import maps_imagery as imagery
import maps_regional as reg
import maps_release as release
import maps_terrain as terrain

# Four z6 tiles completely enclose the Kenya vector archive's declared bbox.
KENYA_IMAGERY = [6, 38, 31, 39, 32, 14]
KENYA_TERRAIN = [6, 38, 31, 39, 32, 13]
KENYA_VECTOR_BOUNDS = [338679000, -48162760, 419768500, 46299310]


class CountryCoverageTests(unittest.TestCase):
    def test_country_budget_and_extent(self):
        self.assertEqual(reg.coverage_count(KENYA_IMAGERY, max_zoom=19), 349524)
        self.assertEqual(reg.coverage_count(KENYA_TERRAIN), 87380)
        west, south, east, north = reg.bounds_for(KENYA_IMAGERY)
        self.assertLessEqual(west, KENYA_VECTOR_BOUNDS[0])
        self.assertLessEqual(south, KENYA_VECTOR_BOUNDS[1])
        self.assertGreaterEqual(east, KENYA_VECTOR_BOUNDS[2])
        self.assertGreaterEqual(north, KENYA_VECTOR_BOUNDS[3])
        self.assertEqual(reg.coverage_count([0, 0, 0, 0, 0, 6]), 5461)
        # A world overview, overly wide projected rectangle, deeper national
        # pyramid, or malformed coverage must not gain a new unbounded budget.
        for coverage in ([0, 0, 0, 0, 0, 7], [6, 38, 31, 40, 32, 13],
                         [5, 19, 15, 19, 16, 12], [6, 38, 31, 39, 32, 15],
                         [6, 38, 31, 64, 32, 14], [6, 39, 31, 38, 32, 14]):
            with self.subTest(coverage=coverage), self.assertRaises(release.ReleaseError):
                reg.coverage_count(coverage, max_zoom=19)

    def test_full_kenya_imagery_index_and_inventory(self):
        # Tiny synthetic payloads test all 349,524 real XYZ index entries,
        # offsets and directory leaves, NOT actual imagery or build performance.
        with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryFile() as stream:
            path = Path(tmp) / 'country.pmtiles'
            writer = reg.Writer(stream)
            for tid, *_ in reg.coverage_tiles(KENYA_IMAGERY, max_zoom=19):
                writer.add(tid, b'x' * (1 + tid % 17))
            metadata = imagery.metadata(KENYA_IMAGERY)
            writer.finish(path, imagery.TILE_TYPE, KENYA_IMAGERY, metadata, max_zoom=19)
            with path.open('rb') as source:
                header = source.read(16384)
            fields = reg.inspect_header(header, path.stat().st_size, imagery.TILE_TYPE, KENYA_IMAGERY, max_zoom=19)
            self.assertEqual(fields[-3:], (349524,)*3)
            self.assertLessEqual(fields[0]+fields[1], 16384)
            leaves = reg.directory(reg.unpack_block(header[fields[0]:fields[0]+fields[1]], 2))
            self.assertEqual(len(leaves), (349524+1023)//1024)
            seen = 0

            def validate_payload(raw):
                nonlocal seen
                self.assertTrue(1 <= len(raw) <= 17)
                self.assertEqual(raw, b'x'*len(raw))
                seen += 1

            reg.validate_archive(path, imagery.TILE_TYPE, KENYA_IMAGERY, metadata,
                                 validate_payload, max_zoom=19)
            self.assertEqual(seen, 349524)
            # A falsified header count fails before enumerating a full index.
            with path.open('r+b') as source:
                source.seek(8+8*8)
                source.write(struct.pack('<Q', 349523))
            with self.assertRaises(release.ReleaseError):
                reg.validate_archive(path, imagery.TILE_TYPE, KENYA_IMAGERY, metadata,
                                     validate_payload, max_zoom=19)

    def test_terrarium_exact_interval(self):
        # Check both inclusive boundaries and adjacent out-of-range values.
        for value in (0x512000, 0x512001, 0x800000, 0xa70fff, 0xa71000):
            terrain.validate_png(reg.rgb_png(value.to_bytes(3, 'big')*65536))
        for value in (0x511fff, 0xa71001, 0, 0xffffff):
            # Only the LAST pixel is invalid; ensures entire scanline/PNG is checked.
            raw = reg.rgb_png(b'\x80\x00\x00'*65535 + value.to_bytes(3, 'big'))
            with self.subTest(value=value), self.assertRaises(release.ReleaseError):
                terrain.validate_png(raw)
