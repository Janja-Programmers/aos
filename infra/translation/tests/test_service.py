from __future__ import annotations

import pytest
from app import main
from app.detector import LanguageDetector
from app.languages import normalize_language_code, supported_languages
from app.translator import TranslationConfig, TranslationError, TranslatorRuntime, ValidationError, get_config
from fastapi.testclient import TestClient

AUTH = {"X-AOS-Internal-Token": "unit-test-translation-token"}


def config():
	return TranslationConfig(
		model_path="/missing",
		model_name="m2m100-test",
		device="cpu",
		compute_type="int8",
		max_chars=5000,
		model_build="test-revision-ct2-int8",
	)


def test_private_endpoints_require_secret(monkeypatch):
	client = TestClient(main.app)
	assert client.get("/languages").status_code == 401
	assert client.post("/detect", json={"text": "Hello world"}).status_code == 401
	assert (
		client.post(
			"/translate", json={"text": "hello", "source_language": "en", "target_language": "sw"}
		).status_code
		== 401
	)
	monkeypatch.delenv("TRANSLATION_INTERNAL_TOKEN")
	assert client.get("/languages", headers=AUTH).status_code == 503


def test_model_name_and_built_pinned(monkeypatch):
	monkeypatch.setattr(main, "get_config", config)
	assert TestClient(main.app).get("/health").json()["model_name"] == "m2m100-test"
	data = TestClient(main.app).get("/languages", headers=AUTH).json()
	assert data["model_build"] == config().model_build
	assert "sw" in {item["code"] for item in data["items"]}
	assert "zh" in {item["code"] for item in data["items"]}


def test_no_english_source_fallback():
	runtime = TranslatorRuntime(config())
	with pytest.raises(ValidationError):
		runtime.translate(text="Hello", source_language=None, target_language="sw")
	assert runtime.is_loaded is False
	data = runtime.translate(text="  Hello  ", source_language="en", target_language="en")
	assert data.translated_content == "Hello"
	assert data.model_build == config().model_build
	assert runtime.is_loaded is False


def test_short_lid_abstains_without_loading_weights():
	assert LanguageDetector().detect("OK")["uncertain"] is True


def test_provider_apis_fake_runtime(monkeypatch):
	class FakeRuntime:
		def translate(self, **kwargs):
			return TranslatorRuntime(config()).translate(**kwargs)

	monkeypatch.setattr(main, "get_runtime", FakeRuntime)
	response = TestClient(main.app).post(
		"/translate", headers=AUTH, json={"text": "Hello", "source_language": "en", "target_language": "en"}
	)
	assert response.status_code == 200
	assert response.json()["provider"] == "m2m100"
	missing = TestClient(main.app).post(
		"/translate", headers=AUTH, json={"text": "Hello", "target_language": "sw"}
	)
	assert missing.status_code == 422


def test_detection_response_and_busy_failure(monkeypatch):
	class FakeDetector:
		def detect(self, text):
			return {"language": "sw", "confidence": 0.9, "uncertain": False}

	monkeypatch.setattr(main, "get_detector", FakeDetector)
	assert (
		TestClient(main.app)
		.post("/detect", headers=AUTH, json={"text": "Habari za asubuhi"})
		.json()["language"]
		== "sw"
	)


def test_normalized_language_codes_are_provider_neutral():
	assert normalize_language_code("swh_Latn").code == "sw"
	assert normalize_language_code("de").code == "de"
	assert normalize_language_code("zh-Hans").code == "zh-Hans"
	assert normalize_language_code("zh-Hant").code == "zh-Hant"
	assert normalize_language_code("zh-TW").code == "zh-Hant"
	assert normalize_language_code("cmn_Hani").code == "zh"
	assert [entry["label"] for entry in supported_languages()] == sorted(
		entry["label"] for entry in supported_languages()
	)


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
