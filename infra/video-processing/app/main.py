from __future__ import annotations

import shutil

from urllib.parse import urlparse

from fastapi import FastAPI, Header, HTTPException, Request, status
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.config import get_settings
from app.composition_options import composition_options
from app.progress import read_progress
from app.contract import canonical_bytes, identity
from app.security import build_signature
from app.durable_lifecycle import authorize_work_replay, job_status, replay_callback_delivery
from app.idempotent_dispatch import dispatch_details
from app.observability import dependency_ready, instrument_app, readiness_error
from app.queue import get_callback_queue, get_queue, get_redis
from app.security import verify_signature


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ObjectInput(StrictModel):
    media_id: str | None = Field(default=None, max_length=140)
    bucket: str = Field(min_length=1, max_length=128)
    object_key: str = Field(min_length=1, max_length=1024)
    content_type: str | None = Field(default=None, max_length=255)
    size_bytes: int = Field(default=0, ge=0)
    filename: str | None = Field(default=None, max_length=255)

    @field_validator("bucket", "object_key")
    @classmethod
    def validate_storage_component(cls, value: str) -> str:
        clean = value.strip().strip("/")
        if not clean or ".." in clean.split("/") or "\\" in clean:
            raise ValueError("Invalid storage location")
        return clean


class SoundInput(ObjectInput):
    sound_id: str | None = Field(default=None, max_length=140)
    start_ms: int = Field(default=0, ge=0, le=600000, strict=True)
    duration_ms: int = Field(default=0, ge=0, le=600000, strict=True)
    volume: float = Field(default=1.0, ge=0.0, le=1.0, allow_inf_nan=False)

    @model_validator(mode="after")
    def validate_sound_trim(self):
        if self.start_ms + self.duration_ms > 600000 or (self.start_ms and not self.duration_ms):
            raise ValueError("Invalid selected Sound trim")
        return self


class OutputConfig(StrictModel):
    playback_bucket: str = Field(min_length=1, max_length=128)
    playback_base_path: str = Field(min_length=1, max_length=512)
    poster_bucket: str = Field(min_length=1, max_length=128)
    poster_base_path: str = Field(min_length=1, max_length=512)
    storyboard_bucket: str = Field(min_length=1, max_length=128)
    storyboard_base_path: str = Field(min_length=1, max_length=512)
    download_bucket: str = Field(min_length=1, max_length=128)
    download_base_path: str = Field(min_length=1, max_length=512)
    sound_bucket: str = Field(min_length=1, max_length=128)
    sound_base_path: str = Field(min_length=1, max_length=512)
    max_duration_seconds: int = Field(ge=1, le=3600)

    @field_validator(
        "playback_bucket", "playback_base_path", "poster_bucket", "poster_base_path",
        "storyboard_bucket", "storyboard_base_path", "download_bucket", "download_base_path",
        "sound_bucket", "sound_base_path",
    )
    @classmethod
    def validate_output_component(cls, value: str) -> str:
        clean = value.strip().strip("/")
        if not clean or ".." in clean.split("/") or "\\" in clean:
            raise ValueError("Invalid output location")
        return clean


class VideoJobRequest(StrictModel):
    job_id: str = Field(min_length=1, max_length=140)
    idempotency_key: str = Field(min_length=8, max_length=200)
    dispatch_id: str | None = Field(default=None, min_length=8, max_length=200)
    dispatch_generation: int = Field(default=0, ge=0, le=1000)
    dispatch_token: str | None = Field(default=None, min_length=16, max_length=140, repr=False)
    job_generation: int = Field(default=1, ge=1, le=1000000)
    short_id: str = Field(pattern=r"^SHR-[A-Z2-7]{20}$")
    operation: str = Field(pattern=r"^(Process|Download|Side By Side|Segment)$")
    callback_url: str = Field(min_length=1, max_length=2048)
    raw_video: ObjectInput
    original_sound_volume: float = Field(default=1.0, ge=0.0, le=1.0, allow_inf_nan=False)
    sound: SoundInput | None = None
    source_video: ObjectInput | None = None
    source_start_ms: int = Field(default=0, ge=0)
    source_end_ms: int = Field(default=0, ge=0)
    composition_layout: str | None = Field(default=None, max_length=32)
    source_framing: str | None = Field(default=None, max_length=8)
    creator_framing: str | None = Field(default=None, max_length=8)
    creator_label: str = Field(default="Creator", max_length=140)
    output: OutputConfig

    @model_validator(mode="after")
    def validate_operation_inputs(self):
        if self.operation in {"Side By Side", "Segment"} and self.source_video is None:
            raise ValueError("Reusable source video is required")
        if self.operation == "Segment" and self.source_end_ms <= self.source_start_ms:
            raise ValueError("Invalid reusable source segment")
        if self.operation in {"Side By Side", "Segment"}:
            composition_options(self.operation, self.composition_layout, self.source_framing, self.creator_framing)
        elif any(value is not None for value in (self.composition_layout, self.source_framing, self.creator_framing)):
            raise ValueError("Composition options require a reuse operation")
        return self

    @field_validator("callback_url")
    @classmethod
    def validate_callback_url(cls, value: str) -> str:
        parsed = urlparse(value)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username or parsed.password:
            raise ValueError("Invalid callback URL")
        settings = get_settings()
        if settings.environment.lower() in {"production", "staging"}:
            if parsed.scheme != "https":
                raise ValueError("Callback URL must use HTTPS")
            if not settings.callback_allowed_hosts:
                raise ValueError("Callback host allowlist is not configured")
        if settings.callback_allowed_hosts and parsed.hostname.lower() not in settings.callback_allowed_hosts:
            raise ValueError("Callback host is not allowed")
        return value


class CompatibilityRequest(StrictModel):
    nonce: str = Field(pattern=r"^[0-9a-f]{32}$")
    contract_version: int = Field(ge=1, strict=True)
    source_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    callback_url: str = Field(min_length=1, max_length=2048)


class InternalJobLookupRequest(StrictModel):
    job_id: str = Field(min_length=1, max_length=200)
    idempotency_key: str | None = Field(default=None, min_length=8, max_length=200)


RUNTIME_IDENTITY = identity()

app = FastAPI(title="AOS Video Processing Service", version="2.0.0")
instrument_app(app, "aos-video-processing")


@app.get("/health")
def health():
    settings = get_settings()
    return {"ok": True, "service": settings.service_name, "environment": settings.environment}


@app.get("/ready")
def ready():
    try:
        redis = get_redis()
        redis.ping()
        dependency_ready("redis")
    except Exception as exc:
        return readiness_error("redis", exc)
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe") or not shutil.which("prlimit"):
        return readiness_error("ffmpeg", RuntimeError("required video binaries are unavailable"))
    dependency_ready("ffmpeg")
    return {"ok": True, "ready": True}


async def _verified_json(request: Request, signature: str | None) -> bytes:
    body = await request.body()
    if not verify_signature(get_settings().request_secret, body, signature):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid signature")
    return body


@app.post("/internal/compatibility")
async def internal_compatibility(request: Request, x_aos_signature: str | None = Header(default=None)):
    """Signed, non-mutating release challenge. Never enqueues synthetic work."""
    raw = await _verified_json(request, x_aos_signature)
    probe = CompatibilityRequest.model_validate_json(raw)
    settings = get_settings()
    actual = RUNTIME_IDENTITY
    if probe.contract_version != actual["contract_version"] or probe.source_digest != actual["source_digest"]:
        raise HTTPException(status_code=409, detail="Video contract or source mismatch")
    try:
        VideoJobRequest.validate_callback_url(probe.callback_url)
    except ValueError:
        raise HTTPException(status_code=409, detail="Video callback configuration mismatch") from None
    if not settings.callback_secret:
        raise HTTPException(status_code=503, detail="Video callback secret unavailable")
    if not all(shutil.which(tool) for tool in ("ffmpeg", "ffprobe", "prlimit")):
        raise HTTPException(status_code=503, detail="Video tools unavailable")
    try:
        get_redis().ping()
    except Exception:
        raise HTTPException(status_code=503, detail="Video Redis unavailable") from None
    evidence = {"nonce": probe.nonce, **actual, "ready": True}
    return {**evidence, "callback_proof": build_signature(settings.callback_secret, canonical_bytes(evidence))}


@app.post("/jobs", status_code=status.HTTP_202_ACCEPTED)
async def create_job(request: Request, x_aos_signature: str | None = Header(default=None)):
    settings = get_settings()
    raw_body = await _verified_json(request, x_aos_signature)
    payload = VideoJobRequest.model_validate_json(raw_body)
    decision = dispatch_details(payload.model_dump(), get_queue())
    rq_job = decision["job"]
    service_job_id = getattr(rq_job, "id", None) or payload.idempotency_key
    return {
        "ok": True, "message": "Video job accepted.", "job_id": payload.job_id,
        "service_job_id": service_job_id, "dispatch_action": decision["dispatch_action"],
        "authoritative_generation": decision["authoritative_generation"], "work_state": decision["work_state"],
        "callback_state": decision["callback_state"], "terminal_result_type": decision.get("terminal_result_type") or None,
        "result_digest": decision.get("result_digest") or None, "queue": settings.queue_name,
    }


@app.post("/internal/jobs/status")
async def internal_job_status(request: Request, x_aos_signature: str | None = Header(default=None)):
    raw_body = await _verified_json(request, x_aos_signature)
    payload = InternalJobLookupRequest.model_validate_json(raw_body)
    settings = get_settings()
    redis = get_redis()
    stable_id = payload.idempotency_key or payload.job_id
    result = job_status(redis, "video_processing", stable_id, get_queue(), stale_heartbeat_seconds=settings.stale_heartbeat_seconds)
    progress = read_progress(redis, stable_id, result)
    if progress is not None:
        result["progress"] = progress
    return result


@app.post("/internal/jobs/callback/replay", status_code=status.HTTP_202_ACCEPTED)
async def internal_callback_replay(request: Request, x_aos_signature: str | None = Header(default=None)):
    raw_body = await _verified_json(request, x_aos_signature)
    payload = InternalJobLookupRequest.model_validate_json(raw_body)
    settings = get_settings()
    return replay_callback_delivery(
        redis=get_redis(), queue=get_queue(), service_type="video_processing",
        stable_id=payload.idempotency_key or payload.job_id, callback_worker_method="app.worker.deliver_callback_job",
        callback_timeout_seconds=settings.callback_job_timeout_seconds, callback_max_attempts=settings.callback_max_attempts,
        result_ttl_seconds=settings.durable_result_ttl_seconds, failure_ttl_seconds=settings.failure_ttl_seconds,
        callback_queue=get_callback_queue(),
    )


@app.post("/internal/jobs/work/replay", status_code=status.HTTP_202_ACCEPTED)
async def internal_work_replay(request: Request, x_aos_signature: str | None = Header(default=None)):
    raw_body = await _verified_json(request, x_aos_signature)
    payload = InternalJobLookupRequest.model_validate_json(raw_body)
    settings = get_settings()
    return authorize_work_replay(
        redis=get_redis(), queue=get_queue(), service_type="video_processing",
        stable_id=payload.idempotency_key or payload.job_id,
        result_ttl_seconds=settings.durable_result_ttl_seconds, callback_queue=get_callback_queue(),
    )
