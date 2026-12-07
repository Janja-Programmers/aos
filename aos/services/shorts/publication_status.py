"""Owner-only, read-only publication status. No media URLs or dispatch identities."""
from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import frappe

STAGES = frozenset({"validating", "downloading", "composing", "classifying", "mixing_audio", "encoding_playback", "encoding_hls", "uploading", "generating_assets", "finalizing"})


def safe_progress(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, dict) or not isinstance(raw.get("stage"), str) or raw["stage"] not in STAGES:
        return None
    try:
        stamp = datetime.fromisoformat(raw["observed_at"])
        age = (datetime.now(UTC) - stamp).total_seconds()
        if not 0 <= age <= 120:
            return None
    except (KeyError, TypeError, ValueError, OverflowError):
        return None
    result: dict[str, Any] = {"stage": raw["stage"], "observed_at": stamp.isoformat(timespec="seconds")}
    frames, total = raw.get("frames"), raw.get("total_frames")
    if raw["stage"] == "composing" and age <= 30 and type(frames) is int and type(total) is int and 0 <= frames <= total <= 108000 and total > 0:
        result.update(frames=frames, total_frames=total)
    return result


def publication_status(short: Any, *, viewer: str) -> dict[str, Any]:
    from .errors import ShortsNotFoundError

    if not viewer or viewer == "Guest" or str(short.owner) != viewer:
        raise ShortsNotFoundError()
    lifecycle, processing = str(short.lifecycle_status), str(short.processing_status)
    result: dict[str, Any] = {
        "id": short.name,
        "lifecycle_status": lifecycle,
        "processing_status": processing,
        "moderation_status": "Pending" if short.moderation_status in {"Background Pending", "Flagged", "Error"} else str(short.moderation_status),
        "stage": "status_only",
        "progress": None,
    }
    if lifecycle != "Processing":
        return result
    if processing == "Ready":
        result["stage"] = "finalizing"
        return result
    if processing == "Retry Waiting":
        result["stage"] = "retry_waiting"
        return result
    if processing not in {"Queued", "Processing"}:
        return result
    # Match the Short's CURRENT publication generation, never Download jobs.
    jobs = frappe.db.sql(
        """SELECT o.name, o.status, o.dispatch_generation
           FROM `tabAOS Video Processing Job` j
           JOIN `tabAOS Transactional Outbox` o ON o.job_name=j.name
             AND o.job_doctype='AOS Video Processing Job' AND o.service_type='video_processing'
           WHERE j.short=%s AND j.generation=%s AND j.operation IN ('Process','Side By Side','Segment')
             AND j.status IN ('Queued','Processing','Retry Waiting')
           LIMIT 2""", (short.name, int(short.processing_generation or 0)), as_dict=True,
    )
    if len(jobs) != 1:
        result["stage"] = "status_unavailable"
        return result
    row = jobs[0]
    if row.status in {"Dead Letter", "Manual Review", "Dispatch Uncertain", "Reconciliation Pending"}:
        result["stage"] = "recovery_pending"
        return result
    if row.status in {"Queued", "Failed"}:
        result["stage"] = "queued"
        return result
    if row.status != "Published":
        result["stage"] = "status_unavailable"
        return result
    from aos.services.transactional_outbox import query_companion_job_status

    try:
        outbox = frappe.get_doc("AOS Transactional Outbox", row.name)
        status = query_companion_job_status(outbox, include_progress=True)
        if status["dispatch_generation"] != int(row.dispatch_generation or 0):
            result["stage"] = "status_unavailable"
        elif status["state"] == "queued":
            result["stage"] = "queued"
        elif status["state"] == "started":
            progress = safe_progress(status.get("progress"))
            result["stage"] = progress["stage"] if progress else "processing"
            result["progress"] = progress
        elif status["state"] in {"callback_pending", "callback_complete"}:
            result["stage"] = "finalizing"
        else:
            result["stage"] = "status_unavailable"
    except Exception:
        # Read-only status failure cannot cancel, retry or finalize a publication.
        result["stage"] = "status_unavailable"
    return result
