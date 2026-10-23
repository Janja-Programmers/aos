"""Closed content registry: never accept an arbitrary DocType, field or raw text."""
from __future__ import annotations

from typing import Callable

import frappe

from aos.api.shared.blocking import is_blocked_between
from .contracts import AuthorizedContent, ContentRef, TranslationError, canonical_text

FIELDS: dict[str, frozenset[str]] = {
    "ad": frozenset({"title", "description"}),
    "review": frozenset({"title", "comment"}),
    "short": frozenset({"caption"}),
    "short_comment": frozenset({"comment"}),
    "live_stream": frozenset({"title"}),
    "live_message": frozenset({"content"}),
    "chat_message": frozenset({"content"}),
    "profile": frozenset({"bio"}),
    "ad_attribute_value": frozenset({"value_text"}),
}


def _row(doctype: str, name_or_filter, fields: list[str]):
    return frappe.db.get_value(doctype, name_or_filter, fields, as_dict=True)


def _not_found():
    raise TranslationError("TRANSLATION_NOT_FOUND", "Content not found.", 404)


def _ad(public_id: str, actor: str):
    from aos.services.ads.visibility import require_public_ad_for_viewer
    try:
        return require_public_ad_for_viewer(public_id=public_id, viewer=actor)
    except Exception as exc:
        # Public Ad visibility is the domain-owned boundary; never expose its details.
        from aos.services.ads.errors import AdsNotFoundError
        if isinstance(exc, AdsNotFoundError):
            _not_found()
        raise


def _resolve_ad(ref: ContentRef, actor: str):
    public = _ad(ref.content_id, actor)
    return _row("AOS Ad", public.name, [ref.field])


def _resolve_review(ref: ContentRef, actor: str):
    from aos.services.reviews.service import ReviewService
    from aos.services.reviews.errors import ReviewNotFoundError
    try:
        ReviewService().get(payload={"review_id": ref.content_id}, viewer=actor)
    except ReviewNotFoundError:
        _not_found()
    return _row("AOS Review", {"public_id": ref.content_id}, [ref.field])


def _short(short_id: str, actor: str):
    from aos.services.shorts.policy import filter_viewable_rows
    row = _row("AOS Short", short_id, ["name", "owner", "lifecycle_status", "moderation_status",
                                             "processing_status", "audience", "caption"])
    if not row or not filter_viewable_rows([dict(row)], viewer=actor, limit=1):
        _not_found()
    return row


def _resolve_short(ref: ContentRef, actor: str):
    return _short(ref.content_id, actor)


def _resolve_short_comment(ref: ContentRef, actor: str):
    row = _row("AOS Short Comment", ref.content_id, ["short", "status", "parent_comment", "root_comment", "comment"])
    if not row or row.status != "active":
        _not_found()
    _short(row.short, actor)
    for ancestor_id in {row.parent_comment, row.root_comment} - {None, "", ref.content_id}:
        ancestor = _row("AOS Short Comment", ancestor_id, ["status", "short"])
        if ancestor is None:
            _not_found()
        if ancestor.status != "active" or ancestor.short != row.short:
            _not_found()
    return row


def _live(stream_id: str, actor: str):
    from aos.services.live.policy import LivePolicy
    row = _row("AOS Live Stream", stream_id, ["name", "host_user", "status", "is_active", "title"])
    if not row or not int(row.is_active or 0):
        _not_found()
    try:
        LivePolicy().require_view_access(host_user=row.host_user, viewer=None if actor == "Guest" else actor)
    except Exception:
        _not_found()
    return row


def _resolve_live_stream(ref: ContentRef, actor: str):
    return _live(ref.content_id, actor)


def _resolve_live_message(ref: ContentRef, actor: str):
    row = _row("AOS Live Message", ref.content_id, ["live_stream", "user", "status", "message_kind",
                                                       "visible_to_host", "visible_to_viewers", "target_user", "content"])
    if not row or row.status != "active" or row.message_kind != "comment" or row.target_user:
        _not_found()
    stream = _live(row.live_stream, actor)
    if actor == stream.host_user:
        if not int(row.visible_to_host or 0):
            _not_found()
    elif not int(row.visible_to_viewers or 0):
        _not_found()
    return row


def _resolve_chat(ref: ContentRef, actor: str):
    from aos.services.chat.membership import require_active_membership
    if actor == "Guest":
        _not_found()
    msg = _row("AOS Message", ref.content_id, ["name", "conversation", "sender", "content", "message_type", "deleted_for_everyone", "creation"])
    if not msg or int(msg.deleted_for_everyone or 0) or msg.message_type not in {"text", "media", "ad", "short", "live", "location"}:
        _not_found()
    try:
        _, member = require_active_membership(msg.conversation, actor)
    except Exception:
        _not_found()
    if msg.creation < member.visible_from or (member.cleared_before and msg.creation <= member.cleared_before):
        _not_found()
    if frappe.db.get_value("AOS Message User State", {"message": msg.name, "user": actor}, "hidden_at"):
        _not_found()
    return msg


def _resolve_profile(ref: ContentRef, actor: str):
    row = _row("AOS Profile", ref.content_id, ["user", "bio", "account_status"])
    if not row or str(row.account_status or "Active") != "Active":
        _not_found()
    if not int(frappe.db.get_value("User", row.user, "enabled") or 0):
        _not_found()
    if actor != "Guest" and actor != row.user and is_blocked_between(actor, row.user):
        _not_found()
    return row


def _resolve_ad_attribute(ref: ContentRef, actor: str):
    # Attributes belong to a child row; only free-text (not select/identifier) qualifies.
    row = _row("AOS Ad Attribute Value", ref.content_id, ["parent", "parenttype", "attribute_type", "value_text"])
    if not row or row.parenttype != "AOS Ad" or str(row.attribute_type or "").lower() not in {"text", "textarea", "small text", "long text"}:
        _not_found()
    ad_id = frappe.db.get_value("AOS Ad", row.parent, "public_id")
    _ad(ad_id, actor)
    return row


RESOLVERS: dict[str, Callable] = {
    "ad": _resolve_ad, "review": _resolve_review, "short": _resolve_short,
    "short_comment": _resolve_short_comment, "live_stream": _resolve_live_stream,
    "live_message": _resolve_live_message, "chat_message": _resolve_chat,
    "profile": _resolve_profile, "ad_attribute_value": _resolve_ad_attribute,
}


def resolve(ref: ContentRef, *, actor: str) -> AuthorizedContent:
    if ref.field not in FIELDS.get(ref.kind, frozenset()):
        raise TranslationError("TRANSLATION_INVALID_REQUEST", "Unsupported content type or field.")
    row = RESOLVERS[ref.kind](ref, actor)
    if not row:
        _not_found()
    value = row.get(ref.field)
    try:
        text = canonical_text(value)
    except TranslationError as exc:
        if exc.code == "TRANSLATION_INVALID_REQUEST":
            _not_found()
        raise
    return AuthorizedContent(ref, text, "LIVE_EPHEMERAL" if ref.kind.startswith("live_") else ("PRIVATE_CHAT" if ref.kind == "chat_message" else "PUBLIC_DURABLE"))
