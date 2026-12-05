"""Best-effort, attempt-bound video progress; never changes work/callback state."""
from __future__ import annotations

import hashlib
import json
import time
from contextvars import ContextVar
from datetime import UTC, datetime
from typing import Any

STAGES = frozenset({"validating", "downloading", "composing", "classifying", "mixing_audio", "encoding_playback", "encoding_hls", "uploading", "generating_assets", "branding_download", "finalizing"})
TTL_SECONDS = 900
MAX_FRAMES = 108000  # 3600 seconds at the canonical 30 FPS


def _key(stable_id: str, record: dict[str, str]) -> str:
    identity = [stable_id, record["active_generation"], record["work_attempt_count"], record["work_started_epoch"], record.get("automatic_work_replay_count", "0"), record.get("active_token", "")]
    return "aos:video:progress:v1:" + hashlib.sha256(json.dumps(identity).encode()).hexdigest()


class Reporter:
    def __init__(self, redis: Any, key: str):
        self.redis = redis
        self.key = key
        self.stage = ""
        self.last_write = 0.0
        self.disabled = False

    def report(self, stage: str, frames: int | None = None, total: int | None = None) -> None:
        if self.disabled or stage not in STAGES:
            return
        now = time.monotonic()
        if stage == self.stage and now - self.last_write < 2:
            return
        self.stage = stage
        self.last_write = now
        data: dict[str, Any] = {"stage": stage, "observed_at": datetime.now(UTC).isoformat(timespec="seconds")}
        if stage == "composing" and type(frames) is int and type(total) is int and 0 <= frames <= total <= MAX_FRAMES and total > 0:
            data.update(frames=frames, total_frames=total)
        try:
            self.redis.set(self.key, json.dumps(data), ex=TTL_SECONDS)
        except Exception:
            # Telemetry is not a prerequisite for publishing or callback delivery.
            self.disabled = True


_reporter: ContextVar[Reporter | None] = ContextVar("video_progress_reporter", default=None)


def report(stage: str, frames: int | None = None, total: int | None = None) -> None:
    reporter = _reporter.get()
    if reporter is not None:
        reporter.report(stage, frames, total)


def run_reported(payload, perform_work):
    """Called *inside* execute_work_job, after durable ownership is established."""
    stable_id = str(payload.get("idempotency_key") or payload.get("job_id") or "").strip()[:200]
    connection = None
    reporter = None
    try:
        from redis import Redis

        from app.config import get_settings
        from app.durable_lifecycle import load_result

        connection = Redis.from_url(get_settings().redis_url, socket_connect_timeout=1, socket_timeout=1, retry_on_timeout=False)
        record = load_result(connection, "video_processing", stable_id)
        if record.get("work_state") == "started" and int(record.get("active_generation", -1)) == int(payload.get("dispatch_generation") or 0):
            reporter = Reporter(connection, _key(stable_id, record))
            # Clear progress from a previous execution even if its identity was reused.
            connection.delete(reporter.key)
    except Exception:
        reporter = None
    token = _reporter.set(reporter)
    try:
        return perform_work(payload)
    finally:
        _reporter.reset(token)
        if connection is not None:
            try:
                connection.close()
            except Exception:
                pass


def read_progress(redis: Any, stable_id: str, status: dict[str, Any]) -> dict[str, Any] | None:
    """Only return fresh stage evidence for the currently started attempt."""
    if status.get("state") != "started" or status.get("rq_state") != "started" or status.get("work_state") != "started":
        return None
    try:
        from app.durable_lifecycle import load_result

        record = load_result(redis, "video_processing", stable_id)
        if (record.get("work_state") != "started" or int(record["active_generation"]) != status["dispatch_generation"]
                or int(record["work_attempt_count"]) != status.get("work_attempt_count")):
            return None
        if not 0 <= time.time() - int(record["heartbeat_epoch"]) <= 120:
            return None
        raw = redis.get(_key(stable_id, record))
        data = json.loads(raw or "null")
        if not isinstance(data, dict) or data.get("stage") not in STAGES:
            return None
        stamp = datetime.fromisoformat(data["observed_at"])
        age = (datetime.now(UTC) - stamp).total_seconds()
        if not 0 <= age <= 120:
            return None
        result = {"stage": data["stage"], "observed_at": stamp.isoformat(timespec="seconds")}
        frames, total = data.get("frames"), data.get("total_frames")
        # A heartbeat is not encoding progress. Hide a stale measured percentage.
        if data["stage"] == "composing" and age <= 30 and type(frames) is int and type(total) is int and 0 <= frames <= total <= MAX_FRAMES and total > 0:
            result.update(frames=frames, total_frames=total)
        return result
    except Exception:
        return None
