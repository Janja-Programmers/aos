from __future__ import annotations

import os
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from redis import Redis
from rq import Queue, Worker
from rq.job import Job

from app import queue_monitoring as monitoring


def test_queue_head_and_worker_presence_are_independent():
    conn = MagicMock()
    pipe = conn.pipeline.return_value.__enter__.return_value
    pipe.execute.return_value = (3, b"private-job")
    now = datetime(2026, 12, 5, 12, 0, tzinfo=timezone.utc)
    conn.hget.return_value = (now - timedelta(seconds=350)).isoformat().encode()
    workers = [
        SimpleNamespace(key="live", queue_names=lambda: ["video"], get_state=lambda: "idle"),
        SimpleNamespace(key="expired", queue_names=lambda: ["video"], get_state=lambda: "idle"),
        SimpleNamespace(key="other", queue_names=lambda: ["callback"], get_state=lambda: "idle"),
        SimpleNamespace(key="suspended", queue_names=lambda: ["video"], get_state=lambda: "suspended"),
    ]
    conn.ttl.side_effect = lambda key: -2 if key == "expired" else 100
    queue = SimpleNamespace(name="video", key="rq:queue:video")
    result = monitoring._queue_snapshot(conn, queue, workers, now)
    assert result == {"waiting": 3, "head_age_seconds": 350, "registered_workers": 1}
    conn.hget.assert_called_once_with(Job.key_for("private-job"), "enqueued_at")


def test_empty_queue_does_not_imply_worker_is_available():
    conn = MagicMock()
    conn.pipeline.return_value.__enter__.return_value.execute.return_value = (0, None)
    queue = SimpleNamespace(name="video", key="rq:queue:video")
    assert monitoring._queue_snapshot(conn, queue, [], datetime.now(timezone.utc)) == {
        "waiting": 0, "head_age_seconds": 0, "registered_workers": 0,
    }
    conn.hget.assert_not_called()


def test_redis_failure_does_not_publish_false_zeros(monkeypatch):
    conn = MagicMock()
    monkeypatch.setattr(monitoring.Redis, "from_url", lambda *a, **kw: conn)
    conn.ping.side_effect = TimeoutError("private Redis endpoint")
    assert monitoring.render_queue_metrics() == ["aos_video_companion_metrics_ready 0"]
    conn.close.assert_called_once()


def test_missing_queue_head_timestamp_is_not_healthy(monkeypatch):
    conn = MagicMock()
    conn.pipeline.return_value.__enter__.return_value.execute.return_value = (1, b"private-job")
    conn.hget.return_value = None
    monkeypatch.setattr(monitoring.Redis, "from_url", lambda *a, **kw: conn)
    monkeypatch.setattr(monitoring.Worker, "all", lambda **kw: [])
    assert monitoring.render_queue_metrics() == ["aos_video_companion_metrics_ready 0"]


@pytest.mark.integration
def test_real_redis_worker_disappearance_and_queue_head(monkeypatch):
    url = os.getenv("AOS_TEST_REDIS_URL", "").strip()
    if not url:
        pytest.skip("Dedicated test Redis required")
    conn = Redis.from_url(url)
    suffix = uuid.uuid4().hex
    queue = Queue(f"monitoring-{suffix}", connection=conn)
    callback = Queue(f"monitoring-callback-{suffix}", connection=conn)
    monkeypatch.setattr(monitoring, "get_settings", lambda: SimpleNamespace(queue_name=queue.name, callback_queue_name=callback.name))
    worker = Worker([queue], name=f"monitoring-worker-{suffix}", connection=conn)
    job = None
    try:
        worker.register_birth()
        worker.set_state("idle")
        job = queue.enqueue("app.worker.process_video_job", {})
        conn.hset(job.key, "enqueued_at", (datetime.now(timezone.utc) - timedelta(seconds=360)).isoformat())
        before = monitoring.queue_monitoring_snapshot(conn)
        assert before["work"]["registered_workers"] == 1
        assert before["work"]["waiting"] == 1
        assert before["work"]["head_age_seconds"] >= 350
        assert before["callback"]["registered_workers"] == 0
        # Simulate expiration of a crashed worker's heartbeat registration.
        conn.delete(worker.key)
        after = monitoring.queue_monitoring_snapshot(conn)
        assert after["work"]["registered_workers"] == 0
        assert after["work"]["waiting"] == 1
    finally:
        worker.register_death()
        conn.delete(worker.key)
        if job is not None:
            job.delete()
        queue.delete()
        callback.delete()
        conn.close()
