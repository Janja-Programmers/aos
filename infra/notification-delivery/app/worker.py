from __future__ import annotations

import datetime
import hashlib
import json
import logging
import time
from pathlib import Path
from typing import Any

import requests

try:
	import firebase_admin
	from firebase_admin import credentials, messaging
except Exception:  # pragma: no cover - import failure handled at runtime
	firebase_admin = None
	credentials = None
	messaging = None

from app.config import get_settings
from app.durable_lifecycle import RetryableWorkError, deliver_callback, execute_work_job
from app.queue import get_queue, get_redis
from app.security import build_signature

try:
	from rq import get_current_job
except Exception:  # pragma: no cover
	get_current_job = None

logger = logging.getLogger(__name__)


class NotificationDeliveryError(Exception):
	pass


_FIREBASE_INITIALIZED = False


def _json_bytes(payload: dict[str, Any]) -> bytes:
	return json.dumps(payload, separators=(",", ":"), sort_keys=True, default=str).encode("utf-8")


def _callback(callback_url: str, payload: dict[str, Any]) -> Any:
	if not callback_url:
		return
	settings = get_settings()
	body = _json_bytes(payload)
	timestamp = str(int(time.time()))
	signed_payload = timestamp.encode("utf-8") + b"." + body
	headers = {
		"Content-Type": "application/json",
		"X-AOS-Callback-Timestamp": timestamp,
		"X-AOS-Notification-Callback-Signature": build_signature(settings.callback_secret, signed_payload),
	}
	response = requests.post(
        callback_url,
        data=body,
        headers=headers,
        timeout=settings.callback_http_timeout_seconds,
    )
	return response


def _stringify_data(data: dict | None) -> dict[str, str]:
	return {str(k): str(v) for k, v in (data or {}).items() if v is not None}


def _chunk(records: list[dict[str, Any]], size: int):
	for idx in range(0, len(records), size):
		yield records[idx : idx + size]


def _normalize_android_priority(priority: str | None) -> str | None:
	value = str(priority or "").strip().lower()
	return value if value in {"high", "normal"} else None


def _normalize_android_notification_priority(priority: str | None) -> str | None:
	value = str(priority or "").strip().lower()
	return value if value in {"min", "low", "default", "high", "max"} else None


def _build_android_config(
	options: dict[str, Any] | None,
	*,
	collapse_key: str | None = None,
	include_notification_options: bool = True,
):
	if not messaging:
		return None
	options = options or {}
	priority = _normalize_android_priority(options.get("priority"))
	notification_priority = _normalize_android_notification_priority(
		options.get("android_notification_priority")
	)
	android_channel_id = options.get("android_channel_id")
	ttl_seconds = options.get("ttl_seconds")

	if not any(
		[
			priority,
			notification_priority if include_notification_options else None,
			android_channel_id if include_notification_options else None,
			ttl_seconds is not None,
			collapse_key,
		]
	):
		return None

	ttl = None
	if ttl_seconds is not None:
		try:
			ttl = datetime.timedelta(seconds=max(0, int(ttl_seconds)))
		except Exception:
			ttl = None

	android_notification = None
	if include_notification_options and (android_channel_id or notification_priority):
		android_notification = messaging.AndroidNotification(
			channel_id=android_channel_id,
			priority=notification_priority,
		)

	return messaging.AndroidConfig(
		priority=priority,
		ttl=ttl,
		collapse_key=collapse_key,
		notification=android_notification,
	)


def _ttl_seconds(options: dict[str, Any] | None) -> int | None:
	value = (options or {}).get("ttl_seconds")
	if value is None:
		return None
	try:
		return max(0, min(int(value), 86400))
	except (TypeError, ValueError):
		return None


def _build_apns_config(options: dict[str, Any] | None):
	if not messaging:
		return None
	options = options or {}
	priority = _normalize_android_priority(options.get("priority"))
	ttl_seconds = _ttl_seconds(options)
	headers: dict[str, str] = {}
	if priority:
		headers["apns-priority"] = "10" if priority == "high" else "5"
	if ttl_seconds is not None:
		headers["apns-expiration"] = str(int(time.time()) + ttl_seconds)
	return messaging.APNSConfig(headers=headers) if headers else None


def _build_webpush_config(options: dict[str, Any] | None):
	if not messaging:
		return None
	options = options or {}
	priority = _normalize_android_priority(options.get("priority"))
	ttl_seconds = _ttl_seconds(options)
	headers: dict[str, str] = {}
	if priority:
		headers["Urgency"] = "high" if priority == "high" else "normal"
	if ttl_seconds is not None:
		headers["TTL"] = str(ttl_seconds)
	return messaging.WebpushConfig(headers=headers) if headers else None


def _is_transient_incoming_call(payload: dict[str, Any]) -> bool:
	return (
		str(payload.get("event") or "").strip() == "aos_incoming_call"
		and str(payload.get("delivery_kind") or "").strip().lower() == "transient"
	)


def _registration_kind(registration: dict[str, Any]) -> str:
	kind = str(registration.get("registration_kind") or "").strip().lower()
	if kind not in {"token", "fid"}:
		raise ValueError("Invalid Firebase registration kind")
	return kind


def _is_android_token(token: dict[str, Any]) -> bool:
	return str(token.get("device_type") or "").strip().lower() == "android"


def _incoming_call_collapse_key(data_payload: dict[str, str]) -> str | None:
	call_id = str(data_payload.get("call_id") or "").strip()
	if not call_id:
		return None
	# Call IDs are server-controlled public IDs. Keep the key short and stable so
	# retries/replacements for the same ringing call collapse on Android.
	return f"aos-call:{call_id}"[:64]


def _init_firebase() -> None:
	global _FIREBASE_INITIALIZED
	settings = get_settings()

	if settings.dry_run:
		return
	if _FIREBASE_INITIALIZED:
		return
	if any(module is None for module in (firebase_admin, credentials)):
		raise NotificationDeliveryError("firebase-admin is not installed")

	service_account_path = Path(settings.firebase_service_account_path)
	if not service_account_path.exists():
		raise NotificationDeliveryError(f"Firebase service account not found: {service_account_path}")

	if not firebase_admin._apps:
		cred = credentials.Certificate(str(service_account_path))
		firebase_admin.initialize_app(cred, options={"httpTimeout": settings.provider_timeout_seconds})

	_FIREBASE_INITIALIZED = True


def _exception_detail(exc: Exception | None) -> dict[str, Any]:
	"""Return bounded provider diagnostics without raw exception text."""
	if exc is None:
		return {"error_class": "UnknownProviderError"}

	detail: dict[str, Any] = {"error_class": exc.__class__.__name__[:80]}
	for attr in ("code", "error_code"):
		value = getattr(exc, attr, None)
		if value is not None:
			safe = str(value).strip()[:120]
			if safe and all(ch.isalnum() or ch in "._-" for ch in safe):
				detail[attr] = safe

	http_response = getattr(exc, "http_response", None)
	status_code = getattr(http_response, "status_code", None) if http_response is not None else None
	if isinstance(status_code, int):
		detail["http_status"] = status_code
	return detail


def _is_inactive_token_error(detail: dict[str, Any] | str) -> bool:
	if isinstance(detail, dict):
		text = " ".join(str(value or "") for value in detail.values())
	else:
		text = str(detail or "")
	text_lower = text.lower()

	needles = [
		"registration-token-not-registered",
		"invalid-registration-token",
		"requested entity was not found",
		"the registration token is not a valid fcm registration token",
		"unregistered",
		"notregistered",
		"invalid_argument",
		"invalid-argument",
		"sender_id_mismatch",
		"sender-id-mismatch",
		"mismatched-credential",
		"mismatched sender",
		"sender id mismatch",
	]
	return any(needle in text_lower for needle in needles)


def _is_retryable_provider_error(detail: dict[str, Any] | str) -> bool:
	if isinstance(detail, dict):
		text = " ".join(str(value or "") for value in detail.values()).lower()
		status_code = detail.get("http_status")
	else:
		text = str(detail or "").lower()
		status_code = None
	if isinstance(status_code, int) and status_code in {408, 425, 429, 500, 502, 503, 504}:
		return True
	return any(
		needle in text
		for needle in (
			"unavailable",
			"internalerror",
			"internal-error",
			"resourceexhausted",
			"resource-exhausted",
			"quota-exceeded",
			"deadline",
			"timeout",
			"temporar",
		)
	)


def _rq_retries_left() -> int:
	if get_current_job is None:
		return 0
	try:
		job = get_current_job()
		return max(0, int(getattr(job, "retries_left", 0) or 0)) if job else 0
	except Exception:
		return 0


_SHORT_EVENTS = frozenset({"aos_new_short", "aos_short_like", "aos_short_comment", "aos_short_mention", "aos_comment_reply", "aos_short_approved", "aos_short_processing_failed", "aos_short_moderation_action", "aos_short_comment_like", "aos_short_repost", "aos_short_duet", "aos_short_stitch"})


def _authorize_short_push(payload: dict[str, Any]) -> bool:
	"""Fresh signed read-only decision from the source domain before each send."""
	try:
		request = {key: payload.get(key) for key in ("job_id", "idempotency_key", "dispatch_id", "dispatch_generation", "dispatch_token")}
		request["operation"] = "authorize_short_delivery"
		response = _callback(str(payload.get("callback_url") or ""), request)
		if response is None:
			raise ValueError("Missing authorization endpoint")
		response.raise_for_status()
		value = response.json()
		envelope = value.get("message", value)
		decision = envelope.get("data", {}).get("allowed")
		if envelope.get("ok") is not True or type(decision) is not bool:
			raise ValueError("Invalid authorization decision")
		return decision
	except Exception as exc:
		# Unreachable or old backend never authorizes sending private content.
		raise RetryableWorkError("Short notification authorization unavailable") from exc


def _privacy_skipped() -> dict[str, Any]:
	return {"status": "skipped", "success_count": 0, "failure_count": 0,
		"inactive_token_hashes": [], "provider_responses": [],
		"retryable_failure_count": 0, "error": "short_authorization_denied"}


def _send_push(payload: dict[str, Any]) -> dict[str, Any]:
	settings = get_settings()
	tokens = payload.get("tokens") if isinstance(payload.get("tokens"), list) else []
	tokens = [token for token in tokens if isinstance(token, dict) and token.get("token")]

	if not tokens:
		return {
			"status": "skipped",
			"success_count": 0,
			"failure_count": 0,
			"inactive_token_hashes": [],
			"provider_responses": [],
			"retryable_failure_count": 0,
			"error": None,
		}

	short_event = str(payload.get("event") or "") in _SHORT_EVENTS
	if short_event:
		# Sanitize old jobs already queued before the backend upgrade as well.
		payload = {**payload, "title": "AOS", "body": "Open AOS to view an activity update."}
		data = dict(payload.get("data") or {})
		data.pop("content", None)
		data.pop("reason", None)
		payload["data"] = data

	if settings.dry_run:
		if short_event and not _authorize_short_push(payload):
			return _privacy_skipped()
		return {
			"status": "delivered",
			"success_count": len(tokens),
			"failure_count": 0,
			"inactive_token_hashes": [],
			"provider_responses": [{"dry_run": True, "count": len(tokens)}],
			"retryable_failure_count": 0,
			"error": None,
		}

	_init_firebase()

	success_count = 0
	failure_count = 0
	inactive_hashes: list[str] = []
	retryable_failure_count = 0
	provider_responses: list[dict[str, Any]] = []
	first_error: str | None = None

	data_payload = _stringify_data(payload.get("data") if isinstance(payload.get("data"), dict) else {})
	if len(_json_bytes(data_payload)) > 3500:
		raise ValueError("FCM data payload is too large")
	estimated_envelope = {
		"notification": {
			"title": str(payload.get("title") or ""),
			"body": str(payload.get("body") or ""),
		},
		"data": data_payload,
	}
	if len(_json_bytes(estimated_envelope)) > 3500:
		raise ValueError("FCM notification envelope is too large")
	options = payload.get("options") if isinstance(payload.get("options"), dict) else {}
	is_native_incoming = _is_transient_incoming_call(payload)

	# Android incoming calls are intentionally data-only. A top-level FCM
	# notification payload can be consumed by the system tray while the app is
	# backgrounded/terminated, preventing the mobile background handler from
	# presenting native CallKit/ConnectionService UI. iOS/web retain the existing
	# alert+data contract because this service does not model APNs PushKit tokens.
	#
	# Firebase Admin supports both registration tokens and Firebase
	# Installation IDs (FIDs). Keep each provider request target-homogeneous so
	# response ordering maps exactly back to the registration metadata.
	groups: list[tuple[str, str, list[dict[str, Any]], bool]] = []

	def add_target_groups(delivery_mode: str, registrations: list[dict[str, Any]], data_only: bool) -> None:
		for registration_kind in ("token", "fid"):
			selected = [row for row in registrations if _registration_kind(row) == registration_kind]
			if selected:
				groups.append((delivery_mode, registration_kind, selected, data_only))

	if is_native_incoming:
		android_tokens = [row for row in tokens if _is_android_token(row)]
		other_tokens = [row for row in tokens if not _is_android_token(row)]
		if android_tokens:
			add_target_groups("android_data_only", android_tokens, True)
		if other_tokens:
			add_target_groups("alert_and_data", other_tokens, False)
	else:
		add_target_groups("alert_and_data", tokens, False)

	chunk_index = 0
	for delivery_mode, registration_kind, group_tokens, data_only in groups:
		android_config = _build_android_config(
			options,
			collapse_key=_incoming_call_collapse_key(data_payload) if data_only else None,
			include_notification_options=not data_only,
		)
		apns_config = _build_apns_config(options)
		webpush_config = _build_webpush_config(options)
		for chunk in _chunk(group_tokens, max(1, min(settings.max_tokens_per_multicast, 500))):
			target_values = [row["token"] for row in chunk if row.get("token")]
			if not target_values:
				continue
			target_kwargs = (
				{"fids": target_values} if registration_kind == "fid" else {"tokens": target_values}
			)

			message = messaging.MulticastMessage(
				notification=(
					None
					if data_only
					else messaging.Notification(
						title=str(payload.get("title") or ""),
						body=str(payload.get("body") or ""),
					)
				),
				data=data_payload,
				**target_kwargs,
				android=android_config,
				apns=apns_config,
				webpush=webpush_config,
			)

			if short_event:
				try:
					allowed = _authorize_short_push(payload)
				except RetryableWorkError:
					if not (success_count or failure_count):
						raise
					# Do not retry already attempted provider chunks on a later
					# authorization outage. Return the observed partial outcome.
					allowed = False
				if not allowed:
					if not (success_count or failure_count):
						return _privacy_skipped()
					return {"status": "delivered" if success_count else "failed",
						"success_count": success_count, "failure_count": failure_count,
						"inactive_token_hashes": sorted(set(inactive_hashes)),
						"provider_responses": provider_responses, "retryable_failure_count": 0,
						"error": "short_authorization_denied"}

			response = messaging.send_each_for_multicast(message)
			success_count += int(response.success_count or 0)
			failure_count += int(response.failure_count or 0)

			chunk_errors: list[dict[str, Any]] = []
			provider_acceptance_ids: list[str] = []
			for idx, item in enumerate(response.responses):
				if item.success:
					message_id = str(getattr(item, "message_id", "") or "").strip()
					if message_id:
						provider_acceptance_ids.append(
							hashlib.sha256(message_id.encode("utf-8")).hexdigest()[:24]
						)
					continue

				token_meta = chunk[idx] if idx < len(chunk) else {}
				inactive = _is_inactive_token_error(item.exception)
				error_detail = _exception_detail(item.exception)
				retryable = (not inactive) and _is_retryable_provider_error(error_detail)
				if retryable:
					retryable_failure_count += 1
				error_detail["error_category"] = (
					"inactive_token" if inactive else "transient_provider_failure" if retryable else "provider_failure"
				)
				token_hash = str(token_meta.get("token_hash") or "").strip()

				if inactive and token_hash:
					inactive_hashes.append(token_hash)

				if not first_error:
					code = (
						error_detail.get("code")
						or error_detail.get("error_code")
						or error_detail.get("error_class")
					)
					first_error = (
						f"{error_detail.get('error_category')}:{code}"
						if code
						else str(error_detail.get("error_category"))
					)

				chunk_errors.append(
					{
						"token_hash": token_hash,
						"device_type": str(token_meta.get("device_type") or ""),
						"registration_kind": registration_kind,
						"inactive": inactive,
						**error_detail,
					}
				)

			provider_responses.append(
				{
					"chunk_index": chunk_index,
					"delivery_mode": delivery_mode,
					"registration_kind": registration_kind,
					"success_count": response.success_count,
					"failure_count": response.failure_count,
					"provider_acceptance_ids": provider_acceptance_ids[:500],
					"errors": chunk_errors,
				}
			)
			chunk_index += 1

	return {
		"status": "delivered" if success_count > 0 or failure_count == 0 else "failed",
		"success_count": success_count,
		"failure_count": failure_count,
		"inactive_token_hashes": sorted(set(inactive_hashes)),
		"provider_responses": provider_responses,
		"retryable_failure_count": retryable_failure_count,
		"error": first_error,
	}


def _perform_notification_work(payload: dict[str, Any]) -> dict[str, Any]:
	job_id = str(payload.get("job_id") or "").strip()
	callback_url = str(payload.get("callback_url") or "").strip()

	if not job_id:
		raise NotificationDeliveryError("job_id is required")

	try:
		result = _send_push(payload)
		if (
			result.get("status") == "failed"
			and int(result.get("success_count") or 0) == 0
			and int(result.get("retryable_failure_count") or 0) > 0
			and _rq_retries_left() > 0
		):
			raise RetryableWorkError("Notification provider temporarily unavailable")
		status_payload = {
			"job_id": job_id,
			"idempotency_key": payload.get("idempotency_key"),
			"dispatch_id": payload.get("dispatch_id"),
			"dispatch_generation": payload.get("dispatch_generation"),
			"dispatch_token": payload.get("dispatch_token"),
			"service_job_id": job_id,
			"delivery_identity": hashlib.sha256(
				str(payload.get("idempotency_key") or job_id).encode("utf-8")
			).hexdigest()[:32],
			"status": result["status"],
			"channel": payload.get("channel") or "push",
			"token_count": len(payload.get("tokens") or []),
			"success_count": result["success_count"],
			"failure_count": result["failure_count"],
			"inactive_token_hashes": result["inactive_token_hashes"],
			"provider_responses": result["provider_responses"],
			"error": result.get("error"),
		}
		return status_payload

	except Exception as exc:
		# Provider exception text can contain sensitive transport material. Log
		# only the exception class; durable lifecycle metrics retain the safe
		# error category used for retry/reconciliation.
		logger.error("Notification delivery job failed error_class=%s", exc.__class__.__name__)
		raise


def _notification_failure_payload(payload: dict[str, Any], error_category: str) -> dict[str, Any]:
	token_count = len(payload.get("tokens") or [])
	uncertain = error_category in {"WORK_TRANSPORT_TIMEOUT", "WORK_TRANSPORT_UNCERTAIN"}
	return {
		"job_id": payload.get("job_id"),
		"idempotency_key": payload.get("idempotency_key"),
		"dispatch_id": payload.get("dispatch_id"),
		"dispatch_generation": payload.get("dispatch_generation"),
		"dispatch_token": payload.get("dispatch_token"),
		"service_job_id": payload.get("job_id"),
		"status": "delivery_uncertain" if uncertain else "failed",
		"channel": payload.get("channel") or "push",
		"token_count": token_count,
		"success_count": 0,
		"failure_count": token_count,
		"inactive_token_hashes": [],
		"provider_responses": [],
		"error": "NOTIFICATION_PROVIDER_OUTCOME_UNCERTAIN" if uncertain else "NOTIFICATION_DELIVERY_FAILED",
	}


def process_notification_delivery_job(payload: dict[str, Any]) -> dict[str, Any]:
	settings = get_settings()
	return execute_work_job(
		redis=get_redis(),
		queue=get_queue(),
		service_type="notification_delivery",
		payload=payload,
		perform_work=_perform_notification_work,
		failure_payload=_notification_failure_payload,
		callback_worker_method="app.worker.deliver_callback_job",
		result_ttl_seconds=int(getattr(settings, "durable_result_ttl_seconds", 604800)),
		failure_ttl_seconds=int(getattr(settings, "failure_ttl_seconds", 604800)),
		work_lock_seconds=int(getattr(settings, "job_timeout_seconds", 600)) + 300,
		callback_timeout_seconds=int(getattr(settings, "callback_job_timeout_seconds", 120)),
		callback_max_attempts=int(getattr(settings, "callback_max_attempts", 8)),
	)


def deliver_callback_job(stable_id: str) -> dict[str, Any]:
	settings = get_settings()
	return deliver_callback(
		redis=get_redis(),
		service_type="notification_delivery",
		stable_id=stable_id,
		send_callback=_callback,
		result_ttl_seconds=int(getattr(settings, "durable_result_ttl_seconds", 604800)),
		callback_max_attempts=int(getattr(settings, "callback_max_attempts", 8)),
	)

