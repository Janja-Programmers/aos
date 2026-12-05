"""Read-only, low-cardinality snapshots of the Video Processing control plane.

Use Frappe's datetime convention for SQL ages; never compare its stored dates
with the database session's NOW(). No job payloads or identities are exported.
"""
from __future__ import annotations

import time

import frappe
from frappe.utils import now_datetime

HEARTBEAT_KEY = "aos:video_reconciliation:heartbeat:v1"


def record_reconciliation_run(results: dict[str, int]) -> None:
    """Best effort after the recovery transaction(s) have completed."""
    try:
        frappe.cache().set_value(HEARTBEAT_KEY, {
            "finished_epoch": int(time.time()),
            "errors": max(0, int(results.get("errors", 0))),
        }, expires_in_sec=86400)
    except Exception:
        # Monitoring must never roll back recovered jobs or interrupt scheduling.
        pass


def heartbeat_snapshot() -> dict[str, int]:
    row = frappe.cache().get_value(HEARTBEAT_KEY)
    if row is None:
        return {"present": 0, "age_seconds": 0, "errors": 0}
    age = int(time.time()) - int(row["finished_epoch"])
    if age < -30:
        raise ValueError("Video reconciliation heartbeat clock is inconsistent")
    return {"present": 1, "age_seconds": max(0, age), "errors": max(0, int(row["errors"]))}


def video_monitoring_snapshot() -> dict[str, int]:
    now = now_datetime()
    # Existing (service_type,status) and job indexes bound the relevant rows.
    # Terminal historical records only count if the linked job is still active.
    row = frappe.db.sql(
        """SELECT
          COALESCE(SUM(CASE WHEN o.status IN ('Queued','Failed','Dispatch Uncertain','Reconciliation Pending') THEN 1 ELSE 0 END),0) AS pending_dispatch,
          COALESCE(MAX(CASE WHEN o.status IN ('Queued','Failed','Dispatch Uncertain','Reconciliation Pending')
                           THEN GREATEST(0,TIMESTAMPDIFF(SECOND,o.creation,%s)) ELSE 0 END),0) AS oldest_dispatch_age_seconds,
          COALESCE(SUM(CASE WHEN o.status IN ('Queued','Failed','Dispatch Uncertain','Reconciliation Pending')
                           AND o.last_error IN ('VIDEO_COMPATIBILITY_CONFIGURATION','VIDEO_COMPATIBILITY_SOURCE_UNAVAILABLE',
                               'VIDEO_COMPATIBILITY_MISMATCH','VIDEO_COMPATIBILITY_UNAVAILABLE','VIDEO_COMPATIBILITY_EVIDENCE_INVALID') THEN 1 ELSE 0 END),0) AS compatibility_blocked,
          COALESCE(SUM(CASE WHEN o.status='Dead Letter' AND j.status IN ('Queued','Processing','Retry Waiting') THEN 1 ELSE 0 END),0) AS abandoned_active,
          COALESCE(SUM(CASE WHEN o.status='Manual Review' AND j.status IN ('Queued','Processing','Retry Waiting') THEN 1 ELSE 0 END),0) AS manual_review_active,
          COALESCE(SUM(CASE WHEN o.status='Published' AND o.callback_deadline_at<%s THEN 1 ELSE 0 END),0) AS callback_overdue
          FROM `tabAOS Transactional Outbox` o
          LEFT JOIN `tabAOS Video Processing Job` j ON j.name=o.job_name AND o.job_doctype='AOS Video Processing Job'
          WHERE o.service_type='video_processing'
            AND o.status IN ('Queued','Failed','Dispatch Uncertain','Reconciliation Pending','Dead Letter','Manual Review','Published')""",
        (now, now), as_dict=True,
    )[0]
    orphan = frappe.db.sql(
        """SELECT COUNT(*) AS orphan_publications FROM `tabAOS Short` s
             WHERE s.lifecycle_status='Processing' AND s.content_type='Video'
               AND s.modified < DATE_SUB(%s, INTERVAL 5 MINUTE)
               AND NOT EXISTS (SELECT 1 FROM `tabAOS Video Processing Job` j
                  WHERE j.short=s.name AND j.generation=s.processing_generation
                    AND j.operation<>'Download' AND j.status IN ('Queued','Processing','Retry Waiting'))""",
        (now,), as_dict=True,
    )[0]
    missing = frappe.db.sql(
        """SELECT COUNT(*) AS jobs_missing_outbox FROM `tabAOS Video Processing Job` j
             WHERE j.status IN ('Queued','Processing')
               AND j.modified < DATE_SUB(%s, INTERVAL 5 MINUTE)
               AND NOT EXISTS (SELECT 1 FROM `tabAOS Transactional Outbox` o
                  WHERE o.job_doctype='AOS Video Processing Job' AND o.job_name=j.name
                    AND o.service_type='video_processing')""",
        (now,), as_dict=True,
    )[0]
    return {key: max(0, int(value or 0)) for key, value in {**row, **orphan, **missing}.items()}
