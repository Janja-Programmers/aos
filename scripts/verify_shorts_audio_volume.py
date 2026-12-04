"""Isolated source/FFmpeg smoke check; requires ffmpeg and ffprobe on PATH."""
import ast, pathlib, subprocess, tempfile, math, json
from typing import Any
from array import array
import sys
root=pathlib.Path(__file__).resolve().parents[1]
def load(path,names,ns):
    tree=ast.parse((root/path).read_text()); body=[n for n in tree.body if getattr(n,'name',None) in names]; assert len(body)==len(names); exec(compile(ast.Module(body=body,type_ignores=[]),str(path),'exec'),ns); return ns
class ShortsError(Exception):
    def __init__(self,msg,**kw): super().__init__(msg)
v=load('aos/services/shorts/validation.py',{'parse_volume'},{'Any':Any,'math':math,'ShortsError':ShortsError})['parse_volume']
for x in [0,1,.25,'0','0.5']: assert v(x,field='volume')==float(x)
for x in [True,None,'',-1,1.1,'nan','inf',[],{}]:
    try: v(x,field='volume'); raise AssertionError(x)
    except ShortsError: pass
print('API_VOLUME_VALIDATION=PASS',flush=True)
def run(cmd,msg):
    p=subprocess.run(cmd,capture_output=True); assert p.returncode==0,(msg,p.stderr.decode()[-2000:]); return p
ns=load('infra/video-processing/app/worker.py',{'VideoProcessingError','_audio_gain','_has_audio','_generate_mp4_original','_generate_mp4_with_sound'},{'Any':Any,'math':math,'subprocess':subprocess,'json':json,'get_settings':lambda: type('S',(),{'ffprobe_timeout_seconds':30})(),'_run':run})
with tempfile.TemporaryDirectory() as d:
    p=pathlib.Path(d); src=str(p/'input.mp4'); snd=str(p/'music.wav'); silent=str(p/'silent.mp4'); out=str(p/'out.mp4')
    run(['ffmpeg','-y','-f','lavfi','-i','color=c=blue:s=160x240:r=24:d=2','-f','lavfi','-i','sine=frequency=440:sample_rate=44100:duration=2','-c:v','libx264','-c:a','aac','-shortest',src],'fixture')
    run(['ffmpeg','-y','-f','lavfi','-i','sine=frequency=880:sample_rate=44100:duration=2',snd],'music')
    run(['ffmpeg','-y','-i',src,'-an','-c:v','copy',silent],'silent')
    def amplitudes():
        data=run(['ffmpeg','-v','error','-i',out,'-vn','-ac','1','-ar','44100','-f','f32le','-'],'decode').stdout
        x=array('f'); x.frombytes(data)
        if sys.byteorder != 'little': x.byteswap()
        x=x[22050:66150]; assert len(x)==44100
        def amplitude(f):
            angle=2*math.pi*f/44100
            real=sum(sample*math.cos(i*angle) for i,sample in enumerate(x))
            imag=sum(sample*math.sin(i*angle) for i,sample in enumerate(x))
            return 2*math.hypot(real,imag)/len(x)
        return tuple(amplitude(f) for f in (440,880))
    for orig,added in [(1,0),(0,1),(.8,.25),(0,0)]:
        ns['_generate_mp4_with_sound'](src,snd,out,2,{'volume':added},orig); a,b=amplitudes(); print(f'MIX original={orig} added={added}: amplitudes={a:.5f},{b:.5f}',flush=True)
        assert abs(a-.125*orig)<.015 and abs(b-.125*added)<.015
    for orig in [1,.25,0]:
        ns['_generate_mp4_original'](src,out,2,orig); a,b=amplitudes(); assert abs(a-.125*orig)<.015 and b<.003
    print('ORIGINAL_ONLY=PASS',flush=True)
    for added in [1,0]:
        ns['_generate_mp4_with_sound'](silent,snd,out,2,{'volume':added},.7); a,b=amplitudes(); assert a<.003 and abs(b-.125*added)<.015
    ns['_generate_mp4_original'](silent,out,2,0); a,b=amplitudes(); assert max(a,b)<.003
    print('SILENT_INPUT_AND_MUTE=PASS',flush=True)
