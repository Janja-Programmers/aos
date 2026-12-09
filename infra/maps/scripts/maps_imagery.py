"""Offline, bounded regional RGB imagery pipeline. No provider or network dependency."""
from __future__ import annotations

from datetime import date
import math
import shutil
import tempfile
from pathlib import Path
from urllib.parse import urlsplit

from maps_release import canonical, digest, exact, file_identity, integer, parse_json, public_url, require, sha, version
import maps_regional as regional

PROFILES = ('satellite', 'hybrid-light', 'hybrid-dark')
MAX_ZOOM = 19
FILENAME = 'imagery.pmtiles'
TILE_TYPE = 2  # PMTiles PNG


def provenance(doc):
    exact(doc, ('dataset','source_url','source_sha256','license','license_url','attribution',
                'acquired_from','acquired_to','native_resolution_mm','review_reference',
                'commercial_use_approved','redistribution_approved','generator'))
    for key in ('dataset','source_url','source_sha256','license','license_url','attribution',
                'acquired_from','acquired_to','review_reference','generator'):
        value=doc[key]
        require(isinstance(value,str) and 0<len(value)<=1024 and value==value.strip() and not any(ord(c)<32 for c in value), 'Invalid imagery provenance: '+key)
    for key in ('source_url','license_url'):
        u=urlsplit(doc[key]); require(u.scheme=='https' and u.hostname and not u.username and not u.password and not u.query and not u.fragment,'Invalid imagery provenance URL')
    digest(doc['source_sha256']); integer(doc['native_resolution_mm'],1,100000000)
    try:
        start,end=(date.fromisoformat(doc[k]) for k in ('acquired_from','acquired_to'))
        valid=start<=end and start.isoformat()==doc['acquired_from'] and end.isoformat()==doc['acquired_to']
    except ValueError:
        valid=False
    require(valid,'Invalid imagery acquisition date range')
    require(doc['commercial_use_approved'] is True and doc['redistribution_approved'] is True,'Imagery requires reviewed commercial use and CDN redistribution rights')
    require(doc['generator']=='aos-imagery-v1','Unsupported imagery generator')
    return doc


def asset_key(ver, checksum):
    return f'basemap/imagery/{version(ver)}/{digest(checksum)}/{FILENAME}'


def metadata(coverage):
    return {'name':'AOS imagery','format':'png','aos_coverage':coverage,'aos_encoding':'rgb8'}


def inspect_header(raw,size,coverage):
    return regional.inspect_header(raw,size,TILE_TYPE,coverage,max_zoom=MAX_ZOOM)


def validate_registry(doc):
    exact(doc, ('version','coverage','bounds_e7','tile_size','encoding','provenance','archive'))
    version(doc['version']); regional.coverage_tiles(doc['coverage'],max_zoom=MAX_ZOOM)
    require(isinstance(doc['bounds_e7'],list) and all(type(v) is int for v in doc['bounds_e7']) and doc['bounds_e7']==regional.bounds_for(doc['coverage']), 'Invalid imagery bounds')
    require(doc['tile_size']==256 and doc['encoding']=='rgb8-png','Unsupported imagery encoding')
    provenance(doc['provenance'])
    a=doc['archive']; exact(a,('object','sha256','probe_sha256','bytes'))
    require(a['object']==asset_key(doc['version'],a['sha256']),'Invalid imagery object key')
    digest(a['probe_sha256']); integer(a['bytes'],127,5*1024**4)
    return doc


def import_package(root):
    require(root.is_dir() and not root.is_symlink(),'Invalid imagery package directory')
    config=root/'imagery.json'; path=root/FILENAME
    require(config.is_file() and not config.is_symlink() and config.stat().st_size<=65536,'Invalid imagery config')
    doc=parse_json(config.read_bytes()); exact(doc,('version','coverage','provenance'))
    version(doc['version']); regional.coverage_tiles(doc['coverage'],max_zoom=MAX_ZOOM); provenance(doc['provenance'])
    require(path.is_file() and not path.is_symlink(),'Missing imagery archive')
    regional.validate_archive(path,TILE_TYPE,doc['coverage'],metadata(doc['coverage']),regional.decode_rgb_png,max_zoom=MAX_ZOOM)
    checksum,size=file_identity(path)
    with path.open('rb') as stream: probe=stream.read(16384)
    registry={**doc,'bounds_e7':regional.bounds_for(doc['coverage']),'tile_size':256,'encoding':'rgb8-png',
              'archive':{'object':asset_key(doc['version'],checksum),'sha256':checksum,'probe_sha256':sha(probe),'bytes':size}}
    return validate_registry(registry),path


def add_imagery(style, imagery, base, profile):
    a=imagery['archive']; z,*_,max_z=imagery['coverage']
    source={'type':'raster','url':'pmtiles://'+public_url(base,a['object']),
            'tileSize':256,'bounds':[v/1e7 for v in imagery['bounds_e7']],
            'minzoom':z,'maxzoom':max_z,'attribution':imagery['provenance']['attribution']}
    raster={'id':'satellite-imagery','type':'raster','source':'imagery','paint':{'raster-opacity':1}}
    bg={'id':'background','type':'background','paint':{'background-color':'#25282b'}}
    if profile=='satellite':
        style['sources']={'imagery':source}; style['layers']=[bg,raster]
        # No vector labels, icons or glyph requests in the imagery-only profile.
        style.pop('glyphs'); style.pop('sprite')
        style['metadata']['aos:label-mode']='none'
    else:
        style['sources']['imagery']=source
        overlay=[]
        for layer in style['layers']:
            if layer['type']=='line' and layer['source-layer'] in ('transportation','boundary'):
                paint=layer['paint']; width=paint['line-width']
                if isinstance(width,list):
                    paint['line-width']=width[:3]+[v*.65 if i%2 else v for i,v in enumerate(width[3:])]
                else: paint['line-width']=width*.65
                if 'road-' in layer['id']:
                    paint['line-color']='#262a30' if layer['id'].endswith('-casing') else ('#f9d989' if any('road-'+v in layer['id'] for v in ('motorway','trunk','primary')) else '#f3f3ed')
                paint['line-opacity']=min(paint.get('line-opacity',1),.8)
                overlay.append(layer)
            elif layer['type']=='symbol' and layer['id']!='house-number-labels':
                paint=layer['paint']
                if layer['id']!='road-references':
                    paint.update({'text-color':'#ffffff','text-halo-color':'#20252c','text-halo-width':1.5})
                overlay.append(layer)
        style['layers']=[bg,raster,*overlay]
    style['name']='AOS '+profile; style['metadata']['aos:profile']=profile
    style['metadata']['aos:imagery-version']=imagery['version']
    return style


def build_package(source: Path, config: dict, output: Path):
    """Tile reviewed, display-ready RGBA GeoTIFF; reject nonopaque output samples."""
    import numpy as np
    import rasterio
    from rasterio.enums import ColorInterp, Resampling
    from rasterio.transform import from_bounds
    from rasterio.vrt import WarpedVRT
    exact(config,('version','coverage','provenance')); version(config['version']); prov=provenance(config['provenance'])
    tiles=regional.coverage_tiles(config['coverage'],max_zoom=MAX_ZOOM)
    require(source.is_file() and not source.is_symlink(),'Missing or unsafe imagery source')
    require(file_identity(source)[0]==prov['source_sha256'],'Source imagery checksum mismatch')
    output.mkdir(parents=False,exist_ok=False)
    try:
        with rasterio.Env(GDAL_PAM_ENABLED='NO'), rasterio.open(source) as src, tempfile.TemporaryFile() as stream:
            require(src.driver=='GTiff' and src.crs is not None and src.count==4 and src.dtypes==('uint8',)*4 and src.colorinterp==(ColorInterp.red,ColorInterp.green,ColorInterp.blue,ColorInterp.alpha), 'Require normalized georeferenced 8-bit RGBA GeoTIFF')
            require(src.nodata is None and src.scales==(1.0,)*4 and src.offsets==(0.0,)*4,'Normalize RGBA source, with alpha as sole validity mask')
            require(all(Path(f).resolve()==source.resolve() for f in src.files),'Imagery must be self-contained; external sidecars not accepted')
            writer=regional.Writer(stream); half=math.pi*6378137
            for tid,z,x,y in tiles:
                step=2*half/2**z; left=-half+x*step; top=half-y*step
                transform=from_bounds(left,top-step,left+step,top,256,256)
                with WarpedVRT(src,crs='EPSG:3857',transform=transform,width=256,height=256,resampling=Resampling.bilinear,src_alpha=4,dst_alpha=4,warp_mem_limit=64) as vrt:
                    rgba=vrt.read()
                require(rgba.shape==(4,256,256) and bool(np.all(rgba[3]==255)), 'Incomplete imagery coverage; normalize gaps/cloud masks before build')
                writer.add(tid,regional.rgb_png(np.moveaxis(rgba[:3],0,-1).tobytes()))
            writer.finish(output/FILENAME,TILE_TYPE,config['coverage'],metadata(config['coverage']),max_zoom=MAX_ZOOM)
        (output/'imagery.json').write_bytes(canonical(config))
        registry,_=import_package(output)
        require(file_identity(source)[0]==prov['source_sha256'],'Source imagery changed during build')
        return registry
    except BaseException:
        shutil.rmtree(output)
        raise
