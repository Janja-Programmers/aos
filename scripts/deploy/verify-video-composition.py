"""Offline synthetic composition smoke test for the exact candidate image.

Run inside the candidate container with no network, PYTHONPATH=/app. Does not
read credentials, connect to Redis/object storage or submit actual user work.
"""
from __future__ import annotations

import json
import math
import subprocess
import tempfile
import time
from pathlib import Path

from app import composition, worker


def run(*args: str) -> str:
    result = subprocess.run(
        list(args), check=True, capture_output=True, text=True, timeout=120,
    )
    return result.stdout


def fixture(path: Path, *, fps: str, clock: int, seconds: float, audio: int, color: str) -> None:
    run(
        "ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
        "-f", "lavfi", "-i", f"color={color}:s=160x120:r={fps}:d={seconds}",
        "-f", "lavfi", "-i", f"sine=frequency=440:sample_rate={audio}:duration={seconds}",
        "-c:v", "libx264", "-preset", "ultrafast", "-threads", "2", "-pix_fmt", "yuv420p",
        "-video_track_timescale", str(clock), "-c:a", "aac", str(path),
    )


def verify(path: Path, expected_frames: int) -> None:
    streams = json.loads(run("ffprobe", "-v", "error", "-show_streams", "-of", "json", str(path)))["streams"]
    video = next(s for s in streams if s["codec_type"] == "video")
    audio = next(s for s in streams if s["codec_type"] == "audio")
    assert (video["width"], video["height"]) == (720, 1280)
    assert video["codec_name"] == "h264" and video["pix_fmt"] == "yuv420p"
    assert video["avg_frame_rate"] == "30/1"
    assert abs(int(video["nb_frames"]) - expected_frames) <= 1
    assert abs(float(video["duration"]) - expected_frames / 30) <= 1 / 30
    assert audio["codec_name"] == "aac" and audio["sample_rate"] == "48000" and audio["channels"] == 2
    assert abs(float(audio["duration"]) - float(video["duration"])) < 0.1
    run("ffmpeg", "-nostdin", "-v", "error", "-xerror", "-threads", "2", "-i", str(path), "-f", "null", "-")


def main() -> None:
    print(run("ffmpeg", "-version").splitlines()[0], flush=True)
    with tempfile.TemporaryDirectory(prefix="aos_composition_smoke_") as tmp:
        directory = Path(tmp)
        cases = (
            ("short-mixed-clock", "60", 15360, 4.925, "287/12", 30000, 2.8743),
            ("long-source-mixed-clock", "30", 15360, 69.634, "359/12", 90000, 5.3813),
        )
        for case, source_fps, source_clock, source_duration, creator_fps, creator_clock, creator_duration in cases:
            case_dir = directory / case
            case_dir.mkdir()
            source, creator = case_dir / "source.mp4", case_dir / "creator.mp4"
            fixture(source, fps=source_fps, clock=source_clock, seconds=source_duration, audio=44100, color="red")
            fixture(creator, fps=creator_fps, clock=creator_clock, seconds=creator_duration, audio=48000, color="blue")
            source_seconds, _ = composition._clip_info(str(source), 15)
            creator_seconds, _ = composition._clip_info(str(creator), 15)
            print(f"CASE={case}", flush=True)
            for operation in ("Side By Side", "Segment"):
                label = "DUET" if operation == "Side By Side" else "STITCH"
                output = case_dir / f"{label}.mp4"
                started = time.monotonic()
                composition.compose(
                    str(source), str(creator), str(output), operation=operation,
                    max_duration=600, threads=2, probe_timeout=15, stage_timeout=90,
                    start_ms=1200, end_ms=2200,
                )
                frames = (math.floor(creator_seconds * 30 + 1e-8) + 30 if operation == "Segment"
                          else math.floor(min(source_seconds, creator_seconds) * 30 + 1e-8))
                verify(output, frames)
                print(f"{label}_COMPOSITION=PASS frames={frames} seconds={time.monotonic()-started:.2f}", flush=True)
                started = time.monotonic()
                worker._generate_thumbnail(str(output), str(case_dir / f"{label}-poster.jpg"))
                hls = case_dir / f"{label}-hls"
                hls.mkdir()
                worker._generate_hls(str(output), str(hls))
                master = (hls / "master.m3u8").read_text()
                assert master.count("#EXT-X-STREAM-INF") == 3
                for variant in range(3):
                    assert (hls / f"v{variant}.m3u8").is_file()
                    assert any(hls.glob(f"v{variant}_seg_*.ts"))
                worker._generate_storyboard(
                    str(output), str(case_dir / f"{label}-story.jpg"),
                    str(case_dir / f"{label}-story.json"), worker._duration(str(output)),
                )
                print(f"{label}_PLAYBACK_ASSETS=PASS seconds={time.monotonic()-started:.2f}", flush=True)
    print("VIDEO_COMPOSITION_SMOKE=PASS", flush=True)


if __name__ == "__main__":
    main()
