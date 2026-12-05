from __future__ import annotations

import json
import time
from datetime import UTC, datetime, timedelta
from unittest.mock import Mock

from app import durable_lifecycle, progress


def record():
	return {
		"work_state": "started",
		"active_generation": "1",
		"work_attempt_count": "1",
		"work_started_epoch": "10",
		"heartbeat_epoch": str(int(time.time())),
	}


def started():
	return {
		"state": "started",
		"rq_state": "started",
		"work_state": "started",
		"dispatch_generation": 1,
		"work_attempt_count": 1,
	}


def test_progress_is_attempt_bound_and_does_not_expose_identity(monkeypatch):
	row = record()
	monkeypatch.setattr(durable_lifecycle, "load_result", lambda *_: row)
	redis = Mock()
	reporter = progress.Reporter(redis, progress._key("stable", row))
	reporter.report("composing", 12, 90)
	key, raw = redis.set.call_args.args
	assert redis.set.call_args.kwargs == {"ex": 900}
	redis.get.return_value = raw
	observed = progress.read_progress(redis, "stable", started())
	assert observed["frames"] == 12
	assert observed["total_frames"] == 90
	assert set(observed) == {"stage", "observed_at", "frames", "total_frames"}
	redis.get.assert_called_once_with(key)
	row["work_attempt_count"] = "2"
	assert progress.read_progress(redis, "stable", started()) is None
	assert progress._key("stable", row) != key


def test_terminal_or_stale_worker_progress_is_hidden(monkeypatch):
	row = record()
	monkeypatch.setattr(durable_lifecycle, "load_result", lambda *_: row)
	redis = Mock()
	assert progress.read_progress(redis, "stable", {**started(), "state": "callback_pending"}) is None
	row["heartbeat_epoch"] = "1"
	assert progress.read_progress(redis, "stable", started()) is None
	redis.get.assert_not_called()


def test_stale_encoding_counter_is_not_a_progress_percentage(monkeypatch):
	monkeypatch.setattr(durable_lifecycle, "load_result", lambda *_: record())
	redis = Mock()
	redis.get.return_value = json.dumps(
		{
			"stage": "composing",
			"observed_at": (datetime.now(UTC) - timedelta(seconds=45)).isoformat(),
			"frames": 5,
			"total_frames": 20,
		}
	)
	observed = progress.read_progress(redis, "stable", started())
	assert observed["stage"] == "composing"
	assert "frames" not in observed


def test_telemetry_failure_is_best_effort_and_throttled(monkeypatch):
	redis = Mock()
	clock = Mock(return_value=10.0)
	monkeypatch.setattr(progress.time, "monotonic", clock)
	reporter = progress.Reporter(redis, "synthetic")
	reporter.report("composing", 1, 20)
	reporter.report("composing", 2, 20)
	assert redis.set.call_count == 1
	clock.return_value = 13.0
	redis.set.side_effect = TimeoutError
	reporter.report("composing", 3, 20)
	reporter.report("finalizing")
	assert redis.set.call_count == 2
	assert reporter.disabled
