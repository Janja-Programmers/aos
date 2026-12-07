"""Social notification intents within Shorts domain transactions."""
from __future__ import annotations

import frappe

from aos.services.accounts.identity import resolve_account_reference
from aos.services.notifications.service import NotificationService
from aos.services.shorts.constants import REUSE_SEGMENT, REUSE_SIDE_BY_SIDE
from aos.services.shorts.notification_policy import engagement_notifications_enabled


def notify_comment_mentions(comment, accounts: list[str]) -> None:
    if not accounts or not engagement_notifications_enabled():
        return
    source_type = "reply" if comment.parent_comment else "comment"
    for account in accounts:
        try:
            target = resolve_account_reference(account)
            if target and target != comment.user:
                NotificationService.notify_short_mention(
                    user=target, actor=comment.user, short_id=comment.short,
                    comment_id=comment.name, source_type=source_type, event_identity=comment.name,
                )
        except Exception:
            frappe.log_error(frappe.get_traceback(), "Short comment mention notification failed")


def notify_reuse_publication(short) -> None:
    if not engagement_notifications_enabled():
        return
    if short.reuse_type not in {REUSE_SIDE_BY_SIDE, REUSE_SEGMENT} or not short.source_short:
        return
    try:
        owner = frappe.db.get_value("AOS Short", short.source_short, "owner")
        if owner and owner != short.owner:
            NotificationService.notify_short_reuse(
                user=owner, actor=short.owner, short_id=short.name,
                source_short_id=short.source_short, reuse_type=short.reuse_type,
            )
    except Exception:
        frappe.log_error(frappe.get_traceback(), "Short reuse notification failed")
