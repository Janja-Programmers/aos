"""Authorized manual Ads review actions.

Moderation remains a separate feature. This module only provides the human
review boundary required by the Ads lifecycle and records the actual reviewer.
"""
from __future__ import annotations

import frappe

from aos.services.notifications.service import NotificationService
from aos.utils.doctype_permissions import has_doctype_permission

from .authorization import seller_user
from .concurrency import assert_version
from .errors import AdsNotFoundError, AdsPermissionError, AdsValidationError, AdsConflictError
from .indexing import enqueue_discovery_refresh
from .lifecycle import validate_status_transition
from .mutations import apply_transition, lock_ad
from .validation import normalize_text
from .publication import matches_job, prepare_moderation, record_decision, dispatch_unavailable
from aos.services.marketplace_discovery.ids import resolve_ad_name


def review_ad(*, public_id: str, decision: str, reason: str, version: str, reviewer: str, expected_job=None):
    reviewer = str(reviewer or "").strip()
    if reviewer in {"", "Guest"} or not has_doctype_permission(user=reviewer, doctype="AOS Ad", ptype="write"):
        raise AdsPermissionError("Manual review is not allowed.", code="REVIEW_NOT_ALLOWED")

    clean_decision = normalize_text(decision, field="decision", max_length=20, required=True).lower()
    if clean_decision not in {"approve", "reject", "retry"}:
        raise AdsValidationError("Invalid review decision.", code="INVALID_AD_INPUT")
    clean_reason = normalize_text(reason, field="reason", max_length=1000, multiline=True)
    if clean_decision == "reject" and not clean_reason:
        raise AdsValidationError("A rejection reason is required.", code="INVALID_AD_INPUT")

    ad_name = resolve_ad_name(public_id)
    lock_ad(ad_name)
    if not frappe.db.exists("AOS Ad", ad_name):
        raise AdsNotFoundError("Ad not found.")
    doc = frappe.get_doc("AOS Ad", ad_name)
    assert_version(doc, version)

    if not has_doctype_permission(user=reviewer, doctype="AOS Ad", ptype="write", doc=doc):
        raise AdsPermissionError("Manual review is not allowed.", code="REVIEW_NOT_ALLOWED")
    if expected_job is not None and (not matches_job(doc, expected_job) or doc.moderation_status not in {"Flagged", "Quarantined", "Error"}):
        raise AdsConflictError("Moderation case is no longer current. Review the Ad directly.")
    old_status = doc.status
    if clean_decision == "retry":
        if old_status not in {"Active", "Reviewing", "Sold", "Expired"} or doc.moderation_status not in {"Flagged", "Error"}:
            raise AdsConflictError("This Ad is not eligible for moderation retry.")
        # Inactive listings retain their commercial state. Quarantine requires
        # a human decision or a corrected submission, not a retry bypass.
        if old_status in {"Sold", "Expired"}:
            raise AdsConflictError("Review inactive Ads directly.")
        from aos.services.moderation_service import enqueue_ad_moderation
        prepare_moderation(doc, background=old_status == "Active", content_changed=False)
        doc.save(ignore_permissions=True)
        job = enqueue_ad_moderation(doc.name, source="ad_manual_retry")
        record_decision(doc, source="Manual", decision=doc.moderation_status, reason=clean_reason or "Manual retry", reviewer=reviewer, job=job)
        if job is None:
            dispatch_unavailable(doc)
        return doc

    action = "manual_review_allow" if clean_decision == "approve" else "manual_review_reject"
    target = "Active" if clean_decision == "approve" else "Declined"
    if old_status not in {"Sold", "Expired"}:
        if old_status == "Active" and clean_decision == "approve" and doc.moderation_status not in {"Background Pending", "Flagged", "Error"}:
            raise AdsConflictError("This Ad is not awaiting review.")
        transition = validate_status_transition(old_status, target, action=action)
        apply_transition(doc, transition)
    elif doc.moderation_status not in {"Background Pending", "Flagged", "Error", "Quarantined", "Rejected"}:
        raise AdsConflictError("This Ad is not awaiting review.")
    doc.flags.aos_moderation_write = True
    doc.flags.aos_reviewed_by = reviewer
    doc.moderation_generation = int(doc.moderation_generation or 0) + 1
    doc.moderation_revision = max(1, int(doc.moderation_revision or 0))
    doc.moderation_status = "Approved" if clean_decision == "approve" else "Rejected"
    doc.moderation_reason = None if clean_decision == "approve" else clean_reason
    doc.decline_reason = None if clean_decision == "approve" else clean_reason
    from frappe.utils import now_datetime
    doc.review_source = "Manual"
    doc.review_result = doc.moderation_status
    doc.reviewed_by = reviewer
    doc.reviewed_on = now_datetime()
    doc.save(ignore_permissions=True)
    record_decision(doc, source="Manual", decision=doc.moderation_status, reason=clean_reason, reviewer=reviewer, job=expected_job)

    owner = seller_user(doc.seller)
    if owner:
        if clean_decision == "approve" and old_status != doc.status and doc.status == "Active":
            NotificationService.notify_ad_approved(user=owner, ad_id=doc.public_id, title=doc.title)
        elif clean_decision == "reject":
            NotificationService.notify_ad_rejected(user=owner, ad_id=doc.public_id, title=doc.title, reason=doc.decline_reason)
    enqueue_discovery_refresh(doc.name, status=doc.status, source=f"ad_{action}")
    return doc
