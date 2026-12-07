"""Durable, bounded publication fan-out. No request-flow commits.

The checkpoint and notification intents commit together. The scheduled worker
is deliberately internal; the existing per-recipient delivery outbox owns push.
"""
from __future__ import annotations

import frappe
from frappe.utils import now_datetime

from aos.api.shared.db import is_duplicate_entry_error
from aos.services.accounts.identity import public_account_id_for_user
from aos.services.shorts.policy import creator_is_available, distribution_eligible
from aos.services.social.repository import SocialRepository
from aos.utils.doctype_permissions import has_doctype_permission

DOCTYPE = "AOS Short Notification Fanout"
BATCH_SIZE = 50
MAX_BATCHES = 20
MAX_ATTEMPTS = 8
RUN_BUDGET_SECONDS = 35
AUDIENCES = frozenset({"everyone", "followers", "friends"})


def durable_fanout_enabled() -> bool:
    return frappe.conf.get("aos_shorts_durable_fanout") is True


def _eligible(short, actor: str) -> bool:
    return bool(short and short.owner == actor and short.audience in AUDIENCES and distribution_eligible(short))


def _short(short_id: str):
    return frappe.db.get_value(
        "AOS Short", short_id,
        ["owner", "audience", "lifecycle_status", "moderation_status", "processing_status", "posted_on"],
        as_dict=True,
    )


def enqueue_publication_fanout(*, actor: str, short_id: str):
    """Called in the publication transaction; one checkpoint per Short."""
    short = _short(short_id)
    if not _eligible(short, actor):
        return None
    if not short.posted_on:
        raise ValueError("Published Short has no publication timestamp")
    if frappe.db.exists(DOCTYPE, short_id):
        return short_id
    savepoint = "short_fanout_insert"
    frappe.db.savepoint(savepoint)
    try:
        doc = frappe.get_doc({
            "doctype": DOCTYPE, "short_id": short_id, "creator": actor,
            "status": "Queued", "through_creation": short.posted_on,
            "next_run_at": now_datetime(),
        })
        doc.insert(ignore_permissions=True)
    except Exception as exc:
        if not is_duplicate_entry_error(exc):
            raise
        frappe.db.rollback(save_point=savepoint)
        if not frappe.db.exists(DOCTYPE, short_id):
            raise
    return short_id


def _finish(job, status: str) -> None:
    frappe.db.set_value(DOCTYPE, job.name, {
        "status": status, "completed_at": now_datetime(), "last_error": None,
    })


def _process_locked(job) -> str:
    from aos.services.notifications.service import NotificationService

    short = _short(job.short_id)
    if not _eligible(short, job.creator) or not creator_is_available(job.creator):
        _finish(job, "Cancelled")
        return "cancelled"
    rows = SocialRepository().list_active_followers_for_event_page(
        target=job.creator, limit=BATCH_SIZE,
        after_creation=str(job.cursor_creation) if job.cursor_creation else None,
        after_name=job.cursor_name or None,
        through_creation=str(job.through_creation),
    )
    if not rows:
        _finish(job, "Completed")
        return "completed"
    actor_id = public_account_id_for_user(job.creator)
    if not actor_id:
        raise RuntimeError("Publication actor identity unavailable")
    actor_name = NotificationService._display_name(job.creator)
    accepted = 0
    for row in rows:
        doc = NotificationService.notify(
            user=row["user"], type="new_short", title="New Short 🎬",
            body=f"{actor_name} posted a new short", actor=job.creator,
            payload={"short_id": job.short_id, "actor": actor_id}, event="aos_new_short",
            dedupe_key=f"short:new:{job.short_id}:{row['user']}", strict=True,
        )
        accepted += int(doc is not None)
    complete = len(rows) < BATCH_SIZE
    now = now_datetime()
    frappe.db.set_value(DOCTYPE, job.name, {
        "cursor_creation": rows[-1]["creation"], "cursor_name": rows[-1]["name"],
        "scanned_count": int(job.scanned_count or 0) + len(rows),
        "accepted_count": int(job.accepted_count or 0) + accepted,
        "suppressed_count": int(job.suppressed_count or 0) + len(rows) - accepted,
        "status": "Completed" if complete else "Queued", "next_run_at": now,
        "completed_at": now if complete else None, "attempt_count": 0, "last_error": None,
    })
    return "completed" if complete else "advanced"


def retry_failed_fanout(short_id: str) -> None:
    """Internal operator recovery; not whitelisted; caller owns commit."""
    user = frappe.session.user
    if not has_doctype_permission(user=user, doctype=DOCTYPE, ptype="read"):
        raise frappe.PermissionError("Fan-out recovery is not allowed.")
    job = frappe.get_doc(DOCTYPE, short_id, for_update=True)
    if not has_doctype_permission(user=user, doctype=DOCTYPE, ptype="read", doc=job) or not has_doctype_permission(
        user=user, doctype="AOS Short", ptype="write", docname=job.short_id,
    ):
        raise frappe.PermissionError("Fan-out recovery is not allowed.")
    if job.status != "Failed":
        raise ValueError("Only failed fan-out can be retried")
    frappe.db.set_value(DOCTYPE, job.name, {
        "status": "Queued", "attempt_count": 0, "next_run_at": now_datetime(),
        "last_error": None, "completed_at": None,
    })
