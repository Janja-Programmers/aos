from __future__ import annotations

import json
import math
import shutil
import subprocess
import sys

import pytest
from app import composition


def _ffmpeg(*args):
	return subprocess.run(
		["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y", *map(str, args)],
		check=True,
		capture_output=True,
		timeout=60,
	).stdout


def _probe(path):
	return json.loads(
		subprocess.check_output(
			["ffprobe", "-v", "error", "-show_streams", "-of", "json", str(path)], timeout=15
		)
	)


def _fixture(path, *, duration, fps, scale="160x120", clock=15360, audio=None, color="red", vfr=False):
	args = ["-f", "lavfi", "-i", f"color={color}:s={scale}:r={fps}:d={duration}"]
	if audio:
		args += ["-f", "lavfi", "-i", f"sine=frequency=440:sample_rate={audio}:duration={duration}"]
	if vfr:
		args += ["-vf", "select='not(eq(mod(n,5),0))'", "-fps_mode", "vfr"]
	args += [
		"-c:v",
		"libx264",
		"-preset",
		"ultrafast",
		"-threads",
		"2",
		"-pix_fmt",
		"yuv420p",
		"-video_track_timescale",
		str(clock),
		"-c:a",
		"aac",
		str(path),
	]
	_ffmpeg(*args)


def _compose(source, creator, output, operation="Side By Side", **kwargs):
	composition.compose(
		str(source),
		str(creator),
		str(output),
		operation=operation,
		max_duration=kwargs.pop("max_duration", 600),
		threads=2,
		probe_timeout=15,
		stage_timeout=60,
		**kwargs,
	)


def _assert_output(output, expected_frames):
	streams = _probe(output)["streams"]
	video = next(s for s in streams if s["codec_type"] == "video")
	audio = next(s for s in streams if s["codec_type"] == "audio")
	assert (video["width"], video["height"]) == (720, 1280)
	assert video["codec_name"] == "h264"
	assert video["sample_aspect_ratio"] == "1:1"
	assert video["pix_fmt"] == "yuv420p"
	assert video["r_frame_rate"] == video["avg_frame_rate"] == "30/1"
	assert abs(int(video["nb_frames"]) - expected_frames) <= 1
	assert abs(float(video["duration"]) - expected_frames / 30) <= 1 / 30
	assert audio["codec_name"] == "aac"
	assert audio["sample_rate"] == "48000"
	assert audio["channels"] == 2
	assert abs(float(audio["duration"]) - float(video["duration"])) < 0.1
	# Decode the complete result, rather than accepting container metadata alone.
	_ffmpeg("-xerror", "-threads", "2", "-i", output, "-f", "null", "-")


@pytest.fixture(autouse=True)
def require_ffmpeg():
	assert shutil.which("ffmpeg") and shutil.which("ffprobe"), "FFmpeg regression tests require real tools"


@pytest.mark.parametrize(
	("source_fps", "creator_fps", "source_duration", "creator_duration", "source_clock", "creator_clock"),
	[
		("60", "287/12", 4.925, 2.8743, 15360, 30000),
		("30", "359/12", 69.634, 5.3813, 15360, 90000),
	],
)
def test_duet_matches_observed_mixed_clocks(
	tmp_path, source_fps, creator_fps, source_duration, creator_duration, source_clock, creator_clock
):
	source, creator, output = (tmp_path / name for name in ("source.mp4", "creator.mp4", "out.mp4"))
	_fixture(source, duration=source_duration, fps=source_fps, clock=source_clock, audio=44100)
	_fixture(creator, duration=creator_duration, fps=creator_fps, clock=creator_clock, audio=48000)
	_compose(source, creator, output)
	actual = min(
		float(next(s for s in _probe(path)["streams"] if s["codec_type"] == "video")["duration"])
		for path in (source, creator)
	)
	_assert_output(output, math.floor(actual * 30 + 1e-8))


@pytest.mark.parametrize("creator_audio", [None, 48000])
def test_duet_vfr_rotation_and_missing_audio(tmp_path, creator_audio):
	source, raw, creator, output = (
		tmp_path / name for name in ("source.mp4", "raw.mp4", "creator.mp4", "out.mp4")
	)
	_fixture(source, duration=2, fps="60", scale="120x160", audio=None, vfr=True)
	_fixture(raw, duration=1.5, fps="24", audio=creator_audio)
	_ffmpeg("-i", raw, "-c", "copy", "-metadata:s:v:0", "rotate=90", creator)
	_compose(source, creator, output)
	_assert_output(output, 45)


def test_duet_duration_cap(tmp_path):
	source, creator, output = (tmp_path / name for name in ("source.mp4", "creator.mp4", "out.mp4"))
	_fixture(source, duration=2, fps="60")
	_fixture(creator, duration=2, fps="24")
	_compose(source, creator, output, max_duration=0.8)
	_assert_output(output, 24)


def _pixel(path, position):
	return _ffmpeg(
		"-ss",
		position,
		"-i",
		path,
		"-vf",
		"crop=2:2:360:640,format=rgb24",
		"-frames:v",
		"1",
		"-f",
		"rawvideo",
		"-",
	)[:3]


@pytest.mark.parametrize(
	("source_audio", "creator_audio"), [(44100, 48000), (None, 48000), (44100, None), (None, None)]
)
def test_stitch_exact_segment_and_normalized_transition(tmp_path, source_audio, creator_audio):
	source, creator, output = (tmp_path / name for name in ("source.mp4", "creator.mp4", "out.mp4"))
	args = ["-f", "lavfi", "-i", "color=red:s=160x120:r=60:d=3"]
	if source_audio:
		args += ["-f", "lavfi", "-i", "sine=frequency=440:sample_rate=44100:duration=3"]
	_ffmpeg(
		*args,
		"-vf",
		"drawbox=x=0:y=0:w=iw:h=ih:color=green:t=fill:enable='gte(t,1)'",
		"-c:v",
		"libx264",
		"-threads",
		"2",
		"-c:a",
		"aac",
		source,
	)
	_fixture(creator, duration=1.5, fps="24", scale="120x160", color="blue", audio=creator_audio)
	_compose(source, creator, output, operation="Segment", start_ms=1200, end_ms=2200)
	_assert_output(output, 75)
	r, g, b = _pixel(output, 0.25)
	assert g > r + 50 and g > b + 50
	r, g, b = _pixel(output, 1.25)
	assert b > r + 50 and b > g + 50


def test_invalid_segment_rejected_before_encoding(tmp_path, monkeypatch):
	monkeypatch.setattr(composition, "_clip_info", lambda *args: (2.0, False))
	with pytest.raises(composition.CompositionError, match="Invalid reusable source segment"):
		_compose(
			tmp_path / "source",
			tmp_path / "creator",
			tmp_path / "output",
			operation="Segment",
			start_ms=0,
			end_ms=3000,
		)


def test_stall_watchdog_reaps_child(monkeypatch):
	children = []
	popen = subprocess.Popen

	def track(*args, **kwargs):
		child = popen(*args, **kwargs)
		children.append(child)
		return child

	monkeypatch.setattr(composition.subprocess, "Popen", track)
	monkeypatch.setattr(composition, "STALL_SECONDS", 0.3)
	with pytest.raises(composition.CompositionError, match="no encoding progress"):
		composition._run_composition(
			[sys.executable, "-c", "import time; time.sleep(30)"], frames=30, timeout=5, stage="test"
		)
	assert len(children) == 1
	assert children[0].poll() is not None


def test_progress_cannot_exceed_frame_budget():
	with pytest.raises(composition.CompositionError, match="output bounds"):
		composition._run_composition(
			[sys.executable, "-c", "print('frame=1000', flush=True)"], frames=30, timeout=5, stage="test"
		)


@pytest.mark.parametrize(
	"layout", ["side_by_side", "top_bottom", "picture_in_picture", "reverse_picture_in_picture"]
)
@pytest.mark.parametrize("framing", ["fit", "fill", "blur"])
def test_duet_layouts_and_framing(tmp_path, layout, framing):
	source, creator, output = (tmp_path / name for name in ("source.mp4", "creator.mp4", "out.mp4"))
	_fixture(source, duration=1, fps="60", scale="160x90", color="red", audio=44100)
	_fixture(creator, duration=1, fps="24", scale="90x160", color="blue", audio=48000)
	_compose(
		source, creator, output, composition_layout=layout, source_framing=framing, creator_framing=framing
	)
	_assert_output(output, 30)
	pixels = _ffmpeg("-ss", 0.3, "-i", output, "-frames:v", 1, "-f", "rawvideo", "-pix_fmt", "rgb24", "-")
	points = {
		"side_by_side": ((180, 640), (540, 640)),
		"top_bottom": ((360, 320), (360, 960)),
		"picture_in_picture": ((360, 640), (576, 1043)),
		"reverse_picture_in_picture": ((576, 1043), (360, 640)),
	}
	red, blue = points[layout]
	for (x, y), channel in ((red, 0), (blue, 2)):
		pixel = pixels[(y * 720 + x) * 3 : (y * 720 + x) * 3 + 3]
		assert pixel[channel] > 180 and pixel[1] < 40
	if framing != "fit":
		assert max(pixels[:3]) > 100


@pytest.mark.parametrize("framing", ["fit", "fill", "blur"])
def test_stitch_framing_keeps_sequence(tmp_path, framing):
	source, creator, output = (tmp_path / name for name in ("source.mp4", "creator.mp4", "out.mp4"))
	_fixture(source, duration=2, fps="60", scale="160x90", color="red", audio=44100)
	_fixture(creator, duration=1, fps="24", scale="90x160", color="blue", audio=48000)
	_compose(
		source,
		creator,
		output,
		operation="Segment",
		start_ms=500,
		end_ms=1500,
		composition_layout="sequential",
		source_framing=framing,
		creator_framing=framing,
	)
	_assert_output(output, 60)
	assert _pixel(output, 0.25)[0] > 180
	assert _pixel(output, 1.25)[2] > 180


@pytest.mark.parametrize("options", [{"composition_layout": "arbitrary"}, {"source_framing": "crop=1"}])
def test_invalid_composition_options_rejected_before_input_probe(tmp_path, options):
	with pytest.raises(composition.CompositionError, match="Invalid composition layout or framing"):
		_compose(tmp_path / "source", tmp_path / "creator", tmp_path / "output", **options)


def test_framing_preserves_or_crops_visible_edges(tmp_path):
	source, creator, output = (tmp_path / name for name in ("source.mp4", "creator.mp4", "out.mp4"))
	_ffmpeg(
		"-f",
		"lavfi",
		"-i",
		"color=red:s=160x90:r=30:d=1",
		"-vf",
		"drawbox=x=0:y=0:w=30:h=ih:color=green:t=fill,drawbox=x=130:y=0:w=30:h=ih:color=blue:t=fill",
		"-c:v",
		"libx264",
		"-threads",
		"2",
		source,
	)
	_fixture(creator, duration=1, fps="30", scale="90x160", color="blue")
	for framing in ("fit", "fill", "blur"):
		_compose(source, creator, output, source_framing=framing)
		pixels = _ffmpeg("-ss", 0.2, "-i", output, "-frames:v", 1, "-f", "rawvideo", "-pix_fmt", "rgb24", "-")
		left = pixels[(640 * 720 + 20) * 3 : (640 * 720 + 20) * 3 + 3]
		if framing == "fill":
			assert left[0] > 180 and left[1] < 40
		else:
			assert left[1] > 90 and left[0] < 40
		assert (max(pixels[:3]) < 20) == (framing == "fit")
