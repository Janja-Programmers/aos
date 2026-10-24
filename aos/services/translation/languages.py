"""Localization language preference and inference capability intersection."""
from __future__ import annotations

import frappe

from aos.services.localization.preferences import get_user_preference
from aos.services.localization.repository import language_by_value, list_enabled_languages
from aos.services.localization.service import get_default_preferences
from aos.api.shared.rate_limit import request_ip
from .contracts import TranslationError
from aos.integrations.ai.translation_client import TranslationClient, TranslationUnavailableError

# Model codes are private to inference; canonical public identifiers use BCP47 tags.
def canonical(code: str, *, for_target: bool = False) -> str:
    """Map existing Frappe locale rows to script-safe public translation IDs.

    Unsuffixed Chinese detection is intentionally script-unknown on the source
    side. In contrast, an existing zh preference explicitly means Simplified.
    """
    raw = str(code or "").strip().replace("_", "-").lower()
    if not raw:
        raise TranslationError("TRANSLATION_UNSUPPORTED_LANGUAGE", "Language not configured.")
    if raw == "zh":
        return "zh-Hans" if for_target else "zh"
    if raw in {"zh-hans", "zh-cn", "zh-sg"}:
        return "zh-Hans"
    if raw in {"zh-hant", "zh-tw"}:
        return "zh-Hant"
    if raw.startswith("zh-"):
        raise TranslationError("TRANSLATION_UNSUPPORTED_LANGUAGE", "Unsupported Chinese script preference.")
    normalized = raw.split("-", 1)[0]
    aliases = {"eng": "en", "swh": "sw", "fra": "fr", "arb": "ar", "som": "so",
               "amh": "am", "hau": "ha", "yor": "yo", "zul": "zu"}
    return aliases.get(normalized, normalized)


def _preferred_language(actor: str) -> str:
    pref = get_user_preference(actor) if actor != "Guest" else None
    if pref and pref.get("language"):
        return str(pref.language)
    defaults, error = get_default_preferences()
    if error or not defaults or not defaults.get("language"):
        raise TranslationError("TRANSLATION_UNSUPPORTED_LANGUAGE", "Language preference is unavailable.")
    return str(defaults["language"])


def resolve_target(*, actor: str, kind: str, override: str | None, capabilities: dict) -> str:
    if override and kind != "chat_message":
        raise TranslationError("TRANSLATION_INVALID_REQUEST", "Only Chat can override translation language.")
    raw = override or _preferred_language(actor)
    # Resolve public Chinese script codes through existing Localization rows.
    public_tag = str(raw or "").strip().replace("_", "-").lower()
    locale = {"zh-hans": "zh", "zh-hant": "zh-TW"}.get(public_tag, raw)
    row = language_by_value(locale)
    if not row or ("enabled" in row and not int(row.enabled or 0)):
        raise TranslationError("TRANSLATION_UNSUPPORTED_LANGUAGE", "Preferred language is not enabled.")
    tag = canonical(row.language_code or row.name, for_target=True)
    permitted = {str(item.get("code")) for item in capabilities.get("items", [])}
    if tag not in permitted:
        raise TranslationError("TRANSLATION_UNSUPPORTED_LANGUAGE", "Preferred language is not supported by translation.")
    return tag


def provider_capabilities() -> dict:
    key = "aos:translation:capabilities:v1"
    try:
        cached = frappe.cache().get_value(key)
        if isinstance(cached, dict) and cached.get("model_build") and isinstance(cached.get("items"), list):
            return cached
    except Exception:
        pass
    try:
        remote = TranslationClient().list_languages()
    except TranslationUnavailableError as exc:
        raise TranslationError("TRANSLATION_UNAVAILABLE", "Translation provider unavailable.", 503) from exc
    if not remote.get("model_build") or not isinstance(remote.get("items"), list):
        raise TranslationError("TRANSLATION_UNAVAILABLE", "Provider capabilities are incomplete.", 503)
    try:
        frappe.cache().set_value(key, remote, expires_in_sec=30)
    except Exception:
        pass
    return remote


def capabilities() -> dict:
    remote = provider_capabilities()
    supported = {str(item.get("code")) for item in remote.get("items", [])}
    items = []
    for row in list_enabled_languages():
        try:
            tag = canonical(row.language_code or row.name, for_target=True)
        except TranslationError:
            continue
        if tag in supported and tag not in {item["code"] for item in items}:
            items.append({"code": tag, "label": str(row.language_name or row.name)})
    return {"items": items, "model_build": remote.get("model_build")}
