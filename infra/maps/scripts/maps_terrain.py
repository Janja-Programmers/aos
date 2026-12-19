"""Bounded, offline terrain package generation/validation (PMTiles v3).

No network or Frappe dependency. The raster builder is isolated from the
standard-library publication validator. Regional coverage is explicit; no
missing pixel is replaced with sea level. Not a planet-scale tiler.
"""
from __future__ import annotations

import math
import re
import tempfile
from pathlib import Path
from urllib.parse import urlsplit

from maps_release import (canonical, digest, exact, file_identity,
                          integer, parse_json, require, sha, version)
from maps_vector import protobuf, tags, mvt_value
from maps_regional import (TILE_SIZE, MAX_TILE_BYTES, bounds_for, coverage_count, coverage_tiles, varint,
                           Writer as RegionalWriter, rgb_png, decode_rgb_png,
                           inspect_header as regional_header, validate_archive as regional_validate)

CONTOUR_INTERVAL = 100  # metres; regional preview, not survey-grade
PROFILES = ('terrain-light', 'terrain-dark')
SOURCES = {'dem': ('elevation', 'dem.pmtiles', 2), 'contours': ('contours', 'contours.pmtiles', 1)}


def provenance(doc):
    exact(doc, ('dataset','source_url','source_sha256','license','license_url','attribution','vertical_datum','surface','units','generator'))
    for name, value in doc.items():
        require(isinstance(value,str) and 0 < len(value) <= 1024 and value == value.strip() and not any(ord(c)<32 for c in value), 'Invalid terrain provenance field: '+name)
    for field_name in ('source_url','license_url'):
        parsed = urlsplit(doc[field_name])
        require(parsed.scheme=='https' and parsed.hostname and not parsed.username and not parsed.password and not parsed.query and not parsed.fragment, 'Invalid terrain provenance URL')
    digest(doc['source_sha256'])
    require(doc['surface'] in ('DSM','DTM') and doc['units']=='meters', 'Specify DSM or DTM and elevations in metres')
    # The builder does not transform vertical datums. Input must already be metres.
    require(doc['generator']=='aos-terrain-v1', 'Unsupported terrain generator')
    return doc


def asset_key(kind, ver, checksum):
    require(kind in SOURCES, 'Unknown terrain archive')
    return f'basemap/elevation/{version(ver)}/{digest(checksum)}/{SOURCES[kind][1]}'


def descriptor(path, kind, ver):
    checksum, size = file_identity(path)
    with path.open('rb') as stream:
        probe = stream.read(16384)
    return {'object':asset_key(kind,ver,checksum), 'sha256':checksum, 'probe_sha256':sha(probe), 'bytes':size}


def validate_registry(doc):
    exact(doc, ('version','coverage','bounds_e7','tile_size','encoding','contour_interval_meters','provenance','archives'))
    version(doc['version']); coverage_count(doc['coverage'])
    require(isinstance(doc['bounds_e7'], list) and all(type(v) is int for v in doc['bounds_e7']) and doc['bounds_e7']==bounds_for(doc['coverage']), 'Invalid terrain bounds')
    require(doc['tile_size']==TILE_SIZE and doc['encoding']=='terrarium' and doc['contour_interval_meters']==CONTOUR_INTERVAL, 'Unsupported terrain encoding')
    provenance(doc['provenance']); exact(doc['archives'], SOURCES)
    for kind, d in doc['archives'].items():
        exact(d, ('object','sha256','probe_sha256','bytes'))
        require(d['object']==asset_key(kind,doc['version'],d['sha256']), 'Invalid elevation object key')
        digest(d['probe_sha256']); integer(d['bytes'], 127, 5*1024**4)
    return doc


def metadata(kind, coverage):
    doc={'name':'AOS '+kind,'format':'png' if kind=='dem' else 'pbf','aos_coverage':coverage}
    if kind=='dem': doc['encoding']='terrarium'
    else: doc['vector_layers']=[{'id':'contour','fields':{'elevation':'Number'},'minzoom':coverage[0],'maxzoom':coverage[-1]}]
    return doc


class Writer(RegionalWriter):
    def finish(self, output, kind, coverage):
        super().finish(output, SOURCES[kind][2], coverage, metadata(kind, coverage))


# Exactly the original inclusive 24-bit physical interval
# [20768*256, 42768*256] == [0x512000, 0xa71000]. Match whole 256-pixel
# scanlines in the standard-library regex engine instead of Python work per
# pixel; country-scale full archive validation otherwise becomes expensive.
_VALID_TERRARIUM_ROW = re.compile(
    rb'(?:\x51[\x20-\xff].|[\x52-\xa6]..|\xa7[\x00-\x0f].|\xa7\x10\x00){256}', re.DOTALL)


def validate_png(raw):
    scan = decode_rgb_png(raw)
    stride = 256*3+1
    for i in range(0,len(scan),stride):
        require(_VALID_TERRARIUM_ROW.fullmatch(scan, i+1, i+stride) is not None, 'Elevation outside accepted physical range')




def validate_contour(raw):
    """Validate the exact single-layer, line-only MVT contract we produce."""
    tile = list(protobuf(raw))
    require(len(tile)==1 and tile[0][:2]==(3,2), 'Invalid contour tile layer')
    fields = list(protobuf(tile[0][2]))
    require(all((f,w) in ((1,2),(2,2),(3,2),(4,2),(5,0),(15,0)) for f,w,_ in fields), 'Invalid contour layer field')
    for f,w,value in ((1,2,b'contour'),(3,2,b'elevation'),(5,0,4096),(15,0,2)):
        require([v for k,wire,v in fields if (k,wire)==(f,w)]==[value], 'Invalid contour layer schema')
    values = [mvt_value(v) for f,w,v in fields if (f,w)==(4,2)]
    require(all(type(v) is int and -12000<=v<=10000 and v%CONTOUR_INTERVAL==0 for v in values) and values==sorted(set(values)), 'Invalid contour elevation')
    for f,w,feature in fields:
        if (f,w)!=(2,2): continue
        parts = list(protobuf(feature))
        require([p[:2] for p in parts]==[(2,2),(3,0),(4,2)] and parts[1][2]==2, 'Invalid contour feature type')
        pair=list(tags(parts[0][2])); geom=list(tags(parts[2][2]))
        require(len(pair)==2 and pair[0]==0 and pair[1]<len(values), 'Invalid contour feature tags')
        require(len(geom)>=6 and geom[0]==9 and geom[3]&7==2 and geom[3]>>3>=1 and len(geom)==4+2*(geom[3]>>3), 'Invalid contour line commands')
        coords=geom[1:3]+geom[4:]; x=y=0
        for dx,dy in zip(coords[::2],coords[1::2],strict=True):
            x+=(dx>>1)^-(dx&1); y+=(dy>>1)^-(dy&1)
            require(0<=x<=4096 and 0<=y<=4096, 'Contour line outside tile')


def inspect_header(raw, size, kind, coverage):
    return regional_header(raw, size, SOURCES[kind][2], coverage)


def validate_archive(path, kind, coverage):
    regional_validate(path, SOURCES[kind][2], coverage, metadata(kind, coverage),
                      validate_png if kind == 'dem' else validate_contour)


def import_package(root):
    require(root.is_dir() and not root.is_symlink(),'Invalid terrain package directory')
    paths={kind:root/name for kind,(_,name,_) in SOURCES.items()}
    config=root/'terrain.json'; require(config.is_file() and not config.is_symlink() and config.stat().st_size<=65536,'Invalid terrain config')
    raw=parse_json(config.read_bytes()); exact(raw,('version','coverage','provenance'))
    version(raw['version']); coverage_count(raw['coverage']); provenance(raw['provenance'])
    for kind,path in paths.items():
        require(path.is_file() and not path.is_symlink(),'Missing terrain archive')
        validate_archive(path,kind,raw['coverage'])
    registry={**raw,'bounds_e7':bounds_for(raw['coverage']),'tile_size':256,'encoding':'terrarium','contour_interval_meters':CONTOUR_INTERVAL,'archives':{kind:descriptor(path,kind,raw['version']) for kind,path in paths.items()}}
    return validate_registry(registry),paths


def add_terrain(style, terrain, base):
    dark=style['name'].endswith('-dark')
    bounds=[v/1e7 for v in terrain['bounds_e7']]; z,*_,max_z=terrain['coverage']
    for kind,(source,_,_) in SOURCES.items():
        d=terrain['archives'][kind]
        desc={'type':'raster-dem' if kind=='dem' else 'vector','url':'pmtiles://'+base+'/'+d['object'].removeprefix('basemap/'),'minzoom':z,'maxzoom':max_z,'bounds':bounds,'attribution':terrain['provenance']['attribution']}
        if kind=='dem': desc.update({'encoding':'terrarium','tileSize':256})
        style['sources'][source]=desc
    # Shade land surfaces, but leave water, roads and labels above the terrain.
    idx=next(i for i,layer in enumerate(style['layers']) if layer['id']=='water')
    style['layers'][idx:idx]=[
        {'id':'terrain-hillshade','type':'hillshade','source':'elevation','minzoom':z,'paint':{'hillshade-exaggeration':.45,'hillshade-shadow-color':'#101820' if dark else '#485345','hillshade-highlight-color':'#778579' if dark else '#ffffff','hillshade-accent-color':'#17241d' if dark else '#71836a'}},
        {'id':'terrain-contours','type':'line','source':'contours','source-layer':'contour','minzoom':max(z,8),'paint':{'line-color':'#87978b' if dark else '#8b8e71','line-width':.7,'line-opacity':.55}},
    ]
    style['metadata']['aos:terrain-version']=terrain['version']
    return style


def field(n, value):
    if isinstance(value,bytes): return varint(n*8+2)+varint(len(value))+value
    return varint(n*8)+varint(value)


def zigzag(n):
    return n*2 if n>=0 else -n*2-1


def contour_tile(grid):
    """Generate line-only MVT with shared tile-edge sample nodes (no labels)."""
    import contourpy
    import numpy as np
    generator=contourpy.contour_generator(z=grid, name='serial', line_type='Separate')
    lo,hi=float(np.min(grid)),float(np.max(grid)); features=[]; values=[]
    for level in range(math.ceil(lo/CONTOUR_INTERVAL)*CONTOUR_INTERVAL,math.floor(hi/CONTOUR_INTERVAL)*CONTOUR_INTERVAL+1,CONTOUR_INTERVAL):
        lines=generator.lines(level); val_idx=len(values); count=0
        for line in lines:
            pts=[]
            for x,y in line:
                p=(round(float(x)*16),round(float(y)*16))
                if not pts or p!=pts[-1]: pts.append(p)
            if len(pts)<2: continue
            require(all(0<=x<=4096 and 0<=y<=4096 for x,y in pts),'Contour geometry out of bounds')
            geom=[9,zigzag(pts[0][0]),zigzag(pts[0][1]),((len(pts)-1)<<3)|2]
            for (x,y),(px,py) in zip(pts[1:],pts[:-1]): geom.extend((zigzag(x-px),zigzag(y-py)))
            features.append(field(2,field(2,varint(0)+varint(val_idx))+field(3,2)+field(4,b''.join(map(varint,geom)))))
            count+=1
        if count: values.append(field(4,field(6,zigzag(level))))
    raw=field(3,field(1,b'contour')+b''.join(features)+field(3,b'elevation')+b''.join(values)+field(5,4096)+field(15,2))
    require(len(raw)<=MAX_TILE_BYTES,'Contour tile exceeds size budget')
    return raw


def build_package(source, config, output):
    """Reproject an operator-reviewed, gap-free GeoTIFF into a regional package."""
    import shutil
    import numpy as np
    import rasterio
    from rasterio.enums import MaskFlags, Resampling
    from rasterio.transform import from_bounds
    from rasterio.warp import reproject
    exact(config,('version','coverage','provenance')); version(config['version']); prov=provenance(config['provenance']); tiles=coverage_tiles(config['coverage'])
    require(source.is_file() and not source.is_symlink(),'Missing or unsafe source DEM')
    require(file_identity(source)[0]==prov['source_sha256'],'Source DEM checksum mismatch')
    output.mkdir(parents=False,exist_ok=False)
    try:
        with rasterio.Env(GDAL_PAM_ENABLED="NO"), rasterio.open(source) as src, tempfile.TemporaryFile() as d, tempfile.TemporaryFile() as c:
            require(src.driver=='GTiff' and src.count==1 and src.crs is not None and src.nodata is not None,'Require single-band georeferenced GeoTIFF with explicit nodata')
            require(all(Path(f).resolve()==source.resolve() for f in src.files),'DEM must be self-contained; external sidecars not accepted')
            require(set(src.mask_flag_enums[0]) <= {MaskFlags.nodata,MaskFlags.all_valid},'Unsupported source mask; normalize before build')
            require(src.scales==(1.0,) and src.offsets==(0.0,) and src.units[0] in (None,'m','metre','meter','metres','meters'),'Normalize DEM to metres, scale=1 and offset=0')
            dem,contours=Writer(d),Writer(c)
            half=math.pi*6378137
            for tid,z,x,y in tiles:
                step=2*half/(2**z); left=-half+x*step; top=half-y*step; right=left+step; bottom=top-step
                def sample(nodes):
                    # Contour grid has 257 nodes on the exact shared edge. Reproject
                    # both from the original DEM to avoid cumulative resampling.
                    extra=step/512 if nodes else 0
                    size=257 if nodes else 256
                    dst=np.full((size,size),np.nan,dtype=np.float32)
                    reproject(source=rasterio.band(src,1),destination=dst,src_nodata=src.nodata,dst_nodata=np.nan,dst_crs='EPSG:3857',dst_transform=from_bounds(left-extra,bottom-extra,right+extra,top+extra,size,size),resampling=Resampling.bilinear,num_threads=1,warp_mem_limit=64)
                    require(bool(np.isfinite(dst).all()) and float(dst.min())>=-12000 and float(dst.max())<=10000,'Missing or out-of-range elevation samples; no fill permitted')
                    return dst
                grid=sample(False); encoded=np.rint((grid.astype(np.float64)+32768)*256).astype(np.uint32)
                rgb=np.stack(((encoded>>16)&255,(encoded>>8)&255,encoded&255),axis=-1).astype(np.uint8)
                dem.add(tid,rgb_png(rgb.tobytes())); contours.add(tid,contour_tile(sample(True)))
            dem.finish(output/'dem.pmtiles','dem',config['coverage']); contours.finish(output/'contours.pmtiles','contours',config['coverage'])
        (output/'terrain.json').write_bytes(canonical(config))
        registry,_=import_package(output)
        require(file_identity(source)[0]==prov['source_sha256'],'Source DEM changed during build')
        return registry
    except BaseException:
        shutil.rmtree(output)
        raise
