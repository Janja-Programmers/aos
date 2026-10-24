"""Public application operations for AOS content translation.

Never accepts source text; authorization is rechecked on cache read, status
poll and worker completion. Inference runs only after the request commits.
"""
from __future__ import annotations

from typing import Any

import frappe

from aos.api.shared.rate_limit import rate_limit, rate_limit_key, request_ip
from aos.api.shared.responses import fail, ok
from aos.integrations.ai.translation_client import TranslationClient, TranslationUnavailableError
from .content_registry import resolve
from .contracts import ContentRef, TranslationError, cache_identity, short_text_needs_source_confirmation
from . import repository
from .languages import canonical, resolve_target, provider_capabilities

ALLOWED_SINGLE = frozenset({"content_type", "content_id", "field", "target_language", "source_language", "access_context"})
MAX_BATCH = 20


def _actor():
    return str(getattr(getattr(frappe, "session", None), "user", "Guest") or "Guest")


def _fail(exc: TranslationError):
    return fail(exc.message, error=exc.code, http_status=exc.status)


def _rate(actor: str, *, cost: int = 1):
    key = rate_limit_key("translation", actor if actor != "Guest" else request_ip())
    # Account for the cost of every batch item without allowing unlimited cheap hits.
    for _ in range(cost):
        blocked = rate_limit(key, 60, 60 if actor != "Guest" else 15, "Too many translation requests.")
        if blocked:
            raise TranslationError("RATE_LIMITED", "Too many translation requests.", 429)


def _validate(payload: dict) -> ContentRef:
    if set(payload) - ALLOWED_SINGLE:
        raise TranslationError("TRANSLATION_INVALID_REQUEST", "Unknown translation parameter.")
    if any(not isinstance(payload.get(k), str) for k in ("content_type", "content_id", "field")):
        raise TranslationError("TRANSLATION_INVALID_REQUEST", "Invalid content reference.")
    kind = str(payload["content_type"]).strip()
    field = str(payload["field"]).strip()
    content_id = str(payload["content_id"]).strip()
    return ContentRef(kind, content_id, field)


def _context(ref: ContentRef, actor: str, payload: dict):
    context = payload.get("access_context")
    if context is not None:
        if ref.kind != "chat_message" or not isinstance(context, dict) or set(context) != {"lock_token"}:
            raise TranslationError("TRANSLATION_INVALID_REQUEST", "Invalid access context.")
    if ref.kind == "chat_message":
        from aos.services.chat.lock import authorize_locked_conversation
        message = frappe.db.get_value("AOS Message", ref.content_id, ["conversation"], as_dict=True)
        if not message or actor == "Guest":
            raise TranslationError("TRANSLATION_NOT_FOUND", "Content not found.", 404)
        try:
            authorize_locked_conversation(user=actor, conversation_id=message.conversation,
                                          lock_token=(context or {}).get("lock_token"))
        except Exception as exc:
            raise TranslationError("TRANSLATION_NOT_FOUND", "Content not found.", 404) from exc


def _result(row, *, cached=False):
    return {"translation_id": row.name, "content_type": row.content_type, "content_id": row.content_id,
            "field": row.field_key, "status": row.status, "source_language": row.source_language,
            "target_language": row.target_language, "source_hash": row.source_hash,
            "translated_text": row.translated_text if row.status == "READY" else None,
            "translated": row.status == "READY", "cached": cached and row.status == "READY",
            "model_build": row.model_build}


def _translate_one(payload: dict, *, actor: str, count_rate=True):
    ref = _validate(payload)
    if count_rate:
        _rate(actor)
    _context(ref, actor, payload)
    source = resolve(ref, actor=actor)
    client = TranslationClient()
    capabilities = provider_capabilities()
    target = resolve_target(actor=actor, kind=ref.kind, override=payload.get("target_language"), capabilities=capabilities)
    explicit = payload.get("source_language")
    if explicit is not None and (ref.kind not in {"chat_message", "short_comment"} or not isinstance(explicit, str) or not explicit.strip()):
        raise TranslationError("TRANSLATION_INVALID_REQUEST", "Source override is supported only in Chat and Short comments.")
    # Source detection may be confidently wrong for short greetings and
    # two-word phrases. Only Chat and Short comments can recover through an
    # explicit source-language choice. Never guess a language from the target.
    if not explicit and short_text_needs_source_confirmation(source):
        raise TranslationError(
            "TRANSLATION_SOURCE_UNCERTAIN", "Select the source language for this short message."
        )
    if explicit:
        src = canonical(explicit)
        if src not in {item.get("code") for item in capabilities.get("items", [])}:
            raise TranslationError("TRANSLATION_UNSUPPORTED_LANGUAGE", "Source language is unsupported.")
    else:
        lid_key = "aos:translation:source-language:v1:" + source.source_hash + ":" + str(capabilities["model_build"])
        try:
            detection = frappe.cache().get_value(lid_key)
        except Exception:
            detection = None
        if not isinstance(detection, dict) or not isinstance(detection.get("uncertain"), bool):
            try:
                detection = client.detect_language(text=source.text)
            except TranslationUnavailableError as exc:
                raise TranslationError("TRANSLATION_UNAVAILABLE", "Language detection is unavailable.", 503) from exc
            if detection.get("language") and not detection.get("uncertain"):
                try:
                    frappe.cache().set_value(lid_key, detection, expires_in_sec=3600)
                except Exception:
                    pass
        if detection.get("uncertain"):
            raise TranslationError("TRANSLATION_SOURCE_UNCERTAIN", "Source language could not be identified.")
        src = canonical(detection.get("language"))
        if src not in {item.get("code") for item in capabilities.get("items", [])}:
            raise TranslationError("TRANSLATION_UNSUPPORTED_LANGUAGE", "Detected source language is unsupported.")
    if src == target:
        return {"content_type": ref.kind, "content_id": ref.content_id, "field": ref.field,
                "status": "ORIGINAL", "source_language": src, "target_language": target,
                "translated": False, "translated_text": None, "cached": False, "source_hash": source.source_hash}
    build = str(capabilities.get("model_build") or "").strip()
    if not build:
        raise TranslationError("TRANSLATION_UNAVAILABLE", "Translation build is not configured.", 503)
    key = cache_identity(source, src=src, target=target, build=build)
    row = repository.get(key)
    if row is not None and row.status == "FAILED":
        from datetime import timedelta
        from frappe.utils import get_datetime, now_datetime
        if get_datetime(row.modified) + timedelta(minutes=2) > now_datetime():
            raise TranslationError("TRANSLATION_UNAVAILABLE", "Translation is unavailable. Retry shortly.", 503)
        frappe.delete_doc(repository.DOCTYPE, row.name, ignore_permissions=True, force=True)
        row = None
    if row is not None:
        _context(ref, actor, payload)
        latest = resolve(ref, actor=actor)
        if latest.source_hash != source.source_hash:
            raise TranslationError("TRANSLATION_STALE", "Content changed. Retry translation.", 409)
        return _result(row, cached=True)
    row, created = repository.claim(key, source=source, src=src, target=target, build=build)
    if created:
        # enqueue_after_commit ensures inference never observes an uncommitted row.
        try:
            frappe.enqueue("aos.services.translation.worker.translate_pending", queue="long",
                           enqueue_after_commit=True, job_id="translation:" + key[:32],
                           cache_key=key, actor=actor)
        except Exception as exc:
            frappe.db.set_value(repository.DOCTYPE, row.name, {"status": "FAILED", "error_class": "TRANSLATION_UNAVAILABLE"})
            raise TranslationError("TRANSLATION_UNAVAILABLE", "Translation queue is unavailable.", 503) from exc
    _context(ref, actor, payload)
    latest = resolve(ref, actor=actor)
    if latest.source_hash != source.source_hash:
        raise TranslationError("TRANSLATION_STALE", "Content changed. Retry translation.", 409)
    return _result(row)


def translate_content_impl(**payload):
    actor = _actor()
    try:
        data = _translate_one(payload, actor=actor)
        response = ok("Translation requested.", data=data)
        if data["status"] == "PENDING":
            frappe.local.response["http_status_code"] = 202
        return response
    except TranslationError as exc:
        return _fail(exc)


def translate_batch_impl(**payload):
    if set(payload) != {"items"} or not isinstance(payload["items"], list) or not 1 <= len(payload["items"]) <= MAX_BATCH:
        return _fail(TranslationError("TRANSLATION_INVALID_REQUEST", "Invalid translation batch."))
    actor = _actor()
    try:
        _rate(actor, cost=len(payload["items"]))
    except TranslationError as exc:
        return _fail(exc)
    results = []
    aggregate_chars = 0
    for item in payload["items"]:
        if not isinstance(item, dict):
            results.append({"status": "FAILED", "error": "TRANSLATION_INVALID_REQUEST"})
            continue
        try:
            ref = _validate(item)
            _context(ref, actor, item)
            authorized = resolve(ref, actor=actor)
            aggregate_chars += len(authorized.text)
            if aggregate_chars > 20000:
                raise TranslationError("TRANSLATION_CONTENT_TOO_LONG", "Batch text budget exceeded.")
            results.append(_translate_one(item, actor=actor, count_rate=False))
        except TranslationError as exc:
            # No sensitive source text or cache identifiers in per-item errors.
            results.append({"status": "FAILED", "error": exc.code})
    response = ok("Translation batch processed.", data={"items": results})
    if any(item.get("status") == "PENDING" for item in results):
        frappe.local.response["http_status_code"] = 202
    return response


def get_translation_status_impl(**payload):
    if set(payload) - {"translation_id", "access_context"} or not isinstance(payload.get("translation_id"), str):
        return _fail(TranslationError("TRANSLATION_INVALID_REQUEST", "Invalid translation ID."))
    actor = _actor()
    try:
        _rate(actor)
        name = payload["translation_id"].strip()
        if not name.startswith("TRN-") or len(name) > 80:
            raise TranslationError("TRANSLATION_INVALID_REQUEST", "Invalid translation ID.")
        row = frappe.db.get_value(repository.DOCTYPE, name, repository.FIELDS, as_dict=True)
        if not row:
            raise TranslationError("TRANSLATION_NOT_FOUND", "Content not found.", 404)
        ref = ContentRef(row.content_type, row.content_id, row.field_key)
        _context(ref, actor, payload)
        source = resolve(ref, actor=actor)
        if source.source_hash != row.source_hash:
            raise TranslationError("TRANSLATION_STALE", "Content has changed.", 409)
        return ok("Translation status fetched.", data=_result(row, cached=True))
    except TranslationError as exc:
        return _fail(exc)


def get_translation_languages_impl(**payload):
    if payload:
        return _fail(TranslationError("TRANSLATION_INVALID_REQUEST", "Unexpected parameters."))
    try:
        from .languages import capabilities
        return ok("Translation languages fetched.", data=capabilities())
    except TranslationError as exc:
        return _fail(exc)
