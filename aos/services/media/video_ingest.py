"""Bounded, local normalization for ordinary client videos (Ads and private Chat).

Shorts still uses its asynchronous composition worker; this path does not expose
original uploads. Callers hold the host-local format admission slot.
"""
from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

from aos.services.media.video_container_probe import DEMUXERS, InvalidVideo, ProbeUnavailable, probe_video_file

TRANSCODE_TIMEOUT_SECONDS = 120
# Keep the original/display contract separate. Output is always a portable MP4.
_OUTPUT_FILTER = (
    "scale=w='if(gte(iw,ih),min(1920,iw),min(1080,iw))':"
    "h='if(gte(iw,ih),min(1080,ih),min(1920,ih))':"
    "force_original_aspect_ratio=decrease:force_divisible_by=2,setsar=1"
)


def normalize_video_file(source: Path, destination: Path, *, max_size_bytes: int,
                         max_duration_seconds: int | None) -> dict:
    if not shutil.which("/usr/bin/ffmpeg") or not shutil.which("/usr/bin/prlimit"):
        raise ProbeUnavailable("Video normalization tools are unavailable.")
    max_duration = float(max_duration_seconds or 86400)
    original = probe_video_file(source, max_duration=max_duration)
    # Only fixed binaries/options, server policy limits and resolved local paths
    # enter this argument vector. Never accept client arguments or invoke a shell.
    try:
        result = subprocess.run(
            [
                "/usr/bin/prlimit", "--as=2147483648", "--cpu=120", f"--fsize={max_size_bytes}", "--nofile=64", "--",
                "/usr/bin/ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-xerror", "-max_alloc", "134217728",
                "-protocol_whitelist", "file", "-format_whitelist", DEMUXERS, "-threads", "2", "-i", str(source.resolve()),
                "-map", "0:V:0", "-map", "0:a:0?", "-map_metadata", "-1", "-map_chapters", "-1",
                "-sn", "-dn", "-filter_threads", "2", "-vf", _OUTPUT_FILTER, "-fpsmax", "60",
                "-c:v", "libx264", "-preset", "veryfast", "-crf", "23", "-pix_fmt", "yuv420p", "-threads", "2",
                "-c:a", "aac", "-b:a", "128k", "-ac", "2", "-ar", "48000", "-movflags", "+faststart",
                "-f", "mp4", "-n", str(destination.resolve()),
            ],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            timeout=TRANSCODE_TIMEOUT_SECONDS, check=False, shell=False,
        )
    except FileNotFoundError as exc:
        raise ProbeUnavailable("Video normalization tools are unavailable.") from exc
    except subprocess.TimeoutExpired as exc:
        raise ProbeUnavailable("Video normalization exceeded the processing time budget.") from exc
    except OSError as exc:
        raise ProbeUnavailable("Video normalization could not be started.") from exc
    if result.returncode != 0 or not destination.is_file() or not 0 < destination.stat().st_size <= max_size_bytes:
        raise InvalidVideo("Video could not be normalized within configured limits.")
    # Re-probe the actual rendition. Allow a small frame/audio rounding margin,
    # but never use untrusted client metadata or silently publish truncated media.
    output = probe_video_file(destination, max_duration=max_duration + 0.25,
                              allowed_codecs=frozenset({"h264"}), max_width=1920, max_height=1920,
                              max_pixels=1920 * 1080)
    if output["duration"] > max_duration:
        raise InvalidVideo("Video duration exceeds the allowed limit.")
    if abs(output["duration"] - original["duration"]) > 0.25:
        raise InvalidVideo("Normalized video duration differs from the source.")
    return output
