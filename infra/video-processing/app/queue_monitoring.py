"""Bounded queue-head and registered worker observations; no job payloads read."""
from __future__ import annotations

from datetime import datetime, timezone

from redis import Redis
from rq import Queue, Worker
from rq.job import Job

from app.config import get_settings


def _queue_snapshot(conn, queue: Queue, workers: list, now: datetime) -> dict[str, int]:
    with conn.pipeline(transaction=True) as pipe:
        pipe.llen(queue.key)
        pipe.lindex(queue.key, 0)
        waiting, head = pipe.execute()
    age = 0
    if head is not None:
        job_id = head.decode() if isinstance(head, bytes) else str(head)
        # Only read the timestamp field of the head, never deserialize payloads.
        raw = conn.hget(Job.key_for(job_id), "enqueued_at")
        if raw is None:
            raise ValueError("Queue head timestamp unavailable")
        stamp = datetime.fromisoformat(raw.decode() if isinstance(raw, bytes) else str(raw))
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=timezone.utc)
        age = max(0, int((now - stamp).total_seconds()))
    available = sum(
        1 for worker in workers
        if queue.name in worker.queue_names()
        and conn.ttl(worker.key) > 0
        and worker.get_state() in {"idle", "busy"}
    )
    return {"waiting": int(waiting), "head_age_seconds": age, "registered_workers": available}


def queue_monitoring_snapshot(conn) -> dict[str, dict[str, int]]:
    settings = get_settings()
    conn.ping()
    workers = Worker.all(connection=conn)
    now = datetime.now(timezone.utc)
    return {
        category: _queue_snapshot(conn, Queue(name, connection=conn), workers, now)
        for category, name in (("work", settings.queue_name), ("callback", settings.callback_queue_name))
    }


def render_queue_metrics() -> list[str]:
    """Failure is explicit, never a healthy-looking zero backlog or worker count."""
    conn = None
    try:
        conn = Redis.from_url(get_settings().redis_url, socket_connect_timeout=2, socket_timeout=2)
        snapshots = queue_monitoring_snapshot(conn)
    except Exception:
        return ["aos_video_companion_metrics_ready 0"]
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
    lines = ["aos_video_companion_metrics_ready 1"]
    for category, values in snapshots.items():
        for key, value in sorted(values.items()):
            lines.append(f'aos_video_queue_{key}{{category="{category}"}} {value}')
    return lines
