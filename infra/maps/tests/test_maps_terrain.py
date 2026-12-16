"""Phase 4A terrain contract, publication and optional real raster builder tests."""
import copy
import importlib.util
import io
import json
import math
import tempfile
import unittest
from unittest.mock import patch
from pathlib import Path

from test_maps_release import archive, glyph_fixture, MemoryS3, OriginSession
import maps_release as r
import maps_terrain as t


COVERAGE=[8,128,128,128,128,8]


def config(coverage=None):
    return {'version':'terrain-test','coverage':coverage or COVERAGE.copy(),'provenance':{
        'dataset':'Synthetic test fixture only','source_url':'https://example.invalid/dem','source_sha256':'a'*64,
        'license':'Test fixture only','license_url':'https://example.invalid/license','units':'meters','attribution':'Synthetic elevation test','vertical_datum':'Test datum',
        'surface':'DTM','generator':'aos-terrain-v1'}}


def line_tile(level=100):
    f=t.field; v=t.varint
    # Line from (0,0) to (4096,4096).
    geom=b''.join(map(v,[9,0,0,10,8192,8192]))
    feature=f(2,b'\x00\x00')+f(3,2)+f(4,geom)
    return f(3,f(1,b'contour')+f(2,feature)+f(3,b'elevation')+f(4,f(6,t.zigzag(level)))+f(5,4096)+f(15,2))


def package(root, coverage=None):
    root.mkdir(); doc=config(coverage); (root/'terrain.json').write_bytes(r.canonical(doc))
    for kind,(_,name,_) in t.SOURCES.items():
        writer=t.Writer(io.BytesIO())
        raw=t.rgb_png(bytes((128,100,0))*256*256) if kind=='dem' else line_tile()
        for tid,*_ in t.coverage_tiles(doc['coverage']): writer.add(tid,raw)
        writer.finish(root/name,kind,doc['coverage'])
    return root


class TerrainTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory(); self.addCleanup(self.temp.cleanup); self.root=Path(self.temp.name)
        self.vector=self.root/'world.pmtiles'; self.vector.write_bytes(archive()); self.glyphs=glyph_fixture(self.root/'glyphs')
        self.s3=MemoryS3(); self.store=r.Store(self.s3,'maps'); self.origin=r.PublicOrigin('https://maps.example/basemap','https://web.example',session=OriginSession(self.s3))

    def build(self,terrain=None):
        return r.build_release(self.vector,'test','https://maps.example/basemap',self.glyphs,terrain)

    def stage(self,terrain=None):
        # This suite tests optional packages against a metadata-only vector fixture.
        with patch("maps_vector.inspect_global_coverage", return_value={"passed": True}):
            return r.publish(self.store,self.vector,'test','https://maps.example/basemap',self.glyphs,terrain)

    def test_coverage_limits_and_bounds(self):
        self.assertEqual(len(t.coverage_tiles([8,128,128,128,128,10])),21)
        self.assertEqual(t.bounds_for([0,0,0,0,0,0]),[-1800000000,-850511288,1800000000,850511288])
        for c in ([0,0,0,0,0,8],[8,-1,0,0,0,8],[8,0,0,0,0,16],[8,0,0,0,0,7],[8,1,0,0,0,8],[True,0,0,0,0,2]):
            with self.assertRaises(r.ReleaseError): t.coverage_tiles(c)

    def test_terrain_optional_and_3d_opt_in(self):
        doc,styles,_=self.build(); self.assertNotIn('terrain',doc['map_types']); self.assertIsNone(doc['capabilities']['terrain_3d'])
        root=package(self.root/'terrain'); doc,styles,_=self.build(root)
        self.assertEqual(doc['schema_version'],7); self.assertEqual(set(styles),set(r.STYLE_PROFILES)|set(t.PROFILES))
        self.assertEqual(doc['capabilities']['terrain_3d']['configuration'],{'source':'elevation','exaggeration':1})
        for name in t.PROFILES:
            style=json.loads(styles[name]); self.assertNotIn('terrain',style); self.assertEqual(style['sources']['elevation']['encoding'],'terrarium')
            self.assertEqual(style['sources']['elevation']['bounds'],[v/1e7 for v in doc['datasets']['terrain']['bounds_e7']])
            self.assertEqual(style['sources']['contours']['type'],'vector')
            ids=[l['id'] for l in style['layers']]; self.assertLess(ids.index('terrain-hillshade'),ids.index('water')); self.assertLess(ids.index('terrain-contours'),ids.index('road-primary'))
        self.assertNotIn('elevation',json.loads(styles['default-light'])['sources'])
        self.assertEqual(self.build(root)[0],doc)

    def test_publish_activate_and_rollback(self):
        first=self.stage(); r.activate_release(self.store,first['release_id'],'absent',self.origin.verify)
        doc=self.stage(package(self.root/'terrain')); self.assertEqual(r.validate_pointer(json.loads(self.s3.objects[r.POINTER][0]))['release_id'],first['release_id'])
        etag=self.store.head(r.POINTER)['ETag']; r.activate_release(self.store,doc['release_id'],etag,self.origin.verify)
        self.assertEqual(self.origin.verify_active()['release_id'],doc['release_id'])
        r.activate_release(self.store,first['release_id'],self.store.head(r.POINTER)['ETag'],self.origin.verify)
        self.assertNotIn('terrain',self.origin.verify_active()['datasets'])

    def test_corrupt_remote_and_public_range_blocks_activation(self):
        doc=self.stage(package(self.root/'terrain')); key=doc['datasets']['terrain']['archives']['dem']['object']; original,meta=self.s3.objects[key]
        self.s3.objects[key]=(original[:-1]+bytes([original[-1]^1]),meta)
        with self.assertRaises(r.ReleaseError): r.activate_release(self.store,doc['release_id'],'absent',self.origin.verify)
        self.s3.objects[key]=(original,meta)
        class CorruptTerrainOrigin(OriginSession):
            def get(self,url,headers,**kwargs):
                response=super().get(url,headers,**kwargs)
                if '/elevation/' in url: response.data=response.data[:-1]+bytes([response.data[-1]^1])
                return response
        bad=r.PublicOrigin('https://maps.example/basemap','https://web.example',session=CorruptTerrainOrigin(self.s3))
        with self.assertRaises(r.ReleaseError): r.activate_release(self.store,doc['release_id'],'absent',bad.verify)
        self.assertNotIn(r.POINTER,self.s3.objects)

    def test_incomplete_package_rejected_before_any_write(self):
        root=package(self.root/'terrain'); (root/'contours.pmtiles').unlink()
        with self.assertRaises(r.ReleaseError): self.stage(root)
        self.assertEqual(self.s3.objects,{})

    def test_invalid_png_and_contour(self):
        valid=t.rgb_png(bytes((128,100,0))*256*256); t.validate_png(valid)
        for raw in (valid[:-1],valid[:-1]+bytes([valid[-1]^1]),t.rgb_png(b'\0'*256*256*3)):
            with self.assertRaises(r.ReleaseError): t.validate_png(raw)
        t.validate_contour(line_tile(-100))
        for raw in (line_tile(123),line_tile()[:-1],b'\x00'):
            with self.assertRaises(r.ReleaseError): t.validate_contour(raw)

    def test_archive_header_and_coverage_tampering(self):
        root=package(self.root/'terrain'); p=root/'dem.pmtiles'; raw=bytearray(p.read_bytes()); raw[99]=1; p.write_bytes(raw)
        with self.assertRaises(r.ReleaseError): self.build(root)
        root=package(self.root/'terrain2'); cfg=config([8,128,128,128,128,9]); (root/'terrain.json').write_bytes(r.canonical(cfg))
        with self.assertRaises(r.ReleaseError): self.build(root)

    def test_provenance_and_manifest_tampering(self):
        root=package(self.root/'terrain'); doc,styles,_=self.build(root)
        for mutate in (lambda d:d['datasets']['terrain']['provenance'].update({'license':''}),lambda d:d['datasets']['terrain']['archives']['dem'].update({'object':'basemap/elevation/../../x'}),lambda d:d['capabilities']['terrain_3d']['configuration'].update({'source':'untrusted'}),lambda d:d['map_types'].pop('terrain')):
            altered=copy.deepcopy(doc); mutate(altered); altered['release_id']=r.sha(r.canonical({k:v for k,v in altered.items() if k!='release_id'}))
            with self.assertRaises(r.ReleaseError): r.validate_manifest(altered)
        style=json.loads(styles['terrain-light']); style['sources']['elevation']['url']='https://untrusted.example/tiles'; raw=r.canonical(style); checksum=r.sha(raw)
        altered=copy.deepcopy(doc); altered['styles']['terrain-light'].update({'sha256':checksum,'bytes':len(raw),'object':r.style_key('terrain-light',checksum)})
        with self.assertRaises(r.ReleaseError): r.validate_style(raw,altered,'terrain-light')

    def test_v5_pointer_rejected(self):
        with self.assertRaises(r.ReleaseError): r.validate_pointer({'schema_version':5,'release_id':'0'*64,'manifest':r.manifest_key('0'*64),'sha256':'0'*64})

    def test_writer_leaf_directories(self):
        coverage=[8,128,128,128,128,12]; root=package(self.root/'terrain',coverage)
        # 341 tiles => two leaves. Exercise full contour traversal without rendering.
        t.validate_archive(root/'contours.pmtiles','contours',coverage)

    @unittest.skipUnless(all(importlib.util.find_spec(n) for n in ('numpy','rasterio','contourpy')), 'Optional isolated raster builder dependencies unavailable')
    def test_real_geotiff_builder_gradient_and_nodata(self):
        import numpy as np
        import rasterio
        from rasterio.transform import from_bounds
        step=2*math.pi*6378137/256
        src=self.root/'test.tif'; grid=np.tile(np.linspace(0,500,300,dtype=np.float32),(300,1))
        def write(grid):
            with rasterio.open(src,'w',driver='GTiff',width=300,height=300,count=1,dtype='float32',crs='EPSG:3857',transform=from_bounds(-step*.05,-step*1.05,step*1.05,step*.05,300,300),nodata=-99999) as dest: dest.write(grid,1)
        write(grid); cfg=config(); cfg['provenance']['source_sha256']=r.file_identity(src)[0]
        built=t.build_package(src,cfg,self.root/'generated'); self.assertEqual(built,t.import_package(self.root/'generated')[0]); self.assertEqual(built['encoding'],'terrarium')
        self.assertEqual(built,t.build_package(src,cfg,self.root/'generated2'))
        # The archive contains actual non-flat encoded elevation pixels and contours.
        raw=(self.root/'generated'/'dem.pmtiles').read_bytes()
        offset=t.inspect_header(raw,len(raw),'dem',COVERAGE)[6]
        import zlib
        png=raw[offset:]; idat_length=int.from_bytes(png[33:37], 'big')
        scan=np.frombuffer(zlib.decompress(png[41:41+idat_length]),dtype=np.uint8).reshape(256,769)
        rgb=scan[:,1:].reshape(256,256,3).astype(np.float64)
        elevation=rgb[:,:,0]*256+rgb[:,:,1]+rgb[:,:,2]/256-32768
        self.assertGreater(float(elevation.max()-elevation.min()),400)
        raw=(self.root/'generated'/'contours.pmtiles').read_bytes()
        offset=t.inspect_header(raw,len(raw),'contours',COVERAGE)[6]
        from maps_vector import summarize_mvt
        self.assertGreater(summarize_mvt(raw[offset:])['contour']['features'],0)
        grid[100:200,100:200]=-99999; write(grid); cfg['provenance']['source_sha256']=r.file_identity(src)[0]
        with self.assertRaises(r.ReleaseError): t.build_package(src,cfg,self.root/'bad')
        self.assertFalse((self.root/'bad').exists())
