"""Offline candidate-image smoke for all layout/framing pairs; no service I/O."""
from __future__ import annotations

import json
import subprocess
import tempfile
import time
from pathlib import Path

from app.composition import compose
from app.composition_options import DUET_LAYOUTS, FRAMINGS


def ffmpeg(*args):
    return subprocess.run(
        ["ffmpeg", "-nostdin", "-v", "error", "-y", *map(str, args)],
        check=True, capture_output=True, timeout=90,
    ).stdout


def fixture(path, color, size, fps, seconds):
    ffmpeg("-f", "lavfi", "-i", f"color={color}:s={size}:r={fps}:d={seconds}",
           "-f", "lavfi", "-i", f"sine=frequency=440:duration={seconds}",
           "-c:v", "libx264", "-threads", "2", "-pix_fmt", "yuv420p", "-c:a", "aac", path)


def verify(path, frames, positions, timestamp=0.25):
    streams = json.loads(subprocess.check_output(
        ["ffprobe", "-v", "error", "-show_streams", "-of", "json", str(path)], timeout=15,
    ))["streams"]
    video = next(s for s in streams if s["codec_type"] == "video")
    audio = next(s for s in streams if s["codec_type"] == "audio")
    assert (video["width"], video["height"], video["avg_frame_rate"]) == (720, 1280, "30/1")
    assert abs(int(video["nb_frames"]) - frames) <= 1
    assert abs(float(audio["duration"]) - float(video["duration"])) < 0.1
    ffmpeg("-xerror", "-threads", "2", "-i", path, "-f", "null", "-")
    pixels = ffmpeg("-ss", timestamp, "-i", path, "-frames:v", 1, "-f", "rawvideo", "-pix_fmt", "rgb24", "-")
    for x, y, color in positions:
        p = pixels[(y * 720 + x) * 3 : (y * 720 + x) * 3 + 3]
        assert p[color] > 180 and p[1] < 40
    return pixels


def main():
    points = {
        "side_by_side": [(180, 640, 0), (540, 640, 2)],
        "top_bottom": [(360, 320, 0), (360, 960, 2)],
        "picture_in_picture": [(360, 640, 0), (576, 1043, 2)],
        "reverse_picture_in_picture": [(576, 1043, 0), (360, 640, 2)],
    }
    with tempfile.TemporaryDirectory(prefix="aos_layout_smoke_") as temp:
        root = Path(temp)
        source, creator, output = (root / name for name in ("source.mp4", "creator.mp4", "out.mp4"))
        fixture(source, "red", "160x90", 60, 2)
        fixture(creator, "blue", "90x160", 24, 1)
        for layout in (*DUET_LAYOUTS, "sequential"):
            for framing in FRAMINGS:
                started = time.monotonic()
                stitch = layout == "sequential"
                compose(str(source), str(creator), str(output), operation="Segment" if stitch else "Side By Side",
                        max_duration=600, threads=2, probe_timeout=15, stage_timeout=90,
                        start_ms=500, end_ms=1500, composition_layout=layout,
                        source_framing=framing, creator_framing=framing)
                pixels = verify(output, 60 if stitch else 30, [(360, 640, 0)] if stitch else points[layout])
                if framing != "fit":
                    assert max(pixels[:3]) > 100
                if stitch:
                    verify(output, 60, [(360, 640, 2)], timestamp=1.25)
                print(f"LAYOUT={layout} FRAMING={framing} PASS seconds={time.monotonic()-started:.2f}", flush=True)
    print("VIDEO_LAYOUT_SMOKE=PASS", flush=True)


if __name__ == "__main__":
    main()
