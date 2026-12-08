from __future__ import annotations

import io
import subprocess

import pytest
from app import video_evidence
from PIL import Image


class _Response(io.BytesIO):
	def release_conn(self):
		self.released = True


class _Storage:
	def __init__(self, data):
		self.response = _Response(data)

	def get_object(self, bucket, key):
		assert (bucket, key) == ("media", "normalized.mp4")
		return self.response


def _item(size):
	return {
		"field": "video",
		"purpose": "ad_video",
		"content_type": "video/mp4",
		"bucket": "media",
		"object_key": "normalized.mp4",
		"size_bytes": size,
	}


@pytest.mark.parametrize("duration,expected", [(3, 6), (0.2, 1), (0.8, 4)])
def test_real_mp4_frames_are_bounded_and_cleaned(tmp_path, monkeypatch, duration, expected):
	path = tmp_path / "fixture.mp4"
	subprocess.run(
		[
			"/usr/bin/ffmpeg",
			"-nostdin",
			"-loglevel",
			"error",
			"-f",
			"lavfi",
			"-i",
			f"testsrc2=s=320x240:r=30:d={duration}",
			"-c:v",
			"libx264",
			"-threads",
			"1",
			"-pix_fmt",
			"yuv420p",
			str(path),
		],
		check=True,
		timeout=30,
	)
	monkeypatch.setattr(video_evidence.tempfile, "tempdir", str(tmp_path))
	storage = _Storage(path.read_bytes())
	frames, times = video_evidence.sample_ad_video(storage, _item(path.stat().st_size))
	assert len(frames) == len(times) == expected
	assert times == sorted(set(times))
	assert times[0] == 0
	assert times[-1] < duration * 1000
	for frame in frames:
		assert len(frame) <= video_evidence.MAX_FRAME_BYTES
		with Image.open(io.BytesIO(frame)) as image:
			assert image.format == "JPEG"
			assert max(image.size) <= 640
			image.load()
	assert storage.response.closed and storage.response.released
	assert list(tmp_path.iterdir()) == [path]


@pytest.mark.parametrize("actual,expected", [(b"short", 10), (b"too long", 2)])
def test_changed_object_size_fails_and_cleans(tmp_path, monkeypatch, actual, expected):
	monkeypatch.setattr(video_evidence.tempfile, "tempdir", str(tmp_path))
	storage = _Storage(actual)
	with pytest.raises(video_evidence.VideoEvidenceError):
		video_evidence.sample_ad_video(storage, _item(expected))
	assert storage.response.closed and storage.response.released
	assert not list(tmp_path.iterdir())


def test_invalid_video_is_not_accepted(tmp_path, monkeypatch):
	monkeypatch.setattr(video_evidence.tempfile, "tempdir", str(tmp_path))
	storage = _Storage(b"not video")
	with pytest.raises(video_evidence.VideoEvidenceError):
		video_evidence.sample_ad_video(storage, _item(9))
	assert not list(tmp_path.iterdir())


def test_other_purpose_or_oversized_source_is_not_read():
	for item in (
		{**_item(5), "purpose": "short_video_raw"},
		_item(video_evidence.MAX_VIDEO_BYTES + 1),
		{**_item(5), "content_type": "video/webm"},
	):
		with pytest.raises(video_evidence.VideoEvidenceError):
			video_evidence.sample_ad_video(None, item)
