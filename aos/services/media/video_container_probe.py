"""Bounded local probe for recorder containers without usable movie headers.

Kept byte-identical with the video-processing companion's copy. No remote URLs,
client-controlled arguments or shell execution are accepted.
"""
from __future__ import annotations

import json
import math
import shutil
import subprocess
import tempfile
from pathlib import Path


class ProbeUnavailable(RuntimeError):
    """Required host tooling is unavailable; callers should retry after remediation."""


class InvalidVideo(ValueError):
    """The uploaded container cannot be verified."""


from aos.services.media.media_formats import VIDEO_CODECS as ALLOWED_CODECS, VIDEO_DEMUXERS as DEMUXERS

MAX_PROBE_OUTPUT = 16 * 1024 * 1024


def _probe(path: Path, arguments: list[str], *, max_output: int = MAX_PROBE_OUTPUT) -> str:
    if not shutil.which("/usr/bin/ffprobe") or not shutil.which("/usr/bin/prlimit"):
        raise ProbeUnavailable("Video verification tools are unavailable.")
    with tempfile.TemporaryFile() as output:
        try:
            result = subprocess.run(
                ["/usr/bin/prlimit", "--as=1610612736", "--cpu=25", f"--fsize={max_output}", "--nofile=64", "--",
                 "/usr/bin/ffprobe", "-v", "error", "-max_alloc", "134217728", "-protocol_whitelist", "file",
                 "-format_whitelist", DEMUXERS, *arguments, str(path.resolve())],
                stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.DEVNULL, timeout=35, check=False, shell=False,
            )
        except FileNotFoundError as exc:
            raise ProbeUnavailable("Video verification tools are unavailable.") from exc
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise InvalidVideo("Video verification did not complete within resource limits.") from exc
        if result.returncode != 0 or output.tell() >= max_output:
            raise InvalidVideo("Video container could not be verified within resource limits.")
        output.seek(0)
        try:
            return output.read(max_output).decode("utf-8")
        except UnicodeDecodeError as exc:
            raise InvalidVideo("Invalid video probe output.") from exc


def _number(value) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def _packet_duration(path: Path, video_index: int) -> float:
    # Chrome MediaRecorder can emit a WebM Segment without a Duration element.
    # Derive the timeline from stored packet timestamps, never the client's hint.
    text = _probe(path, ["-show_packets", "-show_entries", "packet=stream_index,pts_time,dts_time,duration_time",
                         "-of", "compact=p=0:nk=0"])
    first = None
    last = None
    video_packets = 0
    for line in text.splitlines():
        fields = dict(field.split("=", 1) for field in line.split("|") if "=" in field)
        timestamp = _number(fields.get("pts_time"))
        if timestamp is None:
            timestamp = _number(fields.get("dts_time"))
        if timestamp is None:
            continue
        duration = _number(fields.get("duration_time")) or 0.0
        if duration < 0:
            raise InvalidVideo("Video packet duration is invalid.")
        end = timestamp + duration
        if not math.isfinite(end):
            raise InvalidVideo("Video packet timeline is invalid.")
        first = timestamp if first is None else min(first, timestamp)
        last = end if last is None else max(last, end)
        if fields.get("stream_index") == str(video_index):
            video_packets += 1
    if not video_packets or first is None or last is None or last <= first:
        raise InvalidVideo("Video packet duration is unavailable.")
    return last - first


def probe_video_file(path: Path, *, max_duration: float = 86400, allowed_codecs=ALLOWED_CODECS,
                     max_width: int = 4096, max_height: int = 4096, max_pixels: int = 16777216,
                     min_aspect_ratio: float = 0.25, max_aspect_ratio: float = 4.0) -> dict:
    try:
        data = json.loads(_probe(path, ["-select_streams", "V:0", "-show_entries",
                                      "stream=index,codec_name,width,height,duration:format=duration,format_name",
                                      "-of", "json"], max_output=65536))
        stream = data["streams"][0]
        format_data = data["format"]
        width, height = int(stream["width"]), int(stream["height"])
        index = int(stream["index"])
        codec = str(stream["codec_name"])
    except (KeyError, IndexError, TypeError, ValueError, OverflowError) as exc:
        raise InvalidVideo("No valid video stream was found.") from exc
    if codec not in allowed_codecs:
        raise InvalidVideo("Video codec is not supported.")
    if not (0 < width <= max_width and 0 < height <= max_height and width * height <= max_pixels):
        raise InvalidVideo("Video dimensions exceed configured limits.")
    if not min_aspect_ratio <= width / height <= max_aspect_ratio:
        raise InvalidVideo("Video aspect ratio exceeds configured limits.")
    values = [_number(format_data.get("duration")), _number(stream.get("duration"))]
    duration = max((value for value in values if value is not None and value > 0), default=0.0)
    if duration <= 0 or str(format_data.get("format_name") or "") in {"mpeg", "mpegts"}:
        duration = max(duration, _packet_duration(path, index))
    if not math.isfinite(duration) or duration <= 0:
        raise InvalidVideo("Video duration is invalid.")
    if duration > max_duration:
        raise InvalidVideo("Video duration exceeds the allowed limit.")
    return {"duration": duration, "width": width, "height": height, "codec": codec,
            "format": str(format_data.get("format_name") or "")}
