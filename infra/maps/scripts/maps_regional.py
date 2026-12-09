"""Bounded regional PMTiles writer and strict tile inventory validation."""
import gzip
import math
import struct
import zlib
from maps_assets import png_chunk
from maps_release import ReleaseError, canonical, integer, parse_json, require
from maps_vector import directory, tile_id, unpack_block

TILE_SIZE = 256
MAX_TILES = 8192
MAX_TILE_BYTES = 2 * 1024 * 1024
MAX_ZOOM = 15

def bounds_for(coverage):
    z, x0, y0, x1, y1, _ = coverage
    n = 2**z
    def lat(y):
        return math.degrees(math.atan(math.sinh(math.pi * (1 - 2*y/n))))
    return [round(v*1e7) for v in (x0/n*360-180, lat(y1+1), (x1+1)/n*360-180, lat(y0))]


def coverage_tiles(coverage, *, max_zoom=MAX_ZOOM):
    require(isinstance(coverage, list) and len(coverage) == 6, 'Expected [minzoom,xmin,ymin,xmax,ymax,maxzoom]')
    z, x0, y0, x1, y1, max_z = coverage
    integer(z, 0, max_zoom); integer(max_z, z, max_zoom)
    for lo, hi in ((x0, x1), (y0, y1)):
        integer(lo, 0, 2**z-1); integer(hi, lo, 2**z-1)
    count = (x1-x0+1)*(y1-y0+1)*sum(4**i for i in range(max_z-z+1))
    require(count <= MAX_TILES, 'Regional tile budget exceeded')
    return sorted((tile_id(zz,x,y),zz,x,y) for zz in range(z,max_z+1)
                  for x in range(x0*2**(zz-z),(x1+1)*2**(zz-z))
                  for y in range(y0*2**(zz-z),(y1+1)*2**(zz-z)))


def varint(n):
    require(type(n) is int and n>=0, 'Invalid regional varint')
    out = bytearray()
    while n>=128:
        out.append((n&127)|128); n >>= 7
    out.append(n); return bytes(out)


def encode_directory(entries):
    prev=0; deltas=[]
    for tid,*_ in entries:
        deltas.append(tid-prev); prev=tid
    return b''.join(varint(n) for n in [len(entries),*deltas,*(e[1] for e in entries),*(e[3] for e in entries),*(e[2]+1 for e in entries)])


def gzip_bytes(raw):
    return gzip.compress(raw,mtime=0)


class Writer:
    """Sorted, clustered PMTiles writer with bounded leaf directories."""
    def __init__(self, stream):
        self.stream=stream; self.entries=[]; self.size=0

    def add(self, tid, raw):
        require(len(self.entries)<MAX_TILES and (not self.entries or tid>self.entries[-1][0]),'Regional tile order or count invalid')
        require(0<len(raw)<=MAX_TILE_BYTES,'Regional tile size exceeds limit')
        self.entries.append((tid,1,self.size,len(raw)))
        self.stream.write(raw); self.size+=len(raw)

    def finish(self, output, tile_type, coverage, metadata, *, max_zoom=MAX_ZOOM):
        require([e[0] for e in self.entries]==[t[0] for t in coverage_tiles(coverage, max_zoom=max_zoom)], 'Incomplete regional coverage')
        leaf=bytearray(); root_entries=[]
        for i in range(0,len(self.entries),256):
            block=gzip_bytes(encode_directory(self.entries[i:i+256]))
            root_entries.append((self.entries[i][0],0,len(leaf),len(block))); leaf.extend(block)
        root=gzip_bytes(encode_directory(root_entries)); meta=gzip_bytes(canonical(metadata))
        require(len(root)+127<=16384,'Regional root exceeds PMTiles probe')
        header=bytearray(127); header[:8]=b'PMTiles\x03'
        mo=127+len(root); lo=mo+len(meta); to=lo+len(leaf)
        count=len(self.entries)
        struct.pack_into('<11Q',header,8,127,len(root),mo,len(meta),lo,len(leaf),to,self.size,count,count,count)
        header[96:102]=bytes((1,2,1,tile_type,coverage[0],coverage[-1]))
        bounds=bounds_for(coverage); struct.pack_into('<4i',header,102,*bounds)
        header[118]=coverage[0]; struct.pack_into('<2i',header,119,(bounds[0]+bounds[2])//2,(bounds[1]+bounds[3])//2)
        self.stream.seek(0)
        with output.open('xb') as dest:
            dest.write(header+root+meta+leaf)
            while chunk:=self.stream.read(1024*1024): dest.write(chunk)


def rgb_png(rgb):
    require(len(rgb)==TILE_SIZE*TILE_SIZE*3,'Invalid RGB raster size')
    stride=TILE_SIZE*3
    scan=b''.join(b'\0'+rgb[i:i+stride] for i in range(0,len(rgb),stride))
    return b'\x89PNG\r\n\x1a\n'+png_chunk(b'IHDR',struct.pack('>IIBBBBB',TILE_SIZE,TILE_SIZE,8,2,0,0,0))+png_chunk(b'IDAT',zlib.compress(scan,6))+png_chunk(b'IEND',b'')


def decode_rgb_png(raw):
    require(raw.startswith(b'\x89PNG\r\n\x1a\n'),'Invalid regional PNG')
    pos=8; chunks=[]
    while pos<len(raw):
        require(len(raw)-pos>=12,'Truncated regional PNG')
        size=struct.unpack_from('>I',raw,pos)[0]; require(size<=len(raw)-pos-12,'Truncated PNG chunk')
        tag=raw[pos+4:pos+8]; data=raw[pos+8:pos+8+size]
        require(zlib.crc32(tag+data)==struct.unpack_from('>I',raw,pos+8+size)[0],'Regional PNG CRC mismatch')
        chunks.append((tag,data)); pos+=12+size; require(len(chunks)<=3,'Unexpected regional PNG chunks')
    require([t for t,_ in chunks]==[b'IHDR',b'IDAT',b'IEND'] and chunks[0][1]==struct.pack('>IIBBBBB',256,256,8,2,0,0,0) and chunks[-1][1]==b'','Invalid regional PNG format')
    stride=256*3+1; decoder=zlib.decompressobj()
    try: scan=decoder.decompress(chunks[1][1],stride*256+1)
    except zlib.error as exc: raise ReleaseError('Invalid regional PNG compression') from exc
    require(decoder.eof and not decoder.unused_data and not decoder.unconsumed_tail and len(scan)==stride*256 and all(scan[i]==0 for i in range(0,len(scan),stride)), 'Invalid regional raster')
    return scan


def inspect_header(raw, size, tile_type, coverage, *, max_zoom=MAX_ZOOM):
    require(len(raw)>=127 and raw[:8]==b'PMTiles\x03' and raw[96:102]==bytes((1,2,1,tile_type,coverage[0],coverage[-1])), 'Invalid regional PMTiles header')
    fields=struct.unpack_from('<11Q',raw,8); ro,rl,mo,ml,lo,ll,to,tl,*counts=fields
    count=len(coverage_tiles(coverage, max_zoom=max_zoom))
    require(ro==127 and 0<rl<=16384-127 and mo==ro+rl and ml>0 and lo==mo+ml and ll>0 and to==lo+ll and tl>0 and to+tl==size and counts==[count]*3,'Invalid regional archive layout')
    require(list(struct.unpack_from('<4i',raw,102))==bounds_for(coverage),'Regional header coverage mismatch')
    return fields


def validate_archive(path, tile_type, coverage, expected_metadata, validate_tile, *, max_zoom=MAX_ZOOM):
    size=path.stat().st_size
    with path.open('rb') as stream:
        ro,rl,mo,ml,lo,ll,to,tl,*_=inspect_header(stream.read(16384),size,tile_type,coverage,max_zoom=max_zoom)
        def read(off,length):
            require(0<length<=MAX_TILE_BYTES and off+length<=size,'Invalid regional read range')
            stream.seek(off); raw=stream.read(length); require(len(raw)==length,'Truncated regional archive'); return raw
        require(parse_json(unpack_block(read(mo,ml),2))==expected_metadata,'Regional metadata mismatch')
        root=directory(unpack_block(read(ro,rl),2)); tids=[]; leaf_end=0; tile_end=0
        for first,run,offset,length in root:
            require(run==0 and offset==leaf_end and offset+length<=ll,'Invalid regional leaf range')
            leaf_end+=length; entries=directory(unpack_block(read(lo+offset,length),2))
            require(entries[0][0]==first and len(entries)<=256,'Invalid regional leaf index')
            for tid,run,offset,length in entries:
                require(len(tids)<MAX_TILES and run==1 and offset==tile_end and offset+length<=tl,'Invalid regional tile range')
                tile_end+=length; tids.append(tid); raw=read(to+offset,length)
                validate_tile(raw)
        require(leaf_end==ll and tile_end==tl and tids==[t[0] for t in coverage_tiles(coverage, max_zoom=max_zoom)],'Incomplete regional tile inventory')


