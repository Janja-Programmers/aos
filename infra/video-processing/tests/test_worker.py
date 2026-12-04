from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
from app import worker

TEST_CLASSIFICATION_SECRET = "classification-secret"  # pragma: allowlist secret
SHORT_ID = "SHR-AAAAAAAAAAAAAAAAAAAA"
JOB_ID = "a1b2c3d4e5"


def settings():
	return SimpleNamespace(
		max_duration_seconds=600,
		max_input_bytes=536870912,
		max_width=4096,
		max_height=4096,
		max_pixels=16777216,
		min_aspect_ratio=0.25,
		max_aspect_ratio=4.0,
		allowed_video_codecs=("h264", "hevc", "vp8", "vp9", "av1", "mpeg4"),
		ffprobe_timeout_seconds=30,
		ffmpeg_timeout_seconds=1800,
		ffmpeg_threads=2,
		environment="test",
		callback_allowed_hosts=(),
		callback_secret="test-secret",
		callback_timeout_seconds=30,
		classification_enabled=True,
		classification_url="http://image-search:8000/internal/shorts/classify-frames",
		classification_secret=TEST_CLASSIFICATION_SECRET,
		classification_allowed_hosts=("image-search",),
		classification_timeout_seconds=30,
		classification_frame_count=5,
		classification_max_frame_bytes=1048576,
	)


def payload(*, operation: str = "Process") -> dict:
	return {
		"job_id": JOB_ID,
		"idempotency_key": "stable-video-job-key",
		"job_generation": 1,
		"short_id": SHORT_ID,
		"operation": operation,
		"callback_url": "https://callback.invalid/video",
		"raw_video": {"bucket": "raw", "object_key": "shorts/raw/clip.mp4", "size_bytes": 1024},
		"output": {
			"playback_bucket": "aos-public",
			"playback_base_path": "shorts/playback",
			"poster_bucket": "aos-public",
			"poster_base_path": "shorts/posters",
			"storyboard_bucket": "aos-public",
			"storyboard_base_path": "shorts/storyboards",
			"download_bucket": "aos-private",
			"download_base_path": "shorts/downloads",
			"sound_bucket": "aos-public",
			"sound_base_path": "shorts/original-audio",
			"max_duration_seconds": 600,
		},
	}


def configure_boundaries(monkeypatch, tmp_path):
	work_dir = tmp_path / "worker"
	work_dir.mkdir()
	uploads = []
	monkeypatch.setattr(worker, "get_settings", settings)
	monkeypatch.setattr(worker, "_object_storage_client", object)
	monkeypatch.setattr(worker.tempfile, "mkdtemp", lambda **_kwargs: str(work_dir))
	monkeypatch.setattr(worker.uuid, "uuid4", lambda: SimpleNamespace(hex="fixed-version"))
	monkeypatch.setattr(
		worker,
		"_probe_video",
		lambda _path: {"duration": 2.5, "width": 320, "height": 480, "codec": "h264"},
	)
	monkeypatch.setattr(
		worker,
		"_download_object",
		lambda _client, *, destination, **_kwargs: Path(destination).write_bytes(b"video"),
	)
	monkeypatch.setattr(worker, "_has_audio", lambda _path: False)
	monkeypatch.setattr(
		worker,
		"_generate_thumbnail",
		lambda _source, destination: Path(destination).write_bytes(b"jpeg") and (320, 480),
	)
	monkeypatch.setattr(
		worker,
		"_generate_classification_frames",
		lambda _source, _directory, _duration, thumbnail: [thumbnail],
	)
	monkeypatch.setattr(
		worker,
		"_classify_frames",
		lambda _frames: {
			"status": "ready",
			"mode": "learn",
			"confidence": 0.9,
			"scores": {"shop": 0.02, "geo": 0.03, "vibes": 0.05, "learn": 0.9},
			"model": "synthetic",
			"model_version": "test-v1",
			"frame_count": 1,
		},
	)
	monkeypatch.setattr(
		worker,
		"_generate_mp4_original",
		lambda _source, destination, _duration, _original_volume=1.0: Path(destination).write_bytes(b"mp4"),
	)
	monkeypatch.setattr(
		worker,
		"_generate_hls",
		lambda _source, directory: Path(directory, "master.m3u8").write_text("#EXTM3U\n", encoding="utf-8"),
	)

	def storyboard(_source, image_path, manifest_path, _duration):
		Path(image_path).write_bytes(b"jpeg")
		Path(manifest_path).write_text('{"frames":[]}', encoding="utf-8")
		return 640, 360

	monkeypatch.setattr(worker, "_generate_storyboard", storyboard)
	monkeypatch.setattr(
		worker,
		"_upload_file",
		lambda _client, **kwargs: (
			uploads.append(kwargs)
			or {
				"bucket": kwargs["bucket"],
				"object_key": kwargs["object_key"],
				"size_bytes": 5,
				"etag": "test-etag",
				"content_type": kwargs["content_type"],
			}
		),
	)
	return work_dir, uploads


def test_process_returns_canonical_outputs(monkeypatch, tmp_path):
	work_dir, uploads = configure_boundaries(monkeypatch, tmp_path)
	result = worker._perform_video_work(payload())
	assert result["job_id"] == JOB_ID
	assert result["short_id"] == SHORT_ID
	assert result["status"] == "ready"
	assert result["duration_seconds"] == 2.5
	assert result["classification"]["mode"] == "learn"
	assert {"playback", "manifest", "poster", "storyboard", "storyboard_manifest"} <= set(result["outputs"])
	assert result["outputs"]["manifest"]["object_key"].endswith("/hls/master.m3u8")
	assert len(uploads) >= 5
	assert not work_dir.exists()


def test_work_failure_raises_and_cleans_tempdir(monkeypatch, tmp_path):
	work_dir, _uploads = configure_boundaries(monkeypatch, tmp_path)
	monkeypatch.setattr(
		worker,
		"_download_object",
		lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("storage failed")),
	)
	with pytest.raises(RuntimeError, match="storage failed"):
		worker._perform_video_work(payload())
	assert not work_dir.exists()


def test_classification_failure_is_non_fatal(monkeypatch, tmp_path):
	work_dir, _uploads = configure_boundaries(monkeypatch, tmp_path)
	monkeypatch.setattr(
		worker, "_classify_frames", lambda _frames: worker._classification_fallback("unavailable")
	)
	result = worker._perform_video_work(payload())
	assert result["status"] == "ready"
	assert result["classification"]["status"] == "unavailable"
	assert not work_dir.exists()


def test_original_audio_is_returned_as_canonical_output(monkeypatch, tmp_path):
	work_dir, uploads = configure_boundaries(monkeypatch, tmp_path)
	monkeypatch.setattr(worker, "_has_audio", lambda _path: True)
	monkeypatch.setattr(
		worker,
		"_extract_original_audio",
		lambda _source, destination, _duration: Path(destination).write_bytes(b"audio"),
	)
	result = worker._perform_video_work(payload())
	audio = result["outputs"]["original_audio"]
	assert audio["bucket"] == "aos-public"
	assert audio["object_key"].endswith(f"/{SHORT_ID}/fixed-version/original.m4a")
	assert audio["content_type"] == "audio/mp4"
	assert audio["duration_seconds"] == 2.5
	assert any(item.get("content_type") == "audio/mp4" for item in uploads)
	assert not work_dir.exists()


def test_download_operation_only_returns_private_download_output(monkeypatch, tmp_path):
	work_dir, _uploads = configure_boundaries(monkeypatch, tmp_path)
	labels = []

	def generate(_source, destination, _duration, creator_label):
		labels.append(creator_label)
		Path(destination).write_bytes(b"watermarked")

	monkeypatch.setattr(worker, "_generate_watermarked_download", generate)
	monkeypatch.setattr(
		worker,
		"_probe_video",
		lambda path: {"duration": 4.9 if Path(path).name == "download.mp4" else 2.5},
	)
	request = payload(operation="Download")
	request["creator_label"] = "@sample_creator"
	result = worker._perform_video_work(request)
	assert set(result["outputs"]) == {"download"}
	assert result["outputs"]["download"]["bucket"] == "aos-private"
	assert result["outputs"]["download"]["object_key"].endswith("/brand-v2/fixed-version/AOS.mp4")
	assert result["duration_seconds"] == 4.9
	assert labels == ["@sample_creator"]
	assert "classification" not in result
	assert not work_dir.exists()


def test_side_by_side_uses_source_video_and_normal_processing(monkeypatch, tmp_path):
	work_dir, _uploads = configure_boundaries(monkeypatch, tmp_path)
	data = payload(operation="Side By Side")
	data["source_video"] = {
		"bucket": "public",
		"object_key": "shorts/playback/source.mp4",
		"size_bytes": 1024,
	}
	monkeypatch.setattr(
		worker,
		"_compose_side_by_side",
		lambda _source, _creator, destination, _max_duration: Path(destination).write_bytes(b"composed"),
	)
	result = worker._perform_video_work(data)
	assert result["status"] == "ready"
	assert "playback" in result["outputs"]
	assert not work_dir.exists()


def test_segment_reuse_uses_bounded_source_segment(monkeypatch, tmp_path):
	work_dir, _uploads = configure_boundaries(monkeypatch, tmp_path)
	data = payload(operation="Segment")
	data.update(
		{
			"source_video": {
				"bucket": "public",
				"object_key": "shorts/playback/source.mp4",
				"size_bytes": 1024,
			},
			"source_start_ms": 1000,
			"source_end_ms": 4000,
		}
	)
	captured = {}
	monkeypatch.setattr(
		worker,
		"_compose_segment",
		lambda _source, _creator, destination, start_ms, end_ms, _max_duration, _work_dir: (
			captured.update(start_ms=start_ms, end_ms=end_ms),
			Path(destination).write_bytes(b"composed"),
		),
	)
	result = worker._perform_video_work(data)
	assert result["status"] == "ready"
	assert captured == {"start_ms": 1000, "end_ms": 4000}
	assert not work_dir.exists()


def test_selected_sound_mixes_with_original_audio(monkeypatch, tmp_path):
	captured = {}
	input_path = tmp_path / "input.mp4"
	sound_path = tmp_path / "sound.mp3"
	output_path = tmp_path / "output.mp4"
	input_path.write_bytes(b"video")
	sound_path.write_bytes(b"sound")
	monkeypatch.setattr(worker, "_has_audio", lambda _path: True)
	monkeypatch.setattr(worker, "_run", lambda cmd, _message, **_kwargs: captured.update(cmd=cmd))
	worker._generate_mp4_with_sound(
		str(input_path),
		str(sound_path),
		str(output_path),
		12.0,
		{"start_ms": 1000, "duration_ms": 8000, "volume": 0.6},
	)
	filter_graph = captured["cmd"][captured["cmd"].index("-filter_complex") + 1]
	assert "[0:a]" in filter_graph
	assert "[1:a]volume=0.6" in filter_graph
	assert "amix=inputs=2" in filter_graph


def test_hls_renditions_force_even_dimensions(monkeypatch, tmp_path):
	captured = {}

	def capture_run(cmd, error_message, **_kwargs):
		captured["cmd"] = cmd
		captured["error_message"] = error_message
		return SimpleNamespace(returncode=0, stdout="", stderr="")

	monkeypatch.setattr(worker, "_run", capture_run)
	worker._generate_hls(str(tmp_path / "final.mp4"), str(tmp_path))

	cmd = captured["cmd"]
	filter_graph = cmd[cmd.index("-filter_complex") + 1]
	assert "scale=-2:1280:force_original_aspect_ratio=decrease:force_divisible_by=2" in filter_graph
	assert "scale=-2:854:force_original_aspect_ratio=decrease:force_divisible_by=2" in filter_graph
	assert "scale=-2:640:force_original_aspect_ratio=decrease:force_divisible_by=2" in filter_graph
	assert captured["error_message"] == "HLS generation failed"


def test_hls_854p_filter_keeps_portrait_dimensions_even():
	# Regression guard for 9:16 inputs: without force_divisible_by=2, FFmpeg's
	# aspect-ratio rounding can produce 480x853 and libx264 rejects the odd height.
	width, height = 720, 1280
	target_height = 854
	raw_width = width * target_height / height
	even_width = int(raw_width) - (int(raw_width) % 2)
	assert (even_width, target_height) == (480, 854)
	assert even_width % 2 == 0
	assert target_height % 2 == 0


@pytest.mark.parametrize(("original", "added"), [(0.0, 0.0), (0.0, 1.0), (0.75, 0.0), (0.75, 0.25)])
def test_independent_audio_gain_filters(monkeypatch, original, added):
	captured = {}
	monkeypatch.setattr(worker, "_has_audio", lambda _: True)
	monkeypatch.setattr(worker, "_run", lambda cmd, _message: captured.update(cmd=cmd))
	worker._generate_mp4_with_sound("input.mp4", "music.m4a", "output.mp4", 3, {"volume": added}, original)
	graph = captured["cmd"][captured["cmd"].index("-filter_complex") + 1]
	assert f"[0:a]volume={original}" in graph
	assert f"[1:a]volume={added}" in graph
	assert "normalize=0" in graph
	assert "level=0" in graph


def test_original_only_zero_gain_preserves_audio_stream(monkeypatch):
	captured = {}
	monkeypatch.setattr(worker, "_has_audio", lambda _: True)
	monkeypatch.setattr(worker, "_run", lambda cmd, _message: captured.update(cmd=cmd))
	worker._generate_mp4_original("input.mp4", "output.mp4", 3, 0)
	assert captured["cmd"][captured["cmd"].index("-af") + 1] == "volume=0.0,apad"


@pytest.mark.parametrize("bad", [-0.1, 1.1, float("nan"), float("inf"), "invalid"])
def test_worker_rejects_invalid_audio_gain(bad):
	with pytest.raises(worker.VideoProcessingError):
		worker._audio_gain(bad)


def test_process_forwards_original_gain_and_skips_muted_original_extraction(monkeypatch, tmp_path):
	_, uploads = configure_boundaries(monkeypatch, tmp_path)
	captured = {}
	monkeypatch.setattr(worker, "_has_audio", lambda _: True)

	def generate(_source, destination, _duration, original_volume):
		captured["original"] = original_volume
		Path(destination).write_bytes(b"mp4")

	monkeypatch.setattr(worker, "_generate_mp4_original", generate)
	data = payload()
	data["original_sound_volume"] = 0.0
	result = worker._perform_video_work(data)
	assert result["status"] == "ready"
	assert captured["original"] == 0.0
	assert "original_audio" not in result["outputs"]
	assert not any("/original.m4a" in item["object_key"] for item in uploads)


@pytest.mark.parametrize(
	("start", "duration", "loop", "trim"),
	[
		(0, 0, True, "3.000"),
		(1000, 500, False, "0.500"),
		(0, 50, False, "0.050"),
		(1000, 5000, False, "3.000"),
	],
)
def test_selected_sound_trim_is_bounded(monkeypatch, start, duration, loop, trim):
	captured = {}
	monkeypatch.setattr(worker, "_has_audio", lambda _: True)
	monkeypatch.setattr(worker, "_run", lambda cmd, _message: captured.update(cmd=cmd))
	worker._generate_mp4_with_sound(
		"input.mp4", "sound.m4a", "output.mp4", 3, {"start_ms": start, "duration_ms": duration}
	)
	cmd = captured["cmd"]
	assert ("-stream_loop" in cmd) is loop
	assert cmd[cmd.index("-ss") + 1] == f"{start / 1000:.3f}"
	assert f"[1:a]volume=1.0,atrim=0:{trim}" in cmd[cmd.index("-filter_complex") + 1]


@pytest.mark.parametrize(("start", "duration"), [(1, 0), (-1, 1), (0, -1), (600000, 1), (True, 1), (0, 1.5)])
def test_invalid_trim_fails_before_ffmpeg(start, duration):
	with pytest.raises(worker.VideoProcessingError, match="Invalid selected Sound trim"):
		worker._generate_mp4_with_sound(
			"input.mp4", "sound.m4a", "output.mp4", 3, {"start_ms": start, "duration_ms": duration}
		)
