"""Scheduled transaction boundary for durable Shorts publication fan-out."""
from __future__ import annotations

from time import monotonic

import frappe
from frappe.utils import add_to_date, get_datetime, now_datetime

from aos.services.shorts.notification_fanout import (
    DOCTYPE, MAX_ATTEMPTS, MAX_BATCHES, RUN_BUDGET_SECONDS, _process_locked, durable_fanout_enabled,
)


def _run_one(name: str) -> str:
    """Scheduler only: row lock plus one transaction per bounded batch."""
    job = frappe.get_doc(DOCTYPE, name, for_update=True)
    if job.status != "Queued" or get_datetime(job.next_run_at) > now_datetime():
        frappe.db.rollback()
        return "skipped"
    savepoint = "short_fanout_batch"
    frappe.db.savepoint(savepoint)
    try:
        outcome = _process_locked(job)
    except Exception as exc:
        # Deadlocks can invalidate the savepoint. Let the outer scheduler roll
        # back the whole transaction in that case; the checkpoint stays put.
        frappe.db.rollback(save_point=savepoint)
        attempts = int(job.attempt_count or 0) + 1
        failed = attempts >= MAX_ATTEMPTS
        now = now_datetime()
        frappe.db.set_value(DOCTYPE, name, {
            "attempt_count": attempts, "status": "Failed" if failed else "Queued",
            "next_run_at": add_to_date(now, seconds=min(3600, 60 * 2 ** (attempts - 1))),
            "last_error": type(exc).__name__[:140], "completed_at": now if failed else None,
        })
        outcome = "failed" if failed else "retry"
    frappe.db.commit()
    return outcome


def drain_short_publication_fanout() -> dict[str, int]:
    """Bounded scheduler drain; pausing the flag preserves existing checkpoints."""
    results = {key: 0 for key in ("advanced", "completed", "cancelled", "retry", "failed", "skipped", "errors")}
    if not durable_fanout_enabled():
        return results
    deadline = monotonic() + RUN_BUDGET_SECONDS
    for _ in range(MAX_BATCHES):
        if monotonic() >= deadline:
            break
        names = frappe.get_all(DOCTYPE, filters={"status": "Queued", "next_run_at": ["<=", now_datetime()]},
                               pluck="name", order_by="next_run_at asc, name asc", limit=1)
        # End the candidate-selection read transaction before taking row locks.
        frappe.db.rollback()
        if not names:
            break
        try:
            outcome = _run_one(names[0])
            results[outcome] += 1
        except Exception:
            frappe.db.rollback()
            results["errors"] += 1
            frappe.log_error("Short notification fan-out transaction failed; checkpoint retained.", "Short notification fan-out")
            frappe.db.commit()
            break
    return results


