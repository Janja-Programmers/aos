"""Ads publication and generation-fenced moderation using the shared job service."""
from __future__ import annotations

import json

import frappe
from frappe.utils import now_datetime

from .errors import AdsConflictError
from .indexing import enqueue_discovery_refresh
from .lifecycle import validate_status_transition
from .mutations import apply_transition, lock_ad

PENDING = frozenset({"Pending", "Background Pending"})
RESTRICTED = frozenset({"Quarantined", "Rejected"})
REVIEWABLE = frozenset({"Reviewing", "Active", "Sold", "Expired"})


def background_enabled() -> bool:
    return frappe.conf.get("aos_ads_background_moderation") is True


def prepare_moderation(doc, *, background: bool, content_changed: bool = True) -> None:
    """Called only by a trusted mutation before save, under the aggregate lock."""
    doc.flags.aos_moderation_write = True
    doc.moderation_generation = int(doc.moderation_generation or 0) + 1
    doc.moderation_revision = max(1, int(doc.moderation_revision or 0) + int(content_changed))
    doc.moderation_status = "Background Pending" if background else "Pending"
    doc.moderation_reason = None
    doc.review_source = None
    doc.review_result = None
    doc.reviewed_by = None
    doc.reviewed_on = None


def alert_review(doc, *, outcome: str) -> None:
    filters = {
        "for_user": "Administrator", "document_type": "AOS Ad", "document_name": doc.name,
        "subject": f"Ad moderation {outcome} (generation {int(doc.moderation_generation or 0)})",
    }
    if not frappe.db.exists("Notification Log", filters):
        frappe.get_doc({"doctype": "Notification Log", **filters, "type": "Alert"}).insert(ignore_permissions=True)


def record_decision(doc, *, source: str, decision: str, reason: str, reviewer=None, job=None) -> None:
    frappe.get_doc({
        "doctype": "AOS Ad Moderation Decision", "ad": doc.name,
        "revision": int(doc.moderation_revision or 0), "generation": int(doc.moderation_generation or 0),
        "decision": decision, "decision_source": source, "reason": reason,
        "decided_by": reviewer, "decided_at": now_datetime(),
        "moderation_job": job.name if job else None,
        "lifecycle_status": doc.status,
    }).insert(ignore_permissions=True)


def dispatch_unavailable(doc) -> None:
    doc.flags.aos_moderation_write = True
    doc.moderation_status = "Error"
    doc.moderation_reason = "Moderation dispatch unavailable."
    doc.save(ignore_permissions=True)
    record_decision(doc, source="Automated", decision="Error", reason=doc.moderation_reason)
    alert_review(doc, outcome="error")


def matches_job(doc, job) -> bool:
    """Old jobs can only decide the unchanged pre-publication record."""
    try:
        context = json.loads(job.context_json or "{}")
        if not isinstance(context, dict):
            return False
        generation = int(doc.moderation_generation or 0)
        if generation == 0 and "moderation_generation" not in context:
            return doc.status == "Reviewing" and str(job.content_version or "") == str(doc.modified or "")
        return (generation > 0 and int(context.get("moderation_generation") or 0) == generation
                and int(context.get("revision") or 0) == int(doc.moderation_revision or 0)
                and str(job.content_version or "") == f"{int(doc.moderation_revision or 0)}:{generation}")
    except (TypeError, ValueError):
        return False


def _current_target(job):
    lock_ad(job.target_name)
    if not frappe.db.exists("AOS Ad", job.target_name):
        return None
    doc = frappe.get_doc("AOS Ad", job.target_name)
    if doc.status not in REVIEWABLE or not matches_job(doc, job):
        return None
    if int(doc.moderation_generation or 0) and doc.moderation_status not in PENDING:
        return None
    return doc


def apply_result(job, decision: str, reason: str) -> None:
    """Never re-activate sold/expired content or override human enforcement."""
    doc = _current_target(job)
    if doc is None:
        return
    background = doc.moderation_status == "Background Pending"
    old_status = doc.status
    doc.flags.aos_moderation_write = True
    if decision == "allow":
        doc.moderation_status = "Approved"
        doc.moderation_reason = None
        doc.decline_reason = None
        if old_status == "Reviewing":
            apply_transition(doc, validate_status_transition(old_status, "Active", action="moderation_allow"))
    elif decision == "reject" and background:
        # The shared policy only emits reject for high-confidence violations.
        # This is temporary containment, not a final human rejection.
        doc.moderation_status = "Quarantined"
        doc.moderation_reason = reason
        if old_status == "Active":
            apply_transition(doc, validate_status_transition(old_status, "Reviewing", action="moderation_review"))
    elif decision == "reject":
        doc.moderation_status = "Rejected"
        doc.moderation_reason = reason
        if old_status in {"Reviewing", "Active"}:
            apply_transition(doc, validate_status_transition(old_status, "Declined", action="moderation_reject"))
            doc.decline_reason = reason
    else:
        doc.moderation_status = "Flagged"
        doc.moderation_reason = reason
        if old_status == "Reviewing":
            doc.decline_reason = reason
    doc.review_source = "Automatic"
    doc.review_result = {"Approved": "Approved", "Rejected": "Rejected"}.get(doc.moderation_status, "Needs Review")
    doc.reviewed_by = None
    doc.reviewed_on = now_datetime()
    doc.save(ignore_permissions=True)
    record_decision(doc, source="Automated", decision=doc.moderation_status, reason=reason, job=job)
    if doc.moderation_status in {"Flagged", "Quarantined"}:
        alert_review(doc, outcome=doc.moderation_status.lower())
    if old_status != doc.status:
        enqueue_discovery_refresh(doc.name, status=doc.status, source="ad_moderation_result")
        from aos.services.moderation_service import _notify_ad_approved, _notify_ad_rejected
        owner = frappe.db.get_value("AOS Seller", doc.seller, "user")
        if owner and doc.status == "Active":
            _notify_ad_approved(user=owner, ad=doc)
        elif owner and doc.status == "Declined":
            _notify_ad_rejected(user=owner, ad=doc)


def apply_failure(job) -> None:
    doc = _current_target(job)
    if doc is None:
        return
    doc.flags.aos_moderation_write = True
    doc.moderation_status = "Error"
    doc.moderation_reason = "Moderation service could not complete review."
    doc.save(ignore_permissions=True)
    record_decision(doc, source="Automated", decision="Error", reason=doc.moderation_reason, job=job)
    alert_review(doc, outcome="error")


def assert_can_activate(doc) -> None:
    if doc.moderation_status in RESTRICTED or doc.moderation_status == "Pending":
        raise AdsConflictError("This ad requires moderation before it can be made available.")
