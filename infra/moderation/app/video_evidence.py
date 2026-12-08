"""Bounded, private sampling of Media-normalized Ad videos for moderation.

No original upload, external URL, public derivative or client-supplied command is used.
"""
from __future__ import annotations

import json
import math
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any

from PIL import Image

MAX_VIDEO_BYTES = 200 * 1024 * 1024
MAX_DURATION_SECONDS = 300
MAX_FRAME_BYTES = 1024 * 1024
FRAME_COUNT = 6
SAMPLER_VERSION = "ad-mp4-uniform-v1"
_DEMUXERS = "mov,mp4,m4a,3gp,3g2,mj2"


class VideoEvidenceError(RuntimeError):
    pass


def _download(client: Any, item: dict, destination: Path) -> None:
    bucket = str(item.get("bucket") or "")
    key = str(item.get("object_key") or "")
    expected = int(item.get("size_bytes") or 0)
    if not bucket or not key or not 0 < expected <= MAX_VIDEO_BYTES:
        raise VideoEvidenceError("Invalid Ad video storage reference")
    response = client.get_object(bucket, key)
    total = 0
    deadline = time.monotonic() + 90
    try:
        with destination.open("xb") as output:
            while True:
                if time.monotonic() > deadline:
                    raise VideoEvidenceError("Video evidence download timed out")
                chunk = response.read(min(1024 * 1024, expected - total + 1))
                if not chunk:
                    break
                total += len(chunk)
                if total > expected:
                    raise VideoEvidenceError("Ad video size changed")
                output.write(chunk)
        if total != expected:
            raise VideoEvidenceError("Ad video is incomplete")
    finally:
        response.close()
        response.release_conn()


def _probe(path: Path) -> float:
    with tempfile.TemporaryFile() as output:
        result = subprocess.run(
            ["/usr/bin/prlimit", "--as=1073741824", "--cpu=10", "--fsize=65536", "--nofile=64", "--",
             "/usr/bin/ffprobe", "-v", "error", "-max_alloc", "67108864", "-protocol_whitelist", "file",
             "-format_whitelist", _DEMUXERS, "-select_streams", "V:0", "-show_entries",
             "stream=codec_name,width,height,duration:format=duration,format_name", "-of", "json", str(path)],
            stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.DEVNULL, timeout=15, check=False, shell=False,
        )
        if result.returncode or not 0 < output.tell() < 65536:
            raise VideoEvidenceError("Ad video probe failed")
        output.seek(0)
        data = json.load(output)
    stream = data["streams"][0]
    width, height = int(stream["width"]), int(stream["height"])
    duration = float(data["format"]["duration"])
    # Media emits a single H.264 MP4 rendition; do not broaden decoder admission.
    if (stream["codec_name"] != "h264" or not 0 < width <= 1920 or not 0 < height <= 1920
            or width * height > 1920 * 1080 or not math.isfinite(duration)
            or not 0 < duration <= MAX_DURATION_SECONDS):
        raise VideoEvidenceError("Ad video is outside the normalized Media contract")
    # Use the video stream timeline where available, not an audio-only tail.
    stream_duration = float(stream.get("duration") or duration)
    if not math.isfinite(stream_duration) or not 0 < stream_duration <= duration + 0.25:
        raise VideoEvidenceError("Invalid Ad video timeline")
    return min(duration, stream_duration)


def _sample_times(duration: float) -> list[float]:
    count = min(FRAME_COUNT, max(1, math.ceil(duration * 4)))
    if count == 1:
        return [0.0]
    end = max(0.0, min(duration * 0.90, duration - 0.15))
    return [end * i / (count - 1) for i in range(count)]


def _extract(path: Path, destination: Path, timestamp: float) -> bytes:
    result = subprocess.run(
        ["/usr/bin/prlimit", "--as=1073741824", "--cpu=12", f"--fsize={MAX_FRAME_BYTES}", "--nofile=64", "--",
         "/usr/bin/ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-xerror", "-max_alloc", "67108864",
         "-protocol_whitelist", "file", "-format_whitelist", _DEMUXERS, "-threads", "1", "-ss", f"{timestamp:.6f}",
         "-i", str(path), "-map", "0:V:0", "-an", "-sn", "-dn", "-map_metadata", "-1", "-filter_threads", "1",
         "-vf", "scale=640:640:force_original_aspect_ratio=decrease:force_divisible_by=2,setsar=1",
         "-frames:v", "1", "-c:v", "mjpeg", "-threads", "1", "-q:v", "4", "-f", "image2", "-n", str(destination)],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=18, check=False, shell=False,
    )
    if result.returncode or not destination.is_file() or not 0 < destination.stat().st_size <= MAX_FRAME_BYTES:
        raise VideoEvidenceError("Ad video frame extraction failed")
    with Image.open(destination) as image:
        if image.format != "JPEG" or not 0 < min(image.size) <= max(image.size) <= 640:
            raise VideoEvidenceError("Invalid extracted frame")
        image.verify()
    return destination.read_bytes()


def sample_ad_video(client: Any, item: dict) -> tuple[list[bytes], list[int]]:
    if (item.get("field") != "video" or item.get("purpose") != "ad_video"
            or str(item.get("content_type") or "").lower() != "video/mp4"):
        raise VideoEvidenceError("Expected a normalized Ad video")
    # TemporaryDirectory uses private permissions; no frames are uploaded or retained.
    with tempfile.TemporaryDirectory(prefix="aos-ad-evidence-") as directory:
        work = Path(directory)
        path = work / "video.mp4"
        _download(client, item, path)
        duration = _probe(path)
        timestamps = _sample_times(duration)
        frames = [_extract(path, work / f"frame-{index}.jpg", stamp) for index, stamp in enumerate(timestamps)]
        return frames, [round(stamp * 1000) for stamp in timestamps]
