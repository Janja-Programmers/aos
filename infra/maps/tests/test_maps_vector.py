"""Phase 3: bounded vector sampling and the opt-in extrusion contract."""
import gzip
import io
import json
import struct
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from test_maps_release import field, varint, archive, glyph_fixture
from test_maps_cartography import layers, evaluate
import maps_cartography as c
import maps_release as r
import maps_vector as v


def layer(name, keys, values, features):
    return field(3, field(1, name.encode()) + b''.join(field(3, k.encode()) for k in keys)
                 + b''.join(field(4, val) for val in values)
                 + b''.join(field(2, field(2, b''.join(varint(t) for t in tags)) + field(3, geom)
                                  + field(4, b'\x09\x00\x00')) for tags, geom in features)
                 + field(15, 2) + field(5, 4096))


def tile():
    return (layer('building', ['render_height', 'render_min_height', 'hide_3d'],
                  [field(5, 30), field(5, 0), field(7, 1), field(1, b'bad'), field(5, 40)],
                  [([0, 0, 1, 1], 3), ([0, 0, 2, 2], 3), ([0, 3], 3), ([0, 0, 1, 4], 3), ([], 1)])
            + layer('transportation', ['class', 'layer'], [field(1, b'primary'), field(1, b'unknown'), field(6, 1)],
                    [([0, 0, 1, 2], 2), ([0, 1], 2)]))


def encode_dir(entries):
    previous = 0
    deltas = []
    for tid, *_ in entries:
        deltas.append(tid - previous)
        previous = tid
    return b''.join(map(varint, [len(entries), *deltas, *(e[1] for e in entries),
                                  *(e[3] for e in entries), *(e[2] + 1 for e in entries)]))


def sampled_archive(*, leaf=False, compressed=False):
    raw = bytearray(archive(compressed=compressed))
    metadata = json.dumps({'vector_layers': [{'id': name, 'fields': {k: 'String' for k in keys}} for name, keys in c.LAYER_FIELDS.items()]}).encode()
    pack = (lambda b: gzip.compress(b, mtime=0)) if compressed else (lambda b: b)
    metadata = pack(metadata)
    data = pack(tile())
    tid = v.tile_id(14, 1, 2)
    entries = pack(encode_dir([(tid, 2, 0, len(data))]))
    root = pack(encode_dir([(tid, 0, 0, len(entries))])) if leaf else entries
    leaves = entries if leaf else b''
    start = 127
    meta_start = start + len(root)
    leaf_start = meta_start + len(metadata)
    tile_start = leaf_start + len(leaves)
    struct.pack_into('<11Q', raw, 8, start, len(root), meta_start, len(metadata), leaf_start, len(leaves), tile_start, len(data), 2, 1, 1)
    raw[97:99] = bytes([2 if compressed else 1] * 2)
    raw[start:tile_start+len(data)] = root + metadata + leaves + data
    return bytes(raw)


class VectorTests(unittest.TestCase):
    def test_hilbert_known_order(self):
        self.assertEqual(v.tile_id(0, 0, 0), 0)
        self.assertEqual([v.tile_id(1, x, y) for x, y in [(0,0),(0,1),(1,1),(1,0)]], [1,2,3,4])
        self.assertEqual([v.tile_id(2,x,y) for x,y in [(0,0),(1,0),(1,1),(0,1),(0,2),(0,3),(1,3),(1,2),(2,2),(2,3),(3,3),(3,2),(3,1),(2,1),(2,0),(3,0)]], list(range(5,21)))
        with self.assertRaises(r.ReleaseError): v.tile_id(1, 2, 0)

    def test_sample_root_and_leaf_gzip(self):
        for leaf in (False, True):
            for compressed in (False, True):
                raw = sampled_archive(leaf=leaf, compressed=compressed)
                a = v.Archive(io.BytesIO(raw), len(raw))
                sample = a.sample(14,1,2)
                self.assertEqual(sample['layers']['building']['building_status'], {'extrudable':1,'hidden_outline':1,'missing_or_invalid_height':2,'non_polygon':1})
                self.assertEqual(sample['layers']['transportation']['unclassified_road_values'], ['unknown'])
                self.assertIn('layer', sample['layers']['transportation']['observed_fields'])
                self.assertIsNone(a.sample(14, 0, 0))

    def test_report_bounds_and_missing_samples(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)/'world.pmtiles'; path.write_bytes(sampled_archive())
            report = v.inspect_samples(path, [(14,1,2),(14,0,0)])
            self.assertEqual(report['scope'], 'sampled_attributes_only')
            self.assertIsNone(report['samples'][1]['tile'])
            with self.assertRaises(r.ReleaseError): v.inspect_samples(path, [(14,1,2)]*2)
            with self.assertRaises(r.ReleaseError): v.inspect_samples(path, [(15,1,2)])

    def test_regional_inspection_requires_explicit_scope(self):
        raw = bytearray(sampled_archive())
        bounds = [339000000, -47000000, 420000000, 52000000]
        struct.pack_into("<4i", raw, 102, *bounds)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "regional.pmtiles"
            path.write_bytes(raw)
            with self.assertRaisesRegex(r.ReleaseError, "Global PMTiles bounds required"):
                v.inspect_samples(path, [])
            report = v.inspect_samples(path, [(14, 1, 2)], global_required=False)
            self.assertEqual(report["header"]["bounds_e7"], bounds)
            self.assertIsNotNone(report["samples"][0]["tile"])

    def test_directory_rejects_overlap_and_truncation(self):
        for raw in (b'\x80', encode_dir([(5,2,0,1),(6,1,0,1)]), encode_dir([(5,1,0,1)])+b'\x00'):
            with self.assertRaises(r.ReleaseError): v.directory(raw)

    def test_range_and_decompression_limits(self):
        raw = bytearray(sampled_archive()); struct.pack_into('<Q',raw,64,1)
        a = v.Archive(io.BytesIO(raw), len(raw))
        with self.assertRaises(r.ReleaseError): a.sample(14,1,2)
        with self.assertRaises(r.ReleaseError): v.unpack_block(gzip.compress(b'x'*(v.MAX_BLOCK+1)),2)
        with self.assertRaises(r.ReleaseError): v.unpack_block(b'x',3)

    def test_invalid_mvt_tag_indices(self):
        with self.assertRaises(r.ReleaseError): v.summarize_mvt(layer('building',['x'],[field(5,1)],[([0,2],3)]))
        with self.assertRaises(r.ReleaseError): v.summarize_mvt(b'\x80')

    def test_extrusion_optional_and_no_invented_height(self):
        for profile in c.STYLE_PROFILES:
            actual = layers(profile)
            extrusion = actual[c.BUILDING_3D_LAYER]
            self.assertEqual(extrusion['layout'], {'visibility':'none'})
            self.assertEqual(extrusion['minzoom'], 15)
            self.assertEqual(extrusion['paint']['fill-extrusion-height'], ['number',['get','render_height'],0])
            self.assertEqual(extrusion['paint']['fill-extrusion-base'], ['number',['get','render_min_height'],0])
            self.assertIn('building',actual)
            self.assertLess(list(actual).index(c.BUILDING_3D_LAYER),list(actual).index('poi-labels'))
        fields = dict(c.LAYER_FIELDS, building=['render_height'])
        self.assertNotIn(c.BUILDING_3D_LAYER, layers(fields=fields))
        self.assertFalse(c.buildings_3d_declared({'max_zoom':13,'layers':c.LAYER_FIELDS}))

    def test_height_validation_and_hidden_outline(self):
        for props in ({}, {'render_height':0}, {'render_height':True}, {'render_height':1501}, {'render_height':30,'render_min_height':30}, {'render_height':30,'render_min_height':'bad'}):
            self.assertEqual(v.building_status(props,3),'missing_or_invalid_height')
        for hidden in (True,1,'yes','TRUE'):
            self.assertEqual(v.building_status({'render_height':30,'hide_3d':hidden},3),'hidden_outline')
        self.assertEqual(v.building_status({'render_height':30},3),'extrudable')

    def test_extrusion_filter_matches_sample_eligibility(self):
        filter_ = layers()[c.BUILDING_3D_LAYER]['filter']
        cases = [{}, {'render_height':True}, {'render_height':'30'}, {'render_height':30},
                 {'render_height':30,'render_min_height':0}, {'render_height':30,'render_min_height':'bad'},
                 {'render_height':30,'render_min_height':35}, {'render_height':30,'render_min_height':-1},
                 {'render_height':30,'hide_3d':True}, {'render_height':30,'hide_3d':'YES'},
                 {'render_height':1501}]
        for props in cases:
            self.assertEqual(evaluate(filter_,props),v.building_status(props,3)=='extrudable',props)
        self.assertFalse(evaluate(filter_, {'render_height':30,'_geometry':'Point'}))

    def test_offline_cli_metadata_and_sample_modes(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)/'world.pmtiles'; path.write_bytes(sampled_archive(leaf=True, compressed=True))
            cmd = [sys.executable, str(Path(v.__file__).with_name('inspect-vector.py')), str(path)]
            result = subprocess.run(cmd+['--metadata-only'], capture_output=True, check=True, text=True)
            self.assertEqual(json.loads(result.stdout)['scope'],'metadata_and_root_only')
            result = subprocess.run(cmd+['--tile','14/1/2'], capture_output=True, check=True, text=True)
            self.assertEqual(json.loads(result.stdout)['samples'][0]['tile']['layers']['building']['building_status']['extrudable'],1)
            self.assertNotEqual(subprocess.run(cmd+['--tile','14/1/2','--metadata-only'],capture_output=True).returncode,0)

    def test_vertical_sort_is_schema_dependent(self):
        self.assertIn('line-sort-key',layers()['bridge-road-primary']['layout'])
        fields = dict(c.LAYER_FIELDS, transportation=['class','brunnel'])
        self.assertNotIn('line-sort-key',layers(fields=fields)['bridge-road-primary']['layout'])

    def test_capability_and_extrusion_tampering_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)/'world.pmtiles'; path.write_bytes(archive())
            doc, styles, _ = r.build_release(path,'test','https://maps.example/basemap',glyph_fixture(Path(tmp)/'glyphs'))
            self.assertEqual(doc['capabilities']['buildings_3d'], {'dataset_declared':True,'layer_id':'buildings-3d','min_zoom':15,'map_types':['default']})
            doc['capabilities']['buildings_3d']['dataset_declared'] = False
            payload = {k:v for k,v in doc.items() if k != 'release_id'}
            doc['release_id'] = r.sha(r.canonical(payload))
            with self.assertRaises(r.ReleaseError): r.validate_manifest(doc)
            profile = 'default-light'; style_doc = r.parse_json(styles[profile])
            next(i for i in style_doc['layers'] if i['id']=='buildings-3d')['layout']['visibility']='visible'
            raw = r.canonical(style_doc); digest = r.sha(raw)
            doc['styles'][profile].update({'object':r.style_key(profile,digest),'sha256':digest,'bytes':len(raw)})
            with self.assertRaises(r.ReleaseError): r.validate_style(raw,doc,profile)

    def test_schema_v4_rejected(self):
        with self.assertRaises(r.ReleaseError): r.validate_pointer({'schema_version':4,'release_id':'0'*64,'manifest':r.manifest_key('0'*64),'sha256':'0'*64})
