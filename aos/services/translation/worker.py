"""Background inference: no user request locks or raw content in queued job args."""
from __future__ import annotations

import frappe

from aos.integrations.ai.translation_client import TranslationClient, TranslationServiceError
from . import repository
from .content_registry import resolve
from .contracts import ContentRef, TranslationError


def translate_pending(*, cache_key: str, actor: str) -> None:
    row = repository.get(cache_key)
    if not row or row.status != "PENDING":
        return
    ref = ContentRef(row.content_type, row.content_id, row.field_key)
    try:
        # Access check excludes lock token: the worker has no viewer session secret.
        # The initiating request and every status read enforce the Chat lock token.
        source = resolve(ref, actor=actor)
        if source.source_hash != row.source_hash:
            raise TranslationError("TRANSLATION_STALE", "Content changed.", 409)
        translated = TranslationClient().translate_text(
            text=source.text, source_language=row.source_language, target_language=row.target_language)
        if not translated.get("translated_content") or translated.get("model_build") != row.model_build:
            raise TranslationError("TRANSLATION_UNAVAILABLE", "Provider response mismatch.", 503)
        # Validate again after slow inference: edits/moderation/removal revoke results.
        latest = resolve(ref, actor=actor)
        if latest.source_hash != source.source_hash:
            raise TranslationError("TRANSLATION_STALE", "Content changed.", 409)
        frappe.db.sql("""UPDATE `tabAOS Content Translation` SET status='READY', translated_text=%s,
            error_class=NULL, modified=NOW() WHERE name=%s AND cache_key=%s AND status='PENDING'
            AND source_hash=%s""", (translated["translated_content"], row.name, cache_key, row.source_hash))
    except (TranslationServiceError, TranslationError):
        # Sanitized class only. Never save user text or upstream exception detail.
        frappe.db.sql("""UPDATE `tabAOS Content Translation` SET status='FAILED',
            error_class='TRANSLATION_UNAVAILABLE', modified=NOW() WHERE name=%s AND status='PENDING'""", (row.name,))
        # Stale sources should not be retained as failed records.
        if not frappe.db.exists("AOS Content Translation", row.name):
            return
    frappe.db.commit()
