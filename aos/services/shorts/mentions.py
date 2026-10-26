"""Publish-time mention delivery; no notifications from unapproved drafts."""
from __future__ import annotations

import frappe

from aos.services.accounts.identity import resolve_account_reference
from aos.services.notifications.service import NotificationService
from .policy import can_view


def notify_published_mentions(short) -> None:
    """Deliver only to mentioned viewers entitled to view the published Short.

    The mention row name is a stable notification dedupe identity. Reapproval
    of unchanged content does not produce duplicate notifications. Re-mention
    after removing a mention creates a new identity.
    """
    if str(short.lifecycle_status) != "Published" or str(short.moderation_status) != "Approved":
        return
    rows = frappe.get_all(
        "AOS Short Mention", filters={"short": short.name, "source_type": "caption"},
        fields=["name", "mentioned_account"],
    )
    for row in rows:
        target = resolve_account_reference(str(row.mentioned_account))
        if not target or target == short.owner or not can_view(short, viewer=target):
            continue
        try:
            NotificationService.notify_short_mention(
                user=target, actor=short.owner, short_id=short.name,
                source_type="caption", event_identity=str(row.name),
            )
        except Exception:
            frappe.log_error(frappe.get_traceback(), f"Short publish mention notification failed: {short.name}")
