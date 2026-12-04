from __future__ import annotations

import re
import shutil
from pathlib import Path
from types import SimpleNamespace

import pytest
from app import worker
from app.download_branding import FONT_PATH, OUTRO_SECONDS, render_branding
from PIL import Image, ImageChops

pytestmark = pytest.mark.skipif(
	not shutil.which("ffmpeg") or not shutil.which("ffprobe") or not Path(FONT_PATH).is_file(),
	reason="FFmpeg and packaged DejaVu font required for real render tests",
)


def _worker_settings():
	return SimpleNamespace(
		max_width=4096,
		max_height=4096,
		max_pixels=16777216,
		min_aspect_ratio=0.25,
		max_aspect_ratio=4.0,
		allowed_video_codecs=("h264", "hevc", "vp8", "vp9", "av1", "mpeg4"),
		ffprobe_timeout_seconds=30,
		ffmpeg_timeout_seconds=1800,
		ffmpeg_threads=2,
	)


def _frame(path, time, dest):
	worker._run(
		["ffmpeg", "-y", "-ss", str(time), "-i", str(path), "-frames:v", "1", str(dest)],
		"Frame extraction failed",
	)
	with Image.open(dest) as image:
		return image.convert("RGB")


def _changed_region(image):
	background = Image.new("RGB", image.size, image.getpixel((image.width // 2, image.height // 2)))
	return ImageChops.difference(image, background).point(lambda value: 255 if value > 35 else 0).getbbox()


def _audio_mean(path, time):
	result = worker._run(
		[
			"ffmpeg",
			"-ss",
			str(time),
			"-i",
			str(path),
			"-t",
			"0.4",
			"-vn",
			"-af",
			"volumedetect",
			"-f",
			"null",
			"-",
		],
		"Audio probe failed",
	)
	match = re.search(r"mean_volume: (-?[\d.]+) dB", result.stderr)
	assert match is not None
	return float(match.group(1))


def test_branding_assets_use_transparency_and_bound_hostile_label(tmp_path):
	mark, outro, margin = render_branding(tmp_path, 320, 480, "%{metadata:title}:\\@sample\n" * 20)
	with Image.open(mark) as image:
		assert image.mode == "RGBA"
		assert image.getchannel("A").getextrema() == (0, 255)
		assert image.width + 2 * margin < 320
	with Image.open(outro) as image:
		assert image.size == (320, 480)
		assert image.getpixel((0, 0)) == (0, 0, 0)


@pytest.mark.parametrize("width,height,with_audio,duration", [(320, 480, True, 11.3), (480, 320, False, 1.7)])
def test_branded_download_real_ffmpeg(monkeypatch, tmp_path, width, height, with_audio, duration):
	monkeypatch.setattr(worker, "get_settings", _worker_settings)
	source = tmp_path / "source.mp4"
	output = tmp_path / "download.mp4"
	cmd = ["ffmpeg", "-y", "-f", "lavfi", "-i", f"color=c=0x435c72:s={width}x{height}:r=30"]
	if with_audio:
		cmd.extend(["-f", "lavfi", "-i", "sine=f=440:r=48000", "-c:a", "aac"])
	cmd.extend(["-t", str(duration), "-c:v", "libx264", str(source)])
	worker._run(cmd, "Synthetic input generation failed")
	worker._generate_watermarked_download(str(source), str(output), duration, "@sample_creator")
	meta = worker._probe_video(str(output))
	assert (meta["width"], meta["height"]) == (width, height)
	assert meta["duration"] == pytest.approx(duration + OUTRO_SECONDS, abs=0.10)
	first = _changed_region(_frame(output, 0.5, tmp_path / "first.png"))
	assert first and first[2] < width / 2 and first[3] < height / 2
	if with_audio:
		second = _changed_region(_frame(output, 5.5, tmp_path / "second.png"))
		assert second and second[0] > width / 2 and second[1] > height / 2
		third = _changed_region(_frame(output, 10.5, tmp_path / "third.png"))
		assert third and third[2] < width / 2 and third[3] < height / 2
		assert _audio_mean(output, 1) == pytest.approx(_audio_mean(source, 1), abs=2)
	else:
		assert _audio_mean(output, 0.5) < -60
	outro = _frame(output, duration + 0.7, tmp_path / "outro.png")
	assert max(outro.getpixel((0, 0))) < 10
	assert outro.crop((width // 4, height // 4, width * 3 // 4, height * 3 // 4)).getbbox()
	assert _audio_mean(output, duration + 0.7) < -60
