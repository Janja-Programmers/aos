"""Read-only Shorts notification authorization, including older reply payloads.

Owner preview permission is deliberately not publication permission. Keep this
policy independent of the notification producer and of the current session.
"""
from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

import frappe

from aos.api.shared.blocking import is_blocked_between
from aos.services.accounts.identity import public_account_id_for_user
from aos.services.shorts.constants import REUSE_SEGMENT, REUSE_SIDE_BY_SIDE
from aos.services.shorts.identity import COMMENT_ID_RE, SHORT_ID_RE
from aos.services.shorts.policy import can_view, creator_is_available, distribution_eligible
from aos.services.social.repository import SocialRepository
from aos.services.social.serializers import relationship_map

SHORT_ENGAGEMENT_NOTIFICATION_TYPES = frozenset({"short_comment_like", "short_repost", "short_duet", "short_stitch"})

SHORT_CONTENT_NOTIFICATION_TYPES = SHORT_ENGAGEMENT_NOTIFICATION_TYPES | frozenset(
    {"new_short", "short_like", "short_comment", "short_mention", "comment_reply"}
)


SHORT_OWNER_NOTIFICATION_TYPES = frozenset(
    {"short_approved", "short_processing_failed", "short_moderation_action"}
)
SHORT_NOTIFICATION_TYPES = SHORT_CONTENT_NOTIFICATION_TYPES | SHORT_OWNER_NOTIFICATION_TYPES


def engagement_notifications_enabled() -> bool:
    """Opt-in only after clients accept the expanded event contracts."""
    return frappe.conf.get("aos_shorts_engagement_notifications") is True


def lifecycle_notifications_enabled() -> bool:
    """Strict opt-in until all client notification schemas accept these types."""
    return frappe.conf.get("aos_shorts_lifecycle_notifications") is True


def _owner_suppression_reason(*, user: str, actor: str | None, notification_type: str, payload: Any) -> str | None:
    if not lifecycle_notifications_enabled():
        return "short_lifecycle_notifications_disabled"
    if actor or not user or user == "Guest" or not isinstance(payload, Mapping):
        return "short_owner_notification_invalid"
    short_id = str(payload.get("short_id") or "")
    if not SHORT_ID_RE.fullmatch(short_id):
        return "short_notification_invalid"
    short = frappe.db.get_value(
        "AOS Short", short_id,
        ["owner", "lifecycle_status", "moderation_status", "processing_status",
         "processing_generation", "moderation_generation"], as_dict=True,
    )
    if not short or short.owner != user or short.lifecycle_status == "Deleted":
        return "short_owner_unavailable"
    if notification_type == "short_approved":
        allowed = distribution_eligible(short)
    elif notification_type == "short_processing_failed":
        allowed = (short.lifecycle_status == "Failed" and short.processing_status == "Failed"
                   and str(short.processing_generation or 0) == str(payload.get("processing_generation")))
    else:
        action = payload.get("action")
        allowed = str(short.moderation_generation or 0) == str(payload.get("moderation_generation")) and (
            (action == "restore" and distribution_eligible(short))
            or (action == "hide" and short.lifecycle_status == "Hidden" and short.moderation_status == "Hidden")
            or (action == "reject" and short.lifecycle_status in {"Hidden", "Rejected"} and short.moderation_status == "Rejected")
        )
    return None if allowed else "short_lifecycle_superseded"


def suppression_reason(*, user: str, actor: str | None, notification_type: str, payload: Any) -> str | None:
    """Fail closed on unknown content, stale permissions or lookup failures."""
    try:
        if isinstance(payload, str):
            payload = json.loads(payload)
        if notification_type in SHORT_OWNER_NOTIFICATION_TYPES:
            return _owner_suppression_reason(user=user, actor=actor, notification_type=notification_type, payload=payload)
        if not isinstance(payload, Mapping) or not actor or not user or user == actor:
            return "short_notification_invalid"
        if notification_type in SHORT_ENGAGEMENT_NOTIFICATION_TYPES and not engagement_notifications_enabled():
            return "short_engagement_notifications_disabled"
        short_id = str(payload.get("short_id") or "")
        comment_id = str(payload.get("comment_id") or "")
        if notification_type in {"comment_reply", "short_comment_like"} or comment_id or payload.get("source_type") in {"comment", "reply"}:
            if not COMMENT_ID_RE.fullmatch(comment_id):
                return "short_comment_unavailable"
            from aos.services.shorts.comment_reactions import authorized_comment

            comment = authorized_comment(comment_id, user)
            authorized_comment(comment_id, actor)
            if short_id and short_id != comment.short:
                return "short_comment_mismatch"
            short_id = str(comment.short)
            if notification_type in {"comment_reply", "short_comment_like"} and comment.user != user:
                return "short_comment_recipient_mismatch"
            if notification_type == "short_comment" and (comment.user != actor or comment.parent_comment):
                return "short_comment_actor_mismatch"
            if notification_type == "short_comment_like" and not frappe.db.exists(
                "AOS Short Comment Like", {"comment": comment_id, "user": actor}
            ):
                return "short_comment_like_removed"
            if notification_type == "comment_reply" and payload.get("reply_id"):
                reply_id = str(payload["reply_id"])
                if not COMMENT_ID_RE.fullmatch(reply_id):
                    return "short_reply_unavailable"
                reply = authorized_comment(reply_id, user)
                authorized_comment(reply_id, actor)
                if reply.short != comment.short or reply.parent_comment != comment_id or reply.user != actor:
                    return "short_reply_mismatch"
            if notification_type == "short_mention":
                if not engagement_notifications_enabled():
                    return "short_engagement_notifications_disabled"
                source_type = "reply" if comment.parent_comment else "comment"
                account_id = public_account_id_for_user(user)
                if not account_id or comment.user != actor or payload.get("source_type") != source_type or not frappe.db.exists(
                    "AOS Short Mention", {"short": short_id, "comment": comment_id, "mentioned_by": actor,
                                          "mentioned_account": account_id, "source_type": source_type}
                ):
                    return "short_mention_unavailable"
        if not SHORT_ID_RE.fullmatch(short_id):
            return "short_notification_invalid"
        short = frappe.db.get_value(
            "AOS Short", short_id,
            ["name", "owner", "lifecycle_status", "moderation_status", "processing_status", "audience", "source_short", "reuse_type"],
            as_dict=True,
        )
        if not short or not distribution_eligible(short):
            return "short_unavailable"
        owner = str(short.owner or "")
        if not creator_is_available(owner):
            return "short_creator_unavailable"
        if str(short.audience or "") not in {"everyone", "followers", "friends", "only_me"}:
            return "short_audience_unavailable"
        # Owner-preview access cannot bypass notification-specific lifecycle
        # checks. Explicitly enforce blocks for both participants as well.
        for viewer in {user, actor} - {owner}:
            if is_blocked_between(viewer, owner) or not can_view(short, viewer=viewer):
                return "short_audience_denied"
        if notification_type in {"new_short", "short_mention"} and not comment_id and actor != owner:
            return "short_actor_mismatch"
        if notification_type in {"short_like", "short_comment", "short_repost"} and user != owner:
            return "short_recipient_mismatch"
        if notification_type == "short_like" and not frappe.db.exists(
            "AOS Short Like", {"short": short_id, "user": actor}
        ):
            return "short_like_removed"
        if notification_type == "short_repost" and not frappe.db.exists(
            "AOS Short Repost", {"short": short_id, "user": actor}
        ):
            return "short_repost_removed"
        if notification_type in {"short_duet", "short_stitch"}:
            source_id = str(payload.get("source_short_id") or "")
            expected = REUSE_SIDE_BY_SIDE if notification_type == "short_duet" else REUSE_SEGMENT
            if (not SHORT_ID_RE.fullmatch(source_id) or source_id == short_id or short.owner != actor
                    or short.source_short != source_id or short.reuse_type != expected):
                return "short_reuse_mismatch"
            source = frappe.db.get_value(
                "AOS Short", source_id,
                ["name", "owner", "lifecycle_status", "moderation_status", "processing_status", "audience"], as_dict=True,
            )
            if not source or source.owner != user or not distribution_eligible(source) or not creator_is_available(user):
                return "short_reuse_source_unavailable"
            if not can_view(source, viewer=actor) or is_blocked_between(actor, user):
                return "short_reuse_source_denied"
        if notification_type == "new_short":
            relation = relationship_map(repository=SocialRepository(), viewer=user, targets=[owner]).get(owner) or {}
            if not relation.get("is_following") or relation.get("is_blocked"):
                return "short_follower_unavailable"
        return None
    except Exception:
        return "short_authorization_unavailable"
