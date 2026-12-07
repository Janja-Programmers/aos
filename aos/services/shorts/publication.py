"""Opt-in post-publication moderation. Existing outbox owns durable dispatch."""
from __future__ import annotations

import frappe
from frappe.utils import now_datetime

from .policy import technically_ready


def background_publication_enabled() -> bool:
    # Never interpret a string such as "false" or "0" as enabled.
    return frappe.conf.get("aos_shorts_background_moderation") is True


def alert_review(short, *, outcome: str) -> None:
    """Durable staff inbox alert, under the caller's Short row lock.

    Only the built-in Administrator receives this initial staff alert. Other
    reviewers can use the permission-protected Short list filtered by status.
    The Short and moderation job retain the evidence; no content in the alert.
    """
    subject = f"Short moderation {outcome} (generation {int(short.moderation_generation or 0)})"
    filters = {"for_user": "Administrator", "document_type": "AOS Short", "document_name": short.name, "subject": subject}
    if not frappe.db.exists("Notification Log", filters):
        frappe.get_doc({"doctype": "Notification Log", **filters, "type": "Alert"}).insert(ignore_permissions=True)


def announce_publication(short, *, first_publication: bool) -> None:
    """Privacy-aware notification producers; fan-out is durable when enabled."""
    from .mentions import notify_published_mentions
    from aos.services.notifications.service import NotificationService
    from aos.services.search_ranking_service import enqueue_short_search_index

    enqueue_short_search_index(short.name, source="short_published")
    notify_published_mentions(short)
    if first_publication:
        NotificationService.notify_short_approved(user=short.owner, short_id=short.name)
        NotificationService.notify_new_short(actor=short.owner, short_id=short.name)
        from .engagement_notifications import notify_reuse_publication

        notify_reuse_publication(short)


def begin_moderation(short, *, source: str, already_published: bool = False) -> None:
    """Called under the submit/processing callback's transaction and row lock.

    The persistent moderation job and outbox are created before commit. A
    database failure rolls back the transition; remote analysis is not awaited.
    """
    from aos.services.moderation_service import enqueue_short_moderation

    if not technically_ready(short):
        raise ValueError("Short is not technically ready")
    background = already_published or background_publication_enabled()
    first_publication = not bool(short.posted_on)
    short.lifecycle_status = "Published" if background else "Pending Review"
    short.moderation_status = "Background Pending" if background else "Pending"
    short.moderation_generation = int(short.moderation_generation or 0) + 1
    short.moderation_reason = None
    short.moderation_decided_by = None
    short.moderation_decided_at = None
    short.automated_moderation_result = None
    if background:
        short.posted_on = short.posted_on or now_datetime()
    short.save(ignore_permissions=True)
    job = enqueue_short_moderation(short.name, source=source, was_visible=already_published)
    if background and job is None:
        short.moderation_status = "Error"
        short.moderation_reason = "Moderation dispatch unavailable."
        short.save(ignore_permissions=True)
        alert_review(short, outcome="error")
    if background:
        announce_publication(short, first_publication=first_publication)


def announce_processing_failure(short_id: str, *, generation: int) -> None:
    """Only the current terminal publication failure may notify the creator."""
    from aos.services.notifications.service import NotificationService

    try:
        short = frappe.db.get_value(
            "AOS Short", short_id, ["owner", "lifecycle_status", "processing_status", "processing_generation"],
            as_dict=True,
        )
        if (short and short.lifecycle_status == "Failed" and short.processing_status == "Failed"
                and int(short.processing_generation or 0) == int(generation)):
            NotificationService.notify_short_processing_failed(
                user=short.owner, short_id=short_id, generation=int(generation),
            )
    except Exception:
        frappe.log_error(frappe.get_traceback(), "Short processing failure notification failed")
