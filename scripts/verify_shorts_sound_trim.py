"""Exercise the actual trim parser and FFmpeg mixer using synthetic media."""
import ast
import json
import math
import pathlib
import re
import subprocess
import sys
import tempfile
from array import array
from typing import Any, Mapping

ROOT = pathlib.Path(__file__).resolve().parents[1]


def load(path, names, namespace):
    tree = ast.parse((ROOT / path).read_text())
    body = [node for node in tree.body if getattr(node, 'name', None) in names]
    assert len(body) == len(names)
    exec(compile(ast.Module(body=body, type_ignores=[]), str(path), 'exec'), namespace)
    return namespace


class ShortsError(Exception):
    def __init__(self, message, **kwargs):
        super().__init__(message)


parse = load('aos/services/shorts/validation.py', {'parse_sound_trim'}, {
    'Any': Any, 'Mapping': Mapping, 're': re, 'ShortsError': ShortsError,
})['parse_sound_trim']
assert parse({}) is None
assert parse({'sound_start_ms': 1000, 'sound_end_ms': 2000}) == (1000, 2000)
assert parse({'sound_start_ms': 0, 'sound_end_ms': 0}) == (0, 0)
for invalid in ({'sound_start_ms': 0}, {'sound_end_ms': 1}, *(
    {'sound_start_ms': a, 'sound_end_ms': b}
    for a, b in [(None, 1), (True, 1), (0, 1.5), (-1, 1), (1, 1), (2, 1), (0, 600001)]
)):
    try:
        parse(invalid)
    except ShortsError:
        pass
    else:
        raise AssertionError(invalid)
print('SOUND_TRIM_REQUEST_VALIDATION=PASS', flush=True)


def run(command, message):
    result = subprocess.run(command, capture_output=True, timeout=60)
    assert result.returncode == 0, (message, result.stderr.decode()[-2000:])
    return result


worker = load('infra/video-processing/app/worker.py', {
    'VideoProcessingError', '_audio_gain', '_has_audio', '_generate_mp4_with_sound',
}, {'Any': Any, 'math': math, 'subprocess': subprocess, 'json': json,
    'get_settings': lambda: type('Settings', (), {'ffprobe_timeout_seconds': 30})(), '_run': run})

with tempfile.TemporaryDirectory() as temp:
    root = pathlib.Path(temp)
    source = str(root / 'source.mp4')
    silent = str(root / 'silent.mp4')
    music = str(root / 'music.wav')
    output = str(root / 'output.mp4')
    run(['ffmpeg', '-y', '-f', 'lavfi', '-i', 'color=c=blue:s=160x240:r=24:d=3',
         '-f', 'lavfi', '-i', 'sine=frequency=440:sample_rate=44100:duration=3',
         '-c:v', 'libx264', '-c:a', 'aac', '-shortest', source], 'video fixture')
    run(['ffmpeg', '-y', '-i', source, '-an', '-c:v', 'copy', silent], 'silent fixture')
    # Different frequencies before, inside and after the selected interval.
    run(['ffmpeg', '-y', *sum((['-f', 'lavfi', '-i', f'sine=frequency={f}:sample_rate=44100:duration=1']
         for f in (660, 880, 1100)), []), '-filter_complex', '[0:a][1:a][2:a]concat=n=3:v=0:a=1', music], 'music fixture')

    def frequencies(start, end):
        result = run(['ffmpeg', '-v', 'error', '-i', output, '-vn', '-ac', '1', '-ar', '44100', '-f', 'f32le', '-'], 'decode')
        samples = array('f')
        samples.frombytes(result.stdout)
        if sys.byteorder != 'little':
            samples.byteswap()
        samples = samples[round(start * 44100):round(end * 44100)]
        assert len(samples) == round(end * 44100) - round(start * 44100)
        def amplitude(freq):
            angle = 2 * math.pi * freq / 44100
            real = sum(x * math.cos(i * angle) for i, x in enumerate(samples))
            imag = sum(x * math.sin(i * angle) for i, x in enumerate(samples))
            return 2 * math.hypot(real, imag) / len(samples)
        return [amplitude(freq) for freq in (440, 660, 880, 1100)]

    mix = worker['_generate_mp4_with_sound']
    for input_path, original in [(source, 0.8), (silent, 0)]:
        mix(input_path, music, output, 3, {'start_ms': 1000, 'duration_ms': 1000, 'volume': 0.5}, original)
        early = frequencies(0.2, 0.8)
        late = frequencies(1.3, 2.7)
        print(f'TRIM original={original}: selected={early}, after_end={late}', flush=True)
        assert abs(early[0] - 0.125 * original) < 0.015
        assert abs(early[2] - 0.0625) < 0.015
        assert max(early[1], early[3]) < 0.004
        assert abs(late[0] - 0.125 * original) < 0.015
        assert max(late[1:]) < 0.004
    print('EXACT_SEGMENT_NO_OUTSIDE_AUDIO_AND_SILENCE_PADDING=PASS', flush=True)
    mix(silent, music, output, 3, {'start_ms': 1000, 'duration_ms': 50, 'volume': 1}, 0)
    assert frequencies(0.005, 0.04)[2] > 0.07
    assert max(frequencies(0.15, 0.5)) < 0.004
    print('SUB_100MS_TRIM=PASS', flush=True)
    mix(silent, music, output, 3, {'start_ms': 0, 'duration_ms': 0, 'volume': 1}, 0)
    assert frequencies(0.2, 0.8)[1] > 0.09
    assert frequencies(1.2, 1.8)[2] > 0.09
    assert frequencies(2.2, 2.8)[3] > 0.09
    print('UNTRIMMED_SOUND=PASS', flush=True)
