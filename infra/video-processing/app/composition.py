"""Bounded portrait composition for reusable Shorts (local files only)."""
from __future__ import annotations

import json
import logging
import math
import os
import selectors
import subprocess
import time
from pathlib import Path

from app.config import get_settings
from app.composition_options import composition_options
from app.progress import report
from app.video_container_probe import DEMUXERS, InvalidVideo, ProbeUnavailable, probe_video_file

FPS = 30
WIDTH = 720
HEIGHT = 1280
STALL_SECONDS = 90
logger = logging.getLogger(__name__)


class CompositionError(RuntimeError):
    """Definitive local composition failure; never expose input paths or argv."""


def _clip_info(path: str, timeout: int) -> tuple[float, bool]:
    result = subprocess.run(  # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit
        ["ffprobe", "-v", "error", "-protocol_whitelist", "file", "-format_whitelist", DEMUXERS,
         "-show_entries", "stream=codec_type,duration:stream_disposition=attached_pic:format=duration,format_name", "-of", "json", path],
        capture_output=True, text=True, timeout=timeout, check=False,
    )
    try:
        if result.returncode:
            raise ValueError
        data = json.loads(result.stdout)
        video = next(s for s in data["streams"] if s["codec_type"] == "video" and not s.get("disposition", {}).get("attached_pic"))
        try:
            duration = float(video.get("duration") or 0)
        except (TypeError, ValueError):
            duration = 0.0
        if not math.isfinite(duration) or duration <= 0:
            try:
                duration = float(data.get("format", {}).get("duration") or 0)
            except (TypeError, ValueError):
                duration = 0.0
        if (not math.isfinite(duration) or duration <= 0
                or str(data.get("format", {}).get("format_name") or "") in {"mpeg", "mpegts"}):
            settings = get_settings()
            try:
                duration = float(probe_video_file(
                    Path(path), max_duration=settings.max_duration_seconds,
                    allowed_codecs=settings.allowed_video_codecs, max_width=settings.max_width,
                    max_height=settings.max_height, max_pixels=settings.max_pixels,
                    min_aspect_ratio=settings.min_aspect_ratio, max_aspect_ratio=settings.max_aspect_ratio,
                )["duration"])
            except (InvalidVideo, ProbeUnavailable) as exc:
                raise CompositionError("Composition duration could not be verified") from exc
        if not math.isfinite(duration) or duration < 1 / FPS:
            raise ValueError
        return duration, any(s["codec_type"] == "audio" for s in data["streams"])
    except (KeyError, StopIteration, TypeError, ValueError) as exc:
        raise CompositionError("Invalid composition input metadata") from exc


def _frames(seconds: float) -> int:
    if not math.isfinite(seconds) or seconds < 1 / FPS:
        raise CompositionError("Invalid composition duration")
    return math.floor(seconds * FPS + 1e-8)


def _seconds(frames: int) -> str:
    return f"{frames / FPS:.9f}"


def _video(index: int, label: str, width: int, height: int, frames: int, framing: str) -> str:
    # Normalize timestamps before framesync; use display aspect ratio (including SAR).
    prefix = f"[{index}:V:0]setpts=PTS-STARTPTS,fps={FPS}:start_time=0,trim=end_frame={frames},settb=1/{FPS},setpts=N"
    fit = (f"scale=w='max(2,trunc(min({width},{height}*dar)/2)*2)':"
           f"h='max(2,trunc(min({height},{width}/dar)/2)*2)',setsar=1")
    # Fill first scales the source down to a bounded square-pixel representation.
    # Crop in source space before upscaling, so extreme aspect ratios cannot allocate huge frames.
    fill = (f"crop=w='max(2,trunc(min(iw,ih*{width}/{height}/sar)/2)*2)':"
            f"h='max(2,trunc(min(ih,iw*sar*{height}/{width})/2)*2)',"
            f"scale={width}:{height},setsar=1")
    if framing == "fill":
        return f"{prefix},{fill},format=yuv420p[{label}]"
    if framing == "blur":
        # Blur a quarter-resolution cover background, then restore panel dimensions.
        bg_width, bg_height = max(2, width // 8 * 2), max(2, height // 8 * 2)
        background = (f"crop=w='max(2,trunc(min(iw,ih*{width}/{height}/sar)/2)*2)':"
                      f"h='max(2,trunc(min(ih,iw*sar*{height}/{width})/2)*2)',"
                      f"scale={bg_width}:{bg_height},setsar=1,gblur=sigma=5,scale={width}:{height},setsar=1")
        return (f"{prefix},split=2[{label}bginput][{label}fginput];"
                f"[{label}bginput]{background}[{label}bg];"
                f"[{label}fginput]{fit}[{label}fg];"
                f"[{label}bg][{label}fg]overlay=x=(W-w)/2:y=(H-h)/2:shortest=1,format=yuv420p[{label}]")
    return f"{prefix},{fit},pad={width}:{height}:(ow-iw)/2:(oh-ih)/2:black,format=yuv420p[{label}]"


def _audio(index: int, available: bool, label: str, frames: int) -> str:
    duration = _seconds(frames)
    source = f"[{index}:a:0]asetpts=PTS-STARTPTS,aresample=48000:async=1:first_pts=0" if available else "anullsrc=r=48000:cl=stereo"
    return (
        f"{source},aformat=sample_fmts=fltp:sample_rates=48000:channel_layouts=stereo,"
        f"apad,atrim=duration={duration},asetpts=PTS-STARTPTS[{label}]"
    )


def _input(path: str, threads: int, *, start: float = 0.0) -> list[str]:
    # Accurate input seek with default transcoding seek behavior; all filters
    # see local files only. No concat demuxer or relaxed safe-path flags.
    return ["-threads", str(threads), "-protocol_whitelist", "file", "-format_whitelist", DEMUXERS,
            *(["-ss", f"{start:.9f}"] if start else []), "-i", str(Path(path).resolve())]


def _run_composition(cmd: list[str], *, frames: int, timeout: int, stage: str) -> None:
    """Drain both pipes, keep bounded diagnostics, kill/reap on every exit.

    Progress is monotonic output frames/time, not a background liveness ping.
    This is intentionally local operational logging; client progress is separate.
    """
    started = last_progress = last_log = time.monotonic()
    frame = out_us = 0
    report("composing", 0, frames)
    partial = b""
    proc = subprocess.Popen(  # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit
        cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )
    try:
        with selectors.DefaultSelector() as selector:
            for stream in (proc.stdout, proc.stderr):
                assert stream is not None
                selector.register(stream, selectors.EVENT_READ)
            while selector.get_map():
                now = time.monotonic()
                if now - started >= timeout:
                    raise CompositionError("Composition exceeded stage deadline")
                if now - last_progress >= STALL_SECONDS:
                    raise CompositionError("Composition made no encoding progress")
                for key, _ in selector.select(timeout=0.5):
                    chunk = os.read(key.fileobj.fileno(), 8192)
                    if not chunk:
                        selector.unregister(key.fileobj)
                        continue
                    # Stderr is drained but not emitted (may contain file paths).
                    if key.fileobj is not proc.stdout:
                        continue
                    partial += chunk
                    lines = partial.split(b"\n")
                    partial = lines.pop()[-4096:]
                    for line in lines:
                        name, sep, value = line.partition(b"=")
                        if not sep or name not in {b"frame", b"out_time_us"}:
                            continue
                        try:
                            number = int(value)
                        except ValueError:
                            continue
                        if name == b"frame" and number > frame:
                            frame = number
                            report("composing", min(frame, frames), frames)
                            last_progress = time.monotonic()
                        if name == b"out_time_us" and number > out_us:
                            out_us = number
                            last_progress = time.monotonic()
                    if frame > frames + 1 or out_us > (frames / FPS + 0.25) * 1_000_000:
                        raise CompositionError("Composition exceeded output bounds")
                if now - last_log >= 15:
                    logger.info("Video composition stage=%s frames=%d expected=%d elapsed_seconds=%.1f", stage, frame, frames, now - started)
                    last_log = now
            if proc.wait(timeout=max(0.1, timeout - (time.monotonic() - started))):
                raise CompositionError("FFmpeg composition failed")
            if frame < 1 or abs(frame - frames) > 1:
                raise CompositionError("Composition frame count did not match duration")
        logger.info("Video composition finished stage=%s frames=%d elapsed_seconds=%.2f", stage, frame, time.monotonic() - started)
    except subprocess.TimeoutExpired as exc:
        raise CompositionError("Composition exceeded stage deadline") from exc
    finally:
        if proc.poll() is None:
            proc.kill()
        proc.wait()
        if proc.stdout is not None:
            proc.stdout.close()
        if proc.stderr is not None:
            proc.stderr.close()


def compose(source: str, creator: str, output: str, *, operation: str, max_duration: float,
            threads: int, probe_timeout: int, stage_timeout: int, start_ms: int = 0, end_ms: int = 0,
            composition_layout: str | None = None, source_framing: str | None = None, creator_framing: str | None = None) -> None:
    try:
        options = composition_options(operation, composition_layout, source_framing, creator_framing)
    except ValueError as exc:
        raise CompositionError(str(exc)) from exc
    layout, sf, cf = (options[k] for k in ("composition_layout", "source_framing", "creator_framing"))
    source_duration, source_audio = _clip_info(source, probe_timeout)
    creator_duration, creator_audio = _clip_info(creator, probe_timeout)
    if not math.isfinite(max_duration) or max_duration <= 0:
        raise CompositionError("Invalid maximum composition duration")
    threads = max(1, min(threads, 16))
    seek = 0.0
    if operation == "Side By Side":
        frames = _frames(min(source_duration, creator_duration, max_duration))
        if layout == "side_by_side":
            video = [_video(0, "left", WIDTH // 2, HEIGHT, frames, sf), _video(1, "right", WIDTH // 2, HEIGHT, frames, cf),
                     "[left][right]hstack=inputs=2:shortest=1,settb=1/30,setpts=N[v]"]
        elif layout == "top_bottom":
            video = [_video(0, "top", WIDTH, HEIGHT // 2, frames, sf), _video(1, "bottom", WIDTH, HEIGHT // 2, frames, cf),
                     "[top][bottom]vstack=inputs=2:shortest=1,settb=1/30,setpts=N[v]"]
        else:
            main = 0 if layout == "picture_in_picture" else 1
            framings = (sf, cf)
            # Fixed 240 x 426 inset with 24px right/bottom safe margin.
            video = [_video(main, "base", WIDTH, HEIGHT, frames, framings[main]),
                     _video(1 - main, "inset", 240, 426, frames, framings[1 - main]),
                     "[base][inset]overlay=x=456:y=830:shortest=1,settb=1/30,setpts=N[v]"]
        graph = ";".join([*video, _audio(1, creator_audio, "a", frames)])
    elif operation == "Segment":
        seek = start_ms / 1000.0
        segment = (end_ms - start_ms) / 1000.0
        if start_ms < 0 or segment <= 0 or segment > 60 or end_ms / 1000.0 > source_duration + 1 / FPS:
            raise CompositionError("Invalid reusable source segment")
        source_frames = _frames(min(segment, source_duration - seek))
        creator_frames = _frames(min(creator_duration, max_duration - source_frames / FPS))
        frames = source_frames + creator_frames
        graph = ";".join([
            _video(0, "sv", WIDTH, HEIGHT, source_frames, sf), _audio(0, source_audio, "sa", source_frames),
            _video(1, "cv", WIDTH, HEIGHT, creator_frames, cf), _audio(1, creator_audio, "ca", creator_frames),
            "[sv][sa][cv][ca]concat=n=2:v=1:a=1[vcat][a]",
            "[vcat]fps=30:start_time=0,settb=1/30,setpts=N[v]",
        ])
    else:
        raise CompositionError("Unsupported composition operation")
    command = ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
               "-filter_threads", str(threads), "-filter_complex_threads", str(threads),
               "-progress", "pipe:1", "-nostats", *_input(source, threads, start=seek), *_input(creator, threads),
               "-filter_complex", graph, "-map", "[v]", "-map", "[a]", "-map_metadata", "-1", "-map_chapters", "-1",
               "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p", "-threads", str(threads),
               "-r", str(FPS), "-fps_mode", "cfr", "-frames:v", str(frames), "-t", _seconds(frames),
               "-c:a", "aac", "-ar", "48000", "-ac", "2", "-movflags", "+faststart", output]
    # Bounded duration-derived stage deadline, never extend the configured cap.
    timeout = min(stage_timeout, max(90, math.ceil(30 + 8 * frames / FPS)))
    _run_composition(command, frames=frames, timeout=timeout, stage="duet" if operation == "Side By Side" else "stitch")
