"""Database integration regressions for video dead letters and new retries."""
from __future__ import annotations

from unittest.mock import patch

import frappe
from frappe.tests.utils import FrappeTestCase
from frappe.utils import add_to_date, now_datetime

from aos.services import video_job_reconciliation as recovery
from aos.services.shorts.errors import ShortsConflictError
from aos.services.video_processing_service import create_video_processing_job
from aos.tests.outbox_fixtures import create_durable_job, create_outbox
from aos.tests.test_video_job_reconciliation import ABSENT


class TestVideoJobReconciliationRuntime(FrappeTestCase):
    def _dead_letter(self, *, download=False, replay_used=False):
        fixture = create_durable_job("video_processing", status="Processing")
        job = fixture.job
        if download:
            frappe.db.set_value(recovery.SHORT, job.short, {
                "lifecycle_status": "Published", "processing_status": "Ready",
                "moderation_status": "Approved", "playback_media": job.raw_video_media,
            })
            frappe.db.set_value(recovery.JOB, job.name, {
                "operation": "Download", "active_key": f"{job.short}:Download:1",
            })
        frappe.db.set_value(recovery.JOB, job.name, "last_error_code", "DOWNSTREAM_HTTP_REJECTED")
        with patch("aos.services.transactional_outbox.register_after_commit_publish"):
            outbox = create_outbox(fixture)
        budget = 4 if replay_used else 3
        frappe.db.set_value(recovery.OUTBOX, outbox.name, {
            "status": "Dead Letter", "last_error": "DOWNSTREAM_HTTP_REJECTED",
            "attempt_count": budget, "max_attempts": budget,
            "claim_token": None, "lease_expires_at": None, "next_attempt_at": None,
            "active_dispatch_reason": recovery.RECOVERY_REASON if replay_used else "dispatch_retry",
        })
        return frappe.get_doc(recovery.JOB, job.name), frappe.get_doc(recovery.OUTBOX, outbox.name)

    def _reconcile(self, outbox):
        with (
            patch.object(recovery, "query_companion_job_status", return_value=ABSENT),
            patch.object(recovery, "_source_preflight", return_value=True),
        ):
            return recovery.reconcile_abandoned_video_job(outbox.name)

    def test_database_requeue_reuses_same_durable_publication_and_outbox(self):
        job, outbox = self._dead_letter()
        self.assertEqual(self._reconcile(outbox), "requeued")
        outbox.reload()
        job.reload()
        self.assertEqual(outbox.status, "Queued")
        self.assertEqual(outbox.attempt_count, 3)
        self.assertEqual(outbox.max_attempts, 4)
        self.assertEqual(outbox.pending_dispatch_reason, recovery.RECOVERY_REASON)
        self.assertEqual(frappe.db.count(recovery.JOB, {"short": job.short}), 1)
        self.assertEqual(self._reconcile(outbox), "skipped")

    def test_database_exhausted_publication_allows_new_generation_retry(self):
        job, outbox = self._dead_letter(replay_used=True)
        self.assertEqual(self._reconcile(outbox), "failed")
        job.reload()
        self.assertEqual(job.status, "Failed")
        self.assertFalse(job.active_key)
        self.assertEqual(frappe.db.get_value(recovery.SHORT, job.short, "processing_status"), "Failed")
        with patch("aos.services.transactional_outbox.register_after_commit_publish"):
            retry = create_video_processing_job(job.short, force=True)
        self.assertNotEqual(retry.name, job.name)
        self.assertEqual(retry.generation, 2)
        self.assertEqual(frappe.db.get_value(recovery.SHORT, job.short, "processing_status"), "Queued")

    def test_database_exhausted_download_cools_down_and_converges_on_new_job(self):
        job, outbox = self._dead_letter(download=True, replay_used=True)
        self.assertEqual(self._reconcile(outbox), "failed")
        self.assertEqual(frappe.db.get_value(recovery.SHORT, job.short, "lifecycle_status"), "Published")
        with self.assertRaises(ShortsConflictError) as err:
            create_video_processing_job(job.short, operation="Download")
        self.assertEqual(err.exception.code, "SHORTS_DOWNLOAD_RETRY_LATER")
        frappe.db.set_value(recovery.JOB, job.name, "completed_at", add_to_date(now_datetime(), seconds=-121))
        with patch("aos.services.transactional_outbox.register_after_commit_publish"):
            first = create_video_processing_job(job.short, operation="Download", client_idempotency_key="first")
            second = create_video_processing_job(job.short, operation="Download", client_idempotency_key="second")
        self.assertEqual(first.name, second.name)
        self.assertNotEqual(first.name, job.name)
        self.assertEqual(first.generation, 2)
        self.assertEqual(frappe.db.get_value(recovery.SHORT, job.short, "processing_status"), "Ready")

    def test_database_manual_review_download_cannot_spawn_duplicate_generation(self):
        job, outbox = self._dead_letter(download=True)
        frappe.db.set_value(recovery.OUTBOX, outbox.name, "dispatch_uncertain_count", 1)
        self.assertEqual(self._reconcile(outbox), "manual_review")
        with self.assertRaises(ShortsConflictError) as err:
            create_video_processing_job(job.short, operation="Download")
        self.assertEqual(err.exception.code, "SHORTS_DOWNLOAD_RECOVERY_REQUIRED")
        self.assertEqual(frappe.db.count(recovery.JOB, {"short": job.short}), 1)

    def test_database_compatibility_deferral_preserves_attempt_and_proposal(self):
        from aos.services.transactional_outbox import defer_incompatible_video_dispatch

        job, outbox = self._dead_letter()
        frappe.db.set_value(recovery.OUTBOX, outbox.name, {
            "status": "Dispatch Uncertain", "attempt_count": 3, "max_attempts": 4,
            "claim_token": "owned-claim", "lease_expires_at": add_to_date(now_datetime(), seconds=60),
            "proposed_dispatch_generation": 2, "proposed_dispatch_token": "preserved-proposal",
            "active_dispatch_reason": "dispatch_uncertain",
        })
        # The production task commits independently; keep this test transactional.
        with patch.object(frappe.db, "commit"):
            defer_incompatible_video_dispatch(outbox.name, "wrong-claim", "VIDEO_COMPATIBILITY_MISMATCH")
            outbox.reload()
            self.assertEqual(outbox.attempt_count, 3)
            self.assertEqual(outbox.claim_token, "owned-claim")
            defer_incompatible_video_dispatch(outbox.name, "owned-claim", "VIDEO_COMPATIBILITY_MISMATCH")
            outbox.reload()
            self.assertEqual(outbox.attempt_count, 2)
            self.assertEqual(outbox.status, "Dispatch Uncertain")
            self.assertFalse(outbox.claim_token)
            self.assertEqual(outbox.proposed_dispatch_generation, 2)
            self.assertEqual(outbox.proposed_dispatch_token, "preserved-proposal")
            self.assertEqual(outbox.pending_dispatch_reason, "dispatch_uncertain")
            self.assertGreater(outbox.next_attempt_at, now_datetime())
            self.assertEqual(outbox.last_error, "VIDEO_COMPATIBILITY_MISMATCH")
        job.reload()
        self.assertEqual(job.status, "Processing")
        self.assertEqual(job.attempt_count, 0)

    def test_download_pending_projection_distinguishes_recovery_and_retry(self):
        from aos.services.shorts.service import _download_pending_state

        job, outbox = self._dead_letter(download=True)
        self.assertEqual(_download_pending_state(job), "Recovery Pending")
        frappe.db.set_value(recovery.OUTBOX, outbox.name, "status", "Queued")
        self.assertEqual(_download_pending_state(job), "Queued")
        frappe.db.set_value(recovery.OUTBOX, outbox.name, "status", "Published")
        self.assertEqual(_download_pending_state(job), "Processing")
        job.status = "Retry Waiting"
        self.assertEqual(_download_pending_state(job), "Retry Waiting")
