"""Regional imagery, canonical styles and release integrity tests."""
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
from test_maps_terrain import package as terrain_package
import maps_imagery as im
import maps_regional as reg
import maps_release as r

COVERAGE = [8,128,128,128,128,8]


def config():
    return {'version':'imagery-test','coverage':COVERAGE.copy(),'provenance':{
        'dataset':'Synthetic test fixture','source_url':'https://example.invalid/imagery',
        'source_sha256':'a'*64,'license':'Test fixture only','license_url':'https://example.invalid/license',
        'attribution':'Synthetic imagery','acquired_from':'2026-01-01','acquired_to':'2026-01-02',
        'native_resolution_mm':10000,'review_reference':'Test-only review',
        'commercial_use_approved':True,'redistribution_approved':True,'generator':'aos-imagery-v1'}}


def package(root):
    root.mkdir(); cfg=config(); (root/'imagery.json').write_bytes(r.canonical(cfg))
    writer=reg.Writer(io.BytesIO()); raw=reg.rgb_png(bytes((33,120,75))*256*256)
    for tid,*_ in reg.coverage_tiles(cfg['coverage'],max_zoom=im.MAX_ZOOM): writer.add(tid,raw)
    writer.finish(root/im.FILENAME,im.TILE_TYPE,cfg['coverage'],im.metadata(cfg['coverage']),max_zoom=im.MAX_ZOOM)
    return root


class ImageryTests(unittest.TestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory(); self.addCleanup(temp.cleanup); self.root=Path(temp.name)
        self.vector=self.root/'world.pmtiles'; self.vector.write_bytes(archive()); self.glyphs=glyph_fixture(self.root/'glyphs')
        self.s3=MemoryS3(); self.store=r.Store(self.s3,'maps'); self.origin=r.PublicOrigin('https://maps.example/basemap','https://web.example',session=OriginSession(self.s3))

    def build(self, imagery=None, terrain=None):
        return r.build_release(self.vector,'test','https://maps.example/basemap',self.glyphs,terrain,imagery)

    def stage(self, imagery=None, terrain=None):
        # This suite tests optional packages against a metadata-only vector fixture.
        with patch("maps_vector.inspect_global_coverage", return_value={"passed": True}):
            return r.publish(self.store,self.vector,'test','https://maps.example/basemap',self.glyphs,terrain,imagery)

    def test_optional_profiles_and_coverage(self):
        doc,_,_=self.build(); self.assertIsNone(doc['capabilities']['imagery']); self.assertNotIn('satellite',doc['map_types'])
        root=package(self.root/'imagery'); doc,styles,_=self.build(root)
        self.assertEqual(doc['schema_version'],7); self.assertEqual(set(styles),set(r.STYLE_PROFILES)|set(im.PROFILES))
        self.assertEqual(doc['capabilities']['imagery']['native_resolution_mm'],10000)
        self.assertEqual(doc['map_types']['satellite']['styles'],{'light':'satellite','dark':'satellite'})
        satellite=json.loads(styles['satellite']); self.assertNotIn('glyphs',satellite); self.assertNotIn('sprite',satellite)
        self.assertEqual(set(satellite['sources']),{'imagery'}); self.assertEqual([l['type'] for l in satellite['layers']],['background','raster'])
        self.assertEqual(doc['styles']['satellite']['label_mode'],'none')
        for profile in im.PROFILES:
            style=json.loads(styles[profile]); self.assertEqual(style['sources']['imagery']['bounds'],[v/1e7 for v in reg.bounds_for(COVERAGE)])
            self.assertEqual(style['sources']['imagery']['type'],'raster'); self.assertEqual(style['sources']['imagery']['attribution'],'Synthetic imagery')
            self.assertEqual(style['layers'][1]['id'],'satellite-imagery')
            if profile.startswith('hybrid'):
                self.assertEqual(set(style['sources']),{'basemap','imagery'}); self.assertIn('glyphs',style)
                self.assertTrue(all(l['type'] in ('line','symbol') for l in style['layers'][2:]))
                self.assertIn('road-primary',[l['id'] for l in style['layers']]); self.assertIn('place-labels',[l['id'] for l in style['layers']])
                self.assertNotIn('buildings-3d',[l['id'] for l in style['layers']])
        self.assertEqual(doc,self.build(root)[0]); self.assertNotIn('imagery',json.loads(styles['default-light'])['sources'])

    def test_all_four_map_types(self):
        doc,styles,_=self.build(package(self.root/'imagery'),terrain_package(self.root/'terrain'))
        self.assertEqual(set(doc['map_types']),{'default','terrain','satellite','hybrid'}); self.assertEqual(len(styles),9); self.assertEqual(doc['capabilities']['buildings_3d']['map_types'],['default','terrain'])
        self.assertNotIn('imagery',json.loads(styles['terrain-light'])['sources'])
        self.assertNotIn('elevation',json.loads(styles['hybrid-light'])['sources'])

    def test_licensing_and_dates_fail_closed(self):
        for key,value in [('commercial_use_approved',False),('redistribution_approved',1),('review_reference',''),('native_resolution_mm',0),('acquired_from','2026-02-01'),('acquired_to','not-a-date'),('source_url','http://example.invalid'),('source_sha256','bad')]:
            cfg=config(); cfg['provenance'][key]=value
            with self.subTest(key=key), self.assertRaises(r.ReleaseError): im.provenance(cfg['provenance'])

    def test_bounds_and_tile_budget(self):
        self.assertEqual(len(reg.coverage_tiles([19,1,1,1,1,19],max_zoom=im.MAX_ZOOM)),1)
        for c in ([19,0,0,0,0,20],[0,0,0,0,0,8],[8,0,0,256,0,8]):
            with self.assertRaises(r.ReleaseError): reg.coverage_tiles(c,max_zoom=im.MAX_ZOOM)

    def test_incomplete_or_corrupt_archive_rejected_before_publish(self):
        root=package(self.root/'imagery'); path=root/im.FILENAME
        raw=path.read_bytes(); path.write_bytes(raw[:-1]+bytes([raw[-1]^1]))
        with self.assertRaises(r.ReleaseError): self.stage(root)
        self.assertEqual(self.s3.objects,{})
        path.write_bytes(raw); path.unlink()
        with self.assertRaises(r.ReleaseError): self.stage(root)
        self.assertEqual(self.s3.objects,{})

    def test_activation_rollback_and_origin_integrity(self):
        first=self.stage(); r.activate_release(self.store,first['release_id'],'absent',self.origin.verify)
        second=self.stage(package(self.root/'imagery')); etag=self.store.head(r.POINTER)['ETag']
        key=second['datasets']['imagery']['archive']['object']; raw,meta=self.s3.objects[key]
        self.s3.objects[key]=(raw[:-1]+bytes([raw[-1]^1]),meta)
        with self.assertRaises(r.ReleaseError): r.activate_release(self.store,second['release_id'],etag,self.origin.verify)
        self.s3.objects[key]=(raw,meta)
        class BadOrigin(OriginSession):
            def get(self,url,headers,**kwargs):
                response=super().get(url,headers,**kwargs)
                if '/imagery/' in url: response.data=response.data[:-1]+bytes([response.data[-1]^1])
                return response
        bad=r.PublicOrigin('https://maps.example/basemap','https://web.example',session=BadOrigin(self.s3))
        with self.assertRaises(r.ReleaseError): r.activate_release(self.store,second['release_id'],etag,bad.verify)
        self.assertEqual(self.origin.verify_active()['release_id'],first['release_id'])
        r.activate_release(self.store,second['release_id'],etag,self.origin.verify)
        self.assertEqual(self.origin.verify_active()['release_id'],second['release_id'])
        r.activate_release(self.store,first['release_id'],self.store.head(r.POINTER)['ETag'],self.origin.verify)
        self.assertNotIn('imagery',self.origin.verify_active()['datasets'])

    def test_manifest_and_style_tamper_rejected(self):
        doc,styles,_=self.build(package(self.root/'imagery'))
        for mutate in (lambda d:d['datasets']['imagery']['archive'].update(object='basemap/imagery/../evil'),lambda d:d['datasets']['imagery']['bounds_e7'].__setitem__(0,1),lambda d:d['map_types'].pop('hybrid'),lambda d:d['capabilities']['imagery'].update(native_resolution_mm=1)):
            changed=copy.deepcopy(doc); mutate(changed); changed['release_id']=r.sha(r.canonical({k:v for k,v in changed.items() if k!='release_id'}))
            with self.assertRaises(r.ReleaseError): r.validate_manifest(changed)
        style=json.loads(styles['satellite']); style['sources']['imagery']['url']='https://example.invalid/tiles'; raw=r.canonical(style); checksum=r.sha(raw)
        changed=copy.deepcopy(doc); changed['styles']['satellite'].update(object=r.style_key('satellite',checksum),sha256=checksum,bytes=len(raw))
        with self.assertRaises(r.ReleaseError): r.validate_style(raw,changed,'satellite')
        pointer=r.pointer_for(doc); pointer['schema_version']=6
        with self.assertRaises(r.ReleaseError): r.validate_pointer(pointer)

    @unittest.skipUnless(all(importlib.util.find_spec(n) for n in ('numpy','rasterio')),'Optional isolated raster build dependencies unavailable')
    def test_geotiff_conversion_black_pixels_alpha_and_outside(self):
        import numpy as np
        import rasterio
        from rasterio.enums import ColorInterp
        from rasterio.transform import from_bounds
        step=2*math.pi*6378137/256; src=self.root/'source.tif'
        rgba=np.zeros((4,300,300),dtype=np.uint8); rgba[0,:,150:]=190; rgba[1,:,150:]=100; rgba[2,:,150:]=20; rgba[3]=255
        def write(data,bounds=(-.05*step,-1.05*step,1.05*step,.05*step)):
            with rasterio.open(src,'w',driver='GTiff',width=300,height=300,count=4,dtype='uint8',crs='EPSG:3857',transform=from_bounds(*bounds,300,300)) as dest:
                dest.colorinterp=(ColorInterp.red,ColorInterp.green,ColorInterp.blue,ColorInterp.alpha); dest.write(data)
        write(rgba); cfg=config(); cfg['provenance']['source_sha256']=r.file_identity(src)[0]
        a=im.build_package(src,cfg,self.root/'generated'); self.assertEqual(a,im.build_package(src,cfg,self.root/'generated2'))
        raw=(self.root/'generated'/im.FILENAME).read_bytes(); offset=im.inspect_header(raw,len(raw),COVERAGE)[6]
        pixels=np.frombuffer(reg.decode_rgb_png(raw[offset:]),dtype=np.uint8).reshape(256,769)[:,1:].reshape(256,256,3)
        self.assertEqual(pixels[100,10].tolist(),[0,0,0]); self.assertEqual(pixels[100,240].tolist(),[190,100,20])
        rgba[3,100:200,100:200]=0; write(rgba); cfg['provenance']['source_sha256']=r.file_identity(src)[0]
        with self.assertRaises(r.ReleaseError): im.build_package(src,cfg,self.root/'bad')
        self.assertFalse((self.root/'bad').exists())
        rgba[3]=255; write(rgba,bounds=(0,-step/2,step/2,0)); cfg['provenance']['source_sha256']=r.file_identity(src)[0]
        with self.assertRaises(r.ReleaseError): im.build_package(src,cfg,self.root/'outside')
        self.assertFalse((self.root/'outside').exists())
