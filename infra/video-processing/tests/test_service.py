from __future__ import annotations

import json
from types import SimpleNamespace

from app import config, main
from app.security import build_signature, verify_signature
from fastapi.testclient import TestClient

SECRET = "unit-test-secret"


def settings(**overrides):
	values = {
		"service_name": "aos-video-processing",
		"environment": "test",
		"request_secret": SECRET,
		"queue_name": "video",
		"job_timeout_seconds": 600,
		"result_ttl_seconds": 60,
		"failure_ttl_seconds": 60,
		"callback_allowed_hosts": (),
	}
	values.update(overrides)
	return config.Settings(**values)


def test_settings_fixture_uses_canonical_status_configuration():
	configured = settings()
	assert isinstance(configured, config.Settings)
	assert configured.stale_heartbeat_seconds == config.Settings().stale_heartbeat_seconds
	assert settings(stale_heartbeat_seconds=240).stale_heartbeat_seconds == 240


def payload() -> dict:
	return {
		"job_id": "a1b2c3d4e5",
		"idempotency_key": "stable-video-job-key",
		"short_id": "SHR-AAAAAAAAAAAAAAAAAAAA",
		"callback_url": "https://callback.invalid/video",
		"raw_video": {"bucket": "synthetic", "object_key": "clip.mp4", "size_bytes": 1024},
		"operation": "Process",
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


def signed(data: dict) -> tuple[bytes, dict[str, str]]:
	body = json.dumps(data, separators=(",", ":")).encode()
	return body, {"X-AOS-Signature": build_signature(SECRET, body)}


def test_configuration_bounds(monkeypatch):
	monkeypatch.setenv("VIDEO_JOB_TIMEOUT_SECONDS", "1")
	monkeypatch.setenv("VIDEO_MAX_DURATION_SECONDS", "0")
	assert config._int("VIDEO_JOB_TIMEOUT_SECONDS", 1800, min_value=60) == 60
	assert config._int("VIDEO_MAX_DURATION_SECONDS", 180, min_value=1) == 1


def test_callback_allowlist_always_includes_deployed_frappe_site(monkeypatch):
	monkeypatch.setenv(
		"VIDEO_CALLBACK_URL",
		"https://aos-staging.duckdns.org/api/method/aos.api.internal.video_processing.handle_callback",
	)
	monkeypatch.setenv("FRAPPE_SITE_NAME", "aos-staging.duckdns.org")
	monkeypatch.setenv("VIDEO_CALLBACK_ALLOWED_HOSTS", "secondary.example.com,aos-extra.example.com")
	hosts = config.Settings().callback_allowed_hosts
	assert hosts == ("aos-staging.duckdns.org", "secondary.example.com", "aos-extra.example.com")


def test_signature_checks():
	body = b"payload"
	signature = build_signature(SECRET, body)
	assert verify_signature(SECRET, body, signature)
	assert not verify_signature(SECRET, b"other", signature)
	assert not verify_signature(SECRET, body, None)
	assert not verify_signature("", body, signature)


def test_health(monkeypatch):
	monkeypatch.setattr(main, "get_settings", lambda: settings())
	response = TestClient(main.app).get("/health")
	assert response.status_code == 200
	assert response.json()["service"] == "aos-video-processing"


def test_ready_requires_redis_and_video_binaries(monkeypatch):
	class Redis:
		def ping(self):
			return True

	monkeypatch.setattr(main, "get_redis", Redis)
	monkeypatch.setattr(main.shutil, "which", lambda name: f"/usr/bin/{name}")
	response = TestClient(main.app).get("/ready")
	assert response.status_code == 200
	assert response.json() == {"ok": True, "ready": True}


def test_ready_fails_when_ffmpeg_binary_is_missing(monkeypatch):
	class Redis:
		def ping(self):
			return True

	monkeypatch.setattr(main, "get_redis", Redis)
	monkeypatch.setattr(main.shutil, "which", lambda name: None if name == "ffmpeg" else f"/usr/bin/{name}")
	response = TestClient(main.app).get("/ready")
	assert response.status_code == 503
	assert response.json()["ready"] is False


def test_job_accepts_original_sound_output_locations(monkeypatch):
	calls = []

	class Queue:
		def fetch_job(self, _job_id):
			return None

		def enqueue(self, *args, **kwargs):
			calls.append((args, kwargs))
			return SimpleNamespace(id="rq-original-sound")

	monkeypatch.setattr(main, "get_settings", lambda: settings())
	monkeypatch.setattr(main, "get_queue", Queue)
	data = payload()
	data["output"].update(
		{
			"sound_bucket": "aos-public",
			"sound_base_path": "shorts/original-audio",
		}
	)
	body, headers = signed(data)
	response = TestClient(main.app).post("/jobs", content=body, headers=headers)

	assert response.status_code == 202
	assert response.json()["service_job_id"] == "rq-original-sound"
	enqueued_payload = calls[0][0][1]
	assert enqueued_payload["output"]["sound_bucket"] == "aos-public"
	assert enqueued_payload["output"]["sound_base_path"] == "shorts/original-audio"


def test_valid_job_is_enqueued(monkeypatch):
	calls = []

	class Queue:
		def fetch_job(self, _job_id):
			return None

		def enqueue(self, *args, **kwargs):
			calls.append((args, kwargs))
			return SimpleNamespace(id="rq-1")

	monkeypatch.setattr(main, "get_settings", lambda: settings())
	monkeypatch.setattr(main, "get_queue", Queue)
	body, headers = signed(payload())
	response = TestClient(main.app).post("/jobs", content=body, headers=headers)
	assert response.status_code == 202
	assert response.json()["service_job_id"] == "rq-1"
	assert calls[0][1]["job_id"] == "stable-video-job-key"


def test_queue_failure_returns_server_error(monkeypatch):
	class Queue:
		def fetch_job(self, _job_id):
			return None

		def enqueue(self, *_args, **_kwargs):
			raise RuntimeError("synthetic queue failure")

	monkeypatch.setattr(main, "get_settings", lambda: settings())
	monkeypatch.setattr(main, "get_queue", Queue)
	body, headers = signed(payload())
	response = TestClient(main.app, raise_server_exceptions=False).post(
		"/jobs", content=body, headers=headers
	)
	assert response.status_code == 500


def test_signature_and_schema_validation(monkeypatch):
	monkeypatch.setattr(main, "get_settings", lambda: settings())
	client = TestClient(main.app)
	assert client.post("/jobs", json=payload()).status_code == 401

	invalid = payload()
	invalid["force"] = "not-a-boolean"
	body, headers = signed(invalid)
	response = client.post("/jobs", content=body, headers=headers)
	assert response.status_code == 422
	assert response.json()["error"] == "VALIDATION_ERROR"
	assert isinstance(response.json()["data"]["fields"], list)

	missing = payload()
	missing.pop("short_id")
	body, headers = signed(missing)
	assert client.post("/jobs", content=body, headers=headers).status_code == 422


def test_blank_secret_fails_closed(monkeypatch):
	monkeypatch.setattr(main, "get_settings", lambda: settings(request_secret=""))
	body, headers = signed(payload())
	assert TestClient(main.app).post("/jobs", content=body, headers=headers).status_code == 401


def test_operational_metrics_are_private_and_redacted(monkeypatch):
	secret = "metrics-token-secret-0123456789"
	monkeypatch.setenv("AOS_METRICS_ALLOW_LOOPBACK", "false")
	monkeypatch.setenv("AOS_METRICS_TOKEN", secret)
	client = TestClient(main.app)
	denied = client.get("/metrics")
	assert denied.status_code == 403
	response = client.get("/metrics", headers={"Authorization": f"Bearer {secret}"})
	assert response.status_code == 200
	assert "aos_companion_http_requests_total" in response.text
	assert "aos_companion_http_request_duration_seconds" in response.text
	assert "aos_companion_unhandled_exceptions_total" in response.text
	assert "aos_companion_dependency_ready" in response.text
	assert secret not in response.text
	assert "authorization" not in response.text.lower()


def test_unhandled_exception_response_never_leaks_raw_details():
	leaked = "token=do-not-leak /srv/private/internal.py https://internal.invalid"
	path = f"/__observability_failure_{main.app.title.replace(' ', '_').lower()}"

	async def fail_for_test():
		raise RuntimeError(leaked)

	main.app.add_api_route(path, fail_for_test, methods=["GET"], include_in_schema=False)
	response = TestClient(main.app, raise_server_exceptions=False).get(path)
	assert response.status_code == 500
	serialized = response.text
	assert "INTERNAL_ERROR" in serialized
	assert leaked not in serialized
	assert "/srv/private" not in serialized
	assert "internal.invalid" not in serialized
	assert "Traceback" not in serialized


def test_request_validation_error_redacts_sensitive_input(caplog):
	import asyncio

	from app.observability import render_metrics, request_validation_error_handler
	from fastapi.exceptions import RequestValidationError
	from starlette.requests import Request

	sensitive = "Bearer super-secret-token https://internal.invalid /srv/private/key.pem"
	request = Request({"type": "http", "method": "POST", "path": "/jobs", "headers": []})
	exc = RequestValidationError(
		[
			{
				"type": "string_type",
				"loc": ("body", "payload", "url"),
				"msg": "Input should be a valid string",
				"input": sensitive,
				"ctx": {"error": sensitive},
			}
		]
	)
	response = asyncio.run(request_validation_error_handler(request, exc))
	serialized = response.body.decode("utf-8") + caplog.text + render_metrics()
	assert response.status_code == 422
	assert "VALIDATION_ERROR" in serialized
	assert "payload.url" in serialized
	assert sensitive not in serialized
	assert "super-secret-token" not in serialized
	assert "internal.invalid" not in serialized
	assert "/srv/private" not in serialized


def test_idempotent_dispatch_uses_stable_job_id_and_preserves_active_generation(redis_conn, rq_queue):
	from app.idempotent_dispatch import enqueue_idempotent
	from rq import Retry

	payload = {
		"job_id": "service-job-1",
		"idempotency_key": "stable-dispatch-id",
		"dispatch_id": "stable-outbox-id",
		"dispatch_generation": 1,
		"dispatch_token": "a" * 32,
		"callback_url": "https://callback.invalid/result",
	}
	job, action = enqueue_idempotent(
		queue=rq_queue,
		worker_method="app.worker.process",
		payload=payload,
		job_timeout=300,
		result_ttl=3600,
		failure_ttl=3600,
		retry=Retry(max=1),
	)
	assert action == "enqueued"
	assert job.id == "stable-dispatch-id"

	recovery = {**payload, "dispatch_generation": 2, "dispatch_token": "b" * 32}
	job_again, action_again = enqueue_idempotent(
		queue=rq_queue,
		worker_method="app.worker.process",
		payload=recovery,
		job_timeout=300,
		result_ttl=3600,
		failure_ttl=3600,
		retry=Retry(max=1),
	)
	assert job_again.id == job.id
	# The queued older generation has not begun external work and is safely
	# replaced under the same stable work ID.
	assert action_again == "stale_generation_replaced"
	assert rq_queue.fetch_job("stable-dispatch-id").args[0]["dispatch_generation"] == 2


def test_validation_location_normalization_never_echoes_dynamic_keys(caplog):
	import asyncio
	import json as _json

	from app.observability import request_validation_error_handler
	from app.validation_fields import normalize_validation_location
	from fastapi import Request
	from fastapi.exceptions import RequestValidationError

	sensitive_values = [
		"https://internal.invalid/secret",
		"/srv/private/token.txt",
		"Bearer super-secret-token",
		"eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJzZWNyZXQifQ.signature",
		"x" * 500,
		"control\x00\nkey",
	]
	for sensitive in sensitive_values:
		field = normalize_validation_location(("body", "payload", "items", 7, sensitive))
		assert field == "payload.items[].field"
		assert sensitive not in field

	nested = normalize_validation_location(("body", "payload", "attacker_key", "nested_key"))
	assert nested == "payload.item.field"

	scope = {
		"type": "http",
		"method": "POST",
		"path": "/jobs",
		"headers": [],
		"query_string": b"",
		"client": ("127.0.0.1", 1),
		"server": ("test", 80),
		"scheme": "http",
	}
	exc = RequestValidationError(
		[
			{
				"type": "value_error",
				"loc": ("body", "payload", "items", 0, sensitive_values[0]),
				"msg": "bad",
				"input": "secret",
			}
		]
	)
	response = asyncio.run(request_validation_error_handler(Request(scope), exc))
	serialized = response.body.decode("utf-8") + caplog.text
	assert response.status_code == 422
	assert "payload.items[].field" in serialized
	for sensitive in sensitive_values:
		assert sensitive not in serialized
	assert "secret" not in _json.dumps(_json.loads(response.body)).lower()


def test_internal_job_status_endpoint_is_signed_and_bounded(monkeypatch):
	monkeypatch.setattr(main, "get_settings", lambda: settings())
	client = TestClient(main.app)
	payload = {"job_id": "service-job-status", "idempotency_key": "stable-status-id"}
	assert client.post("/internal/jobs/status", json=payload).status_code == 401
	body, headers = signed(payload)
	response = client.post("/internal/jobs/status", content=body, headers=headers)
	assert response.status_code == 200
	data = response.json()
	assert data["state"] == "absent"
	assert "result_payload" not in data
	assert "dispatch_token" not in data
	assert client.post("/internal/jobs/callback/replay", json=payload).status_code == 401


def test_video_job_request_accepts_reuse_operations():
	from app.main import VideoJobRequest

	data = payload()
	data.update(
		{
			"operation": "Segment",
			"source_video": {
				"bucket": "public",
				"object_key": "shorts/playback/source.mp4",
				"size_bytes": 1024,
			},
			"source_start_ms": 1000,
			"source_end_ms": 5000,
		}
	)
	request = VideoJobRequest.model_validate(data)
	assert request.short_id == "SHR-AAAAAAAAAAAAAAAAAAAA"
	assert request.operation == "Segment"
	assert request.source_start_ms == 1000
	assert request.source_end_ms == 5000


def test_video_job_volume_contract_preserves_zero_and_defaults(monkeypatch):
	monkeypatch.setattr(main, "get_settings", lambda: settings())
	data = payload()
	assert main.VideoJobRequest.model_validate(data).original_sound_volume == 1.0
	data["original_sound_volume"] = 0.0
	data["sound"] = {"bucket": "synthetic", "object_key": "music.m4a", "volume": 0.0}
	parsed = main.VideoJobRequest.model_validate(data).model_dump()
	assert parsed["original_sound_volume"] == parsed["sound"]["volume"] == 0.0


def test_sound_trim_contract():
	import pytest
	from pydantic import ValidationError

	base = {"bucket": "synthetic", "object_key": "music.m4a"}
	assert main.SoundInput.model_validate(base).duration_ms == 0
	assert main.SoundInput.model_validate({**base, "start_ms": 1000, "duration_ms": 2000}).duration_ms == 2000
	for start, duration in [(1, 0), (-1, 1), (0, -1), (600000, 1), (True, 1), (0, 1.5)]:
		with pytest.raises(ValidationError):
			main.SoundInput.model_validate({**base, "start_ms": start, "duration_ms": duration})


def test_compatibility_challenge_checks_source_and_callback_secret(monkeypatch):
	from app.contract import canonical_bytes

	monkeypatch.setattr(main, "get_settings", lambda: settings(callback_secret="unit-test-callback"))
	monkeypatch.setattr(main.shutil, "which", lambda name: "/usr/bin/" + name)
	request = {**main.RUNTIME_IDENTITY, "nonce": "a" * 32, "callback_url": "https://callback.invalid/video"}
	body, headers = signed(request)
	result = TestClient(main.app).post("/internal/compatibility", content=body, headers=headers)
	assert result.status_code == 200
	data = result.json()
	proof = data.pop("callback_proof")
	assert data == {**main.RUNTIME_IDENTITY, "nonce": "a" * 32, "ready": True}
	assert verify_signature("unit-test-callback", canonical_bytes(data), proof)


def test_compatibility_rejects_unsigned_and_mismatched_requests(monkeypatch):
	monkeypatch.setattr(main, "get_settings", lambda: settings(callback_secret="unit-test-callback"))
	request = {**main.RUNTIME_IDENTITY, "nonce": "b" * 32, "callback_url": "https://callback.invalid/video"}
	client = TestClient(main.app)
	assert client.post("/internal/compatibility", json=request).status_code == 401
	for patch in ({"source_digest": "0" * 64}, {"contract_version": 999}):
		body, headers = signed({**request, **patch})
		assert client.post("/internal/compatibility", content=body, headers=headers).status_code == 409
	monkeypatch.setattr(
		main,
		"get_settings",
		lambda: settings(callback_secret="unit-test-callback", callback_allowed_hosts=("other.invalid",)),
	)
	body, headers = signed(request)
	assert client.post("/internal/compatibility", content=body, headers=headers).status_code == 409


def test_composition_wire_options_are_optional_and_operation_scoped():
	import pytest
	from pydantic import ValidationError

	data = payload()
	assert main.VideoJobRequest.model_validate(data).composition_layout is None
	data.update(
		operation="Side By Side",
		source_video={"bucket": "synthetic", "object_key": "original.mp4"},
		composition_layout="top_bottom",
		source_framing="blur",
		creator_framing="fill",
	)
	parsed = main.VideoJobRequest.model_validate(data).model_dump()
	assert parsed["composition_layout"] == "top_bottom"
	assert parsed["source_framing"] == "blur"
	assert parsed["creator_framing"] == "fill"
	for invalid in (
		{"composition_layout": "sequential"},
		{"source_framing": "crop=100"},
		{"operation": "Process"},
		{"operation": "Segment", "source_start_ms": 0, "source_end_ms": 500},
	):
		with pytest.raises(ValidationError):
			main.VideoJobRequest.model_validate({**data, **invalid})
	segment = main.VideoJobRequest.model_validate(
		{**data, "operation": "Segment", "composition_layout": "sequential", "source_end_ms": 500}
	)
	assert segment.composition_layout == "sequential"
