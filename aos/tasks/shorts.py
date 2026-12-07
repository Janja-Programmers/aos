from __future__ import annotations

import frappe
from frappe.utils import add_to_date, now_datetime

from aos.services.analytics_service import AnalyticsService
from aos.services.ranking_service import RankingService
from aos.services.video_processing_service import recover_video_processing_jobs


def aggregate_short_metrics():
    """Bounded ledger replay; SQL transaction controls checkpoint durability."""
    totals = {"events_reconciled": 0, "days_rebuilt": 0}
    for _ in range(4):
        batch = AnalyticsService.reconcile_pending_events(limit=2000)
        for key in totals:
            totals[key] += batch[key]
        if batch["events_reconciled"] < 2000:
            break
    return totals


def update_single_short_ranking(short_id: str):
    if frappe.db.exists("AOS Short", short_id):
        RankingService.update_short_score(short_id)


def update_short_ranking():
    RankingService.update_batch(limit=1000)


def recover_video_processing(*, limit: int = 100) -> dict[str, int]:
    return {"activated_retries": recover_video_processing_jobs(limit=max(1, min(int(limit), 500)))}


def reconcile_abandoned_video_processing(*, limit: int = 5) -> dict[str, int]:
    """Scheduled-only bounded recovery, with isolated transactions per job."""
    from aos.services.video_job_reconciliation import (
        abandoned_video_candidates, reconcile_abandoned_video_job,
    )

    results = {key: 0 for key in ("requeued", "failed", "cancelled", "manual_review", "deferred", "skipped", "errors")}
    for name in abandoned_video_candidates(limit=limit):
        try:
            outcome = reconcile_abandoned_video_job(name)
            frappe.db.commit()
            results[outcome] += 1
        except Exception:
            frappe.db.rollback()
            results["errors"] += 1
            frappe.log_error("Bounded video dispatch reconciliation failed", f"Video recovery: {name}")
            frappe.db.commit()
    from aos.services.video_monitoring import record_reconciliation_run

    record_reconciliation_run(results)
    return results


def maintain_short_integrity(*, limit: int = 500) -> dict[str, int]:
    """Bounded reconciliation for current Shorts state; no request-flow commits."""
    limit = max(1, min(int(limit), 2000))
    result = { "orphan_processing_failed": 0, "cancelled_deleted_jobs": 0, "reconciled": 0}
    cutoff = add_to_date(now_datetime(), hours=-2)

    stale = frappe.db.sql(
        """SELECT s.name, s.processing_generation FROM `tabAOS Short` s
             WHERE s.lifecycle_status='Processing'
               AND s.processing_status IN ('Queued','Processing','Retry Waiting')
               AND s.modified<%s
               AND NOT EXISTS (
                    SELECT 1 FROM `tabAOS Video Processing Job` j
                     WHERE j.short=s.name AND j.status IN ('Queued','Processing','Retry Waiting')
               )
             ORDER BY s.modified ASC LIMIT %s""",
        (cutoff, limit), as_dict=True,
    )
    for row in stale:
        # Recheck under the same Short lock used by submit/callback paths.
        try:
            short = frappe.get_doc("AOS Short", row.name, for_update=True)
        except frappe.DoesNotExistError:
            continue
        if (short.lifecycle_status != "Processing"
                or short.processing_status not in {"Queued", "Processing", "Retry Waiting"}
                or int(short.processing_generation or 0) != int(row.processing_generation or 0)
                or short.modified >= cutoff
                or frappe.db.exists("AOS Video Processing Job", {"short": row.name,
                    "status": ["in", ["Queued", "Processing", "Retry Waiting"]]})):
            continue
        frappe.db.set_value(
            "AOS Short", row.name,
            {"lifecycle_status": "Failed", "processing_status": "Failed", "processing_error": "PROCESSING_JOB_MISSING"},
            update_modified=True,
        )
        from aos.services.shorts.publication import announce_processing_failure
        announce_processing_failure(row.name, generation=int(row.processing_generation or 0))
        result["orphan_processing_failed"] += 1

    deleted_jobs = frappe.db.sql(
        """SELECT j.name,j.short FROM `tabAOS Video Processing Job` j
             INNER JOIN `tabAOS Short` s ON s.name=j.short
             WHERE s.lifecycle_status='Deleted' AND j.status IN ('Queued','Processing','Retry Waiting')
             ORDER BY j.modified ASC LIMIT %s""",
        (limit,), as_dict=True,
    )
    for row in deleted_jobs:
        frappe.db.set_value(
            "AOS Video Processing Job", row.name,
            {"status": "Cancelled", "active_key": None, "lease_owner": None, "lease_expires_at": None, "completed_at": now_datetime()},
            update_modified=False,
        )
        result["cancelled_deleted_jobs"] += 1

    rows = frappe.get_all(
        "AOS Short", filters={"lifecycle_status": ["!=", "Deleted"]}, fields=["name"],
        order_by="last_engagement_at desc, modified desc", limit=limit,
    )
    for row in rows:
        try:
            AnalyticsService.refresh_short_totals(row.name)
            result["reconciled"] += 1
        except Exception:
            frappe.log_error(frappe.get_traceback(), f"Short integrity reconciliation failed: {row.name}")
    return result
