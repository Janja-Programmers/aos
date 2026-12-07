"""Bounded recovery of exhausted Video Processing dispatches.

The shared outbox remains the owner of uncertain/accepted work and callbacks.
This task handles the gap where a dead-lettered dispatch leaves an active
Video Processing Job (and potentially a Short) stranded. It never creates a
new downstream identity or pretends a callback was received.
"""
from __future__ import annotations

from typing import Any

import frappe
from frappe.utils import add_to_date, now_datetime

from aos.services.storage.base import StorageNotFoundError
from aos.services.transactional_outbox import query_companion_job_status

JOB = "AOS Video Processing Job"
OUTBOX = "AOS Transactional Outbox"
SHORT = "AOS Short"
RECOVERY_REASON = "video_rejection_recovery"
TERMINAL_OUTCOME = "video_dispatch_terminalized"
# Historical dispatches stored a generic HTTP rejection. Reuse the *same* stable
# work identity, and require a current signed absence observation plus no local
# acceptance/uncertainty evidence. Do not infer absence from queue length.
REJECTED_ERRORS = {"DOWNSTREAM_HTTP_REJECTED", "RQ_ENQUEUE_FAILED"}
ACTIVE_JOB_STATES = {"Queued", "Processing"}


def _number(value: Any) -> int:
    return int(value or 0)


def _candidate(job: Any, outbox: Any) -> bool:
    return (
        outbox.service_type == "video_processing"
        and outbox.job_doctype == JOB
        and outbox.job_name == job.name
        and outbox.aggregate_doctype == SHORT
        and outbox.aggregate_name == job.short
        and outbox.status == "Dead Letter"
        and job.status in ACTIVE_JOB_STATES
        and not outbox.claim_token
        and not outbox.lease_expires_at
        and _number(outbox.attempt_count) >= max(1, _number(outbox.max_attempts))
    )


def _never_accepted(job: Any, outbox: Any) -> bool:
    return (
        outbox.last_error in REJECTED_ERRORS
        and job.last_error_code in (None, "", "DOWNSTREAM_HTTP_REJECTED")
        and _number(job.attempt_count) == 0
        and not job.service_job_id
        and not job.callback_received_at
        and not outbox.callback_received_at
        and not outbox.last_callback_at
        and not outbox.published_at
        and not outbox.current_dispatch_token
        and not outbox.terminal_result_digest
        and all(
            _number(outbox.get(field)) == 0
            for field in (
                "dispatch_generation", "completed_dispatch_generation",
                "companion_authoritative_generation", "dispatch_uncertain_count",
                "redispatch_accepted_count", "duplicate_active_dispatch_count",
                "callback_replay_count", "callback_timeout_count",
            )
        )
    )


def _absent(state: dict[str, Any]) -> bool:
    return (
        state.get("state") == "absent"
        and state.get("work_state") == "absent"
        and state.get("callback_state") == "not_ready"
        and _number(state.get("dispatch_generation")) == 0
        and not state.get("terminal_result_type")
        and not state.get("result_digest")
    )


def _fingerprint(job: Any, outbox: Any) -> tuple:
    # Some outbox transitions use SQL without updating modified. Compare the
    # actual correlation/lease/budget fields as well as Document timestamps.
    fields = (
        "status", "modified", "attempt_count", "max_attempts", "last_error",
        "claim_token", "lease_expires_at", "next_attempt_at", "published_at",
        "dispatch_generation", "current_dispatch_token", "proposed_dispatch_generation",
        "proposed_dispatch_token", "callback_received_at", "last_callback_at",
        "companion_authoritative_generation", "dispatch_uncertain_count",
        "redispatch_accepted_count", "duplicate_active_dispatch_count",
        "completed_dispatch_generation", "callback_replay_count", "callback_timeout_count",
        "terminal_result_digest", "reconciliation_attempt_count", "active_dispatch_reason",
        "pending_dispatch_reason", "last_reconciliation_outcome", "idempotency_key",
        "aggregate_name", "job_name",
    )
    return (
        tuple(job.get(field) for field in (
            "name", "modified", "status", "short", "operation", "generation",
            "idempotency_key", "raw_video_media", "source_short", "active_key",
            "attempt_count", "service_job_id", "last_error_code", "callback_received_at",
        )),
        tuple(outbox.get(field) for field in fields),
    )


def _current_short(job: Any, short: Any) -> bool:
    if not short or short.lifecycle_status == "Deleted":
        return False
    if job.operation == "Download":
        return (
            short.lifecycle_status == "Published" and short.processing_status == "Ready"
            and short.playback_media == job.raw_video_media
        )
    return (
        short.lifecycle_status == "Processing"
        and short.processing_status in {"Queued", "Processing", "Retry Waiting"}
        and _number(short.processing_generation) == _number(job.generation)
        and short.raw_video_media == job.raw_video_media
        and (short.source_short or "") == (job.source_short or "")
    )


def _source_preflight(job: Any) -> bool:
    """Check every actual worker input, without printing object keys or URLs."""
    from aos.services.media.media_service import MediaService
    from aos.services.video_processing_service import VideoProcessingError, build_video_job_payload

    try:
        if job.operation in {"Side By Side", "Segment"}:
            source = frappe.db.get_value(SHORT, job.source_short, ["lifecycle_status", "processing_status"], as_dict=True)
            if not source or source.lifecycle_status != "Published" or source.processing_status != "Ready":
                return False
        payload = build_video_job_payload(job)
        storage = MediaService().storage
        for field in ("raw_video", "sound", "source_video"):
            item = payload.get(field)
            if item is None:
                continue
            stat = storage.stat_object(item["bucket"], item["object_key"])
            if stat.size <= 0 or int(stat.size) != int(item["size_bytes"]):
                return False
        return True
    except (StorageNotFoundError, VideoProcessingError):
        return False


def _manual_review(job: Any, outbox: Any, short: Any, now: Any, reason: str) -> str:
    # Unlike Dead Letter, Manual Review remains eligible for a valid late
    # callback. Preserve both authoritative and proposed correlation tokens.
    frappe.db.set_value(OUTBOX, outbox.name, {
        "status": "Manual Review", "manual_review_reason": reason,
        "last_reconciliation_outcome": reason, "last_reconciliation_at": now,
        "next_attempt_at": None,
    })
    if job.operation != "Download" and _current_short(job, short):
        frappe.db.set_value(SHORT, short.name, "processing_error", "VIDEO_RECOVERY_REQUIRES_REVIEW")
    return "manual_review"


def _defer(job: Any, outbox: Any, short: Any, now: Any) -> str:
    count = _number(outbox.reconciliation_attempt_count) + 1
    if count >= max(1, _number(outbox.reconciliation_max_attempts) or 10):
        frappe.db.set_value(OUTBOX, outbox.name, "reconciliation_attempt_count", count)
        return _manual_review(job, outbox, short, now, "VIDEO_RECOVERY_OBSERVATION_EXHAUSTED")
    frappe.db.set_value(OUTBOX, outbox.name, {
        "reconciliation_attempt_count": count,
        "last_reconciliation_at": now,
        "last_reconciliation_outcome": "video_recovery_observation_unavailable",
        "next_attempt_at": add_to_date(now, seconds=min(900, 60 * 2 ** min(count - 1, 4))),
    })
    return "deferred"


def _finish(job: Any, outbox: Any, short: Any, now: Any, *, error: str, cancelled: bool = False) -> str:
    status = "Cancelled" if cancelled else "Failed"
    # SQL-backed set_value avoids validating stale/deleted source Link fields.
    frappe.db.set_value(JOB, job.name, {
        "status": status, "active_key": None, "next_retry_at": None,
        "lease_owner": None, "lease_expires_at": None, "completed_at": now,
        "last_error_code": error, "last_error": error,
    })
    frappe.db.set_value(OUTBOX, outbox.name, {
        "last_reconciliation_at": now, "last_reconciliation_outcome": TERMINAL_OUTCOME,
        "next_attempt_at": None,
    })
    if not cancelled and job.operation != "Download" and _current_short(job, short):
        frappe.db.set_value(SHORT, short.name, {
            "lifecycle_status": "Failed", "processing_status": "Failed",
            "processing_error": error,
        })
        from aos.services.shorts.publication import announce_processing_failure
        announce_processing_failure(short.name, generation=_number(job.generation))
    return "cancelled" if cancelled else "failed"


def reconcile_abandoned_video_job(outbox_name: str) -> str:
    """One observation + fenced transition; caller owns transaction/rollback.

    No locks are acquired until after remote status and storage checks. The
    subsequent locking reads must still match the observed identity and state.
    """
    outbox = frappe.get_doc(OUTBOX, outbox_name)
    if not frappe.db.exists(JOB, outbox.job_name):
        return "skipped"
    job = frappe.get_doc(JOB, outbox.job_name)
    if not _candidate(job, outbox):
        return "skipped"
    before = _fingerprint(job, outbox)
    known_rejection = _never_accepted(job, outbox)
    state = None
    source_ready = None
    replay_used = (
        RECOVERY_REASON in (outbox.active_dispatch_reason, outbox.pending_dispatch_reason)
        or outbox.last_reconciliation_outcome == "video_rejection_replay_scheduled"
    )
    if known_rejection:
        try:
            state = query_companion_job_status(outbox)
            if _absent(state) and not replay_used:
                if frappe.db.exists(SHORT, job.short):
                    short = frappe.get_doc(SHORT, job.short)
                    if _current_short(job, short):
                        source_ready = _source_preflight(job)
        except Exception:
            # A failed observation is not evidence of absence or lost source.
            state = None

    # Same lock order as the callback path: job -> outbox -> Short. Any DB
    # contention is handled by the isolated scheduler transaction boundary.
    job = frappe.get_doc(JOB, job.name, for_update=True)
    outbox = frappe.get_doc(OUTBOX, outbox.name, for_update=True)
    if not _candidate(job, outbox) or before != _fingerprint(job, outbox):
        return "skipped"
    now = now_datetime()
    if outbox.next_attempt_at and outbox.next_attempt_at > now:
        return "skipped"
    short = None
    if frappe.db.exists(SHORT, job.short):
        short = frappe.get_doc(SHORT, job.short, for_update=True)
    if not known_rejection:
        return _manual_review(job, outbox, short, now, "VIDEO_DISPATCH_ACCEPTANCE_UNCERTAIN")
    if state is None:
        return _defer(job, outbox, short, now)
    if not _absent(state):
        return _manual_review(job, outbox, short, now, "VIDEO_COMPANION_WORK_NOT_ABSENT")

    if not _current_short(job, short):
        return _finish(job, outbox, short, now, error="VIDEO_SOURCE_SUPERSEDED", cancelled=True)
    if job.operation == "Download" and frappe.db.sql(
        """SELECT name FROM `tabAOS Video Processing Job`
             WHERE short=%s AND operation='Download' AND generation>%s
             LIMIT 1 FOR UPDATE""",
        (job.short, job.generation),
    ):
        return _finish(job, outbox, short, now, error="VIDEO_SOURCE_SUPERSEDED", cancelled=True)
    if replay_used:
        return _finish(job, outbox, short, now, error="VIDEO_DISPATCH_EXHAUSTED")
    if source_ready is False:
        return _finish(job, outbox, short, now, error="VIDEO_SOURCE_UNAVAILABLE")
    if source_ready is not True:
        return _defer(job, outbox, short, now)

    # A single additional dispatch for the original job, not a new generation
    # or a new work ID. Leave original attempts and error evidence intact.
    # The publisher assigns the next claim and correlation token normally.
    frappe.db.set_value(OUTBOX, outbox.name, {
        "status": "Queued", "pending_dispatch_reason": RECOVERY_REASON,
        "max_attempts": _number(outbox.attempt_count) + 1,
        "next_attempt_at": now, "completed_at": None,
        "last_reconciliation_at": now,
        "last_reconciliation_outcome": "video_rejection_replay_scheduled",
    })
    return "requeued"


def abandoned_video_candidates(*, limit: int = 5) -> list[str]:
    """Indexed, bounded scan; backoff prevents unavailable jobs starving others."""
    rows = frappe.db.sql(
        """SELECT o.name FROM `tabAOS Transactional Outbox` o
             JOIN `tabAOS Video Processing Job` j ON j.name=o.job_name
            WHERE o.service_type='video_processing' AND o.job_doctype=%s
              AND o.aggregate_doctype='AOS Short' AND o.aggregate_name=j.short
              AND o.status='Dead Letter' AND o.claim_token IS NULL
              AND o.lease_expires_at IS NULL
              AND o.attempt_count>=o.max_attempts
              AND j.status IN ('Queued','Processing')
              AND (o.next_attempt_at IS NULL OR o.next_attempt_at<=%s)
            ORDER BY o.creation, o.name LIMIT %s""",
        (JOB, now_datetime(), max(1, min(int(limit), 10))),
        as_dict=True,
    )
    return [row.name for row in rows]
