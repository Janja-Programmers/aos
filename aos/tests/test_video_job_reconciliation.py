"""Regression tests for the exhausted Video Processing dispatch boundary."""
from __future__ import annotations

from datetime import datetime, timedelta
from unittest import TestCase
from unittest.mock import MagicMock, patch

from aos.services import video_job_reconciliation as recovery


class Row(dict):
    def __getattr__(self, key):
        return self.get(key)


def fixtures(operation="Process"):
    job = Row(name="job", short="short", operation=operation, status="Processing", generation=1,
              raw_video_media="media", source_short=None, active_key="active", attempt_count=0,
              last_error_code="DOWNSTREAM_HTTP_REJECTED", idempotency_key="stable")
    outbox = Row(name="outbox", service_type="video_processing", job_doctype=recovery.JOB,
                 job_name="job", aggregate_doctype=recovery.SHORT, aggregate_name="short",
                 status="Dead Letter", attempt_count=3, max_attempts=3,
                 last_error="DOWNSTREAM_HTTP_REJECTED", idempotency_key="outbox-key",
                 reconciliation_max_attempts=3, proposed_dispatch_token="proposal")
    short = Row(name="short", lifecycle_status="Published" if operation == "Download" else "Processing",
                processing_status="Ready" if operation == "Download" else "Queued", processing_generation=1,
                raw_video_media="media", playback_media="media", source_short=None)
    return job, outbox, short


ABSENT = {"state": "absent", "work_state": "absent", "callback_state": "not_ready", "dispatch_generation": 0}
NOW = datetime(2026, 12, 5, 12, 0)


class TestVideoJobReconciliation(TestCase):
    def run_recovery(self, job, outbox, short, *, state=ABSENT, available=True, changed=None, newer_download=False):
        db = MagicMock()
        db.exists.return_value = True
        db.sql.return_value = [("newer-job",)] if newer_download else []
        docs = {recovery.JOB: job, recovery.OUTBOX: outbox, recovery.SHORT: short}
        def get_doc(doctype, name, **kwargs):
            if kwargs.get("for_update") and doctype == recovery.OUTBOX and changed is not None:
                return changed
            return docs[doctype]
        def set_value(doctype, name, values, *args, **kwargs):
            if isinstance(values, str):
                docs[doctype][values] = args[0]
            else:
                docs[doctype].update(values)
        db.set_value.side_effect = set_value
        with (
            patch.object(recovery.frappe, "db", db),
            patch.object(recovery.frappe, "get_doc", side_effect=get_doc),
            patch.object(recovery, "query_companion_job_status", side_effect=state if isinstance(state, Exception) else None, return_value=state) as status,
            patch.object(recovery, "_source_preflight", return_value=available) as preflight,
            patch.object(recovery, "now_datetime", return_value=NOW),
            patch("aos.services.shorts.publication.announce_processing_failure"),
        ):
            outcome = recovery.reconcile_abandoned_video_job("outbox")
        db.commit.assert_not_called()
        return outcome, status, preflight

    def test_historical_rejected_publication_reuses_original_job_and_budget(self):
        job, outbox, short = fixtures()
        outcome, _, preflight = self.run_recovery(job, outbox, short)
        self.assertEqual(outcome, "requeued")
        self.assertEqual(outbox.status, "Queued")
        self.assertEqual(outbox.attempt_count, 3)
        self.assertEqual(outbox.max_attempts, 4)
        self.assertEqual(outbox.pending_dispatch_reason, recovery.RECOVERY_REASON)
        self.assertEqual(job.idempotency_key, "stable")
        self.assertEqual(short.lifecycle_status, "Processing")
        preflight.assert_called_once()

    def test_abandoned_download_reuses_job_without_mutating_published_short(self):
        job, outbox, short = fixtures("Download")
        before = dict(short)
        self.assertEqual(self.run_recovery(job, outbox, short)[0], "requeued")
        self.assertEqual(short, before)
        self.assertEqual(outbox.max_attempts, 4)

    def test_exhausted_replay_terminalizes_current_publication_without_fake_callback(self):
        job, outbox, short = fixtures()
        outbox.update(active_dispatch_reason=recovery.RECOVERY_REASON, attempt_count=4, max_attempts=4)
        self.assertEqual(self.run_recovery(job, outbox, short)[0], "failed")
        self.assertEqual(job.status, "Failed")
        self.assertEqual(short.lifecycle_status, "Failed")
        self.assertEqual(short.processing_status, "Failed")
        self.assertIsNone(job.active_key)
        self.assertIsNone(job.callback_received_at)
        self.assertEqual(outbox.status, "Dead Letter")
        self.assertEqual(outbox.last_reconciliation_outcome, recovery.TERMINAL_OUTCOME)

    def test_exhausted_download_does_not_change_publication_state(self):
        job, outbox, short = fixtures("Download")
        outbox.update(active_dispatch_reason=recovery.RECOVERY_REASON, attempt_count=4, max_attempts=4)
        before = dict(short)
        self.assertEqual(self.run_recovery(job, outbox, short)[0], "failed")
        self.assertEqual(short, before)
        self.assertIsNone(job.active_key)

    def test_active_or_callback_pending_companion_work_is_never_replayed(self):
        for state in ("queued", "started", "callback_pending", "callback_complete", "failed", "unknown"):
            with self.subTest(state=state):
                job, outbox, short = fixtures()
                observed = dict(ABSENT, state=state)
                self.assertEqual(self.run_recovery(job, outbox, short, state=observed)[0], "manual_review")
                self.assertEqual(outbox.status, "Manual Review")
                self.assertEqual(outbox.proposed_dispatch_token, "proposal")
                self.assertEqual(job.status, "Processing")
                self.assertEqual(outbox.max_attempts, 3)

    def test_prior_acceptance_or_uncertainty_prevents_absence_based_replay(self):
        for field in ("dispatch_generation", "dispatch_uncertain_count", "redispatch_accepted_count", "companion_authoritative_generation"):
            with self.subTest(field=field):
                job, outbox, short = fixtures()
                outbox[field] = 1
                outcome, status, _ = self.run_recovery(job, outbox, short)
                self.assertEqual(outcome, "manual_review")
                status.assert_not_called()

    def test_missing_source_terminalizes_without_dispatch(self):
        job, outbox, short = fixtures()
        self.assertEqual(self.run_recovery(job, outbox, short, available=False)[0], "failed")
        self.assertEqual(job.last_error_code, "VIDEO_SOURCE_UNAVAILABLE")
        self.assertEqual(outbox.max_attempts, 3)

    def test_stale_or_deleted_short_is_not_resurrected(self):
        for changes in ({"processing_generation": 2}, {"lifecycle_status": "Deleted"}):
            with self.subTest(changes=changes):
                job, outbox, short = fixtures()
                short.update(changes)
                before = dict(short)
                self.assertEqual(self.run_recovery(job, outbox, short)[0], "cancelled")
                self.assertEqual(job.status, "Cancelled")
                self.assertEqual(short, before)

    def test_unavailable_status_backs_off_and_eventually_requires_review(self):
        job, outbox, short = fixtures()
        self.assertEqual(self.run_recovery(job, outbox, short, state=TimeoutError())[0], "deferred")
        self.assertEqual(outbox.next_attempt_at, NOW + timedelta(seconds=60))
        outbox.update(next_attempt_at=None, reconciliation_attempt_count=2)
        self.assertEqual(self.run_recovery(job, outbox, short, state=TimeoutError())[0], "manual_review")
        self.assertEqual(outbox.reconciliation_attempt_count, 3)

    def test_changed_correlation_after_network_observation_is_not_mutated(self):
        job, outbox, short = fixtures()
        changed = Row(outbox, status="Queued", max_attempts=4)
        self.assertEqual(self.run_recovery(job, outbox, short, changed=changed)[0], "skipped")
        self.assertEqual(outbox.status, "Dead Letter")

    def test_newer_download_generation_prevents_old_replay(self):
        job, outbox, short = fixtures("Download")
        before = dict(short)
        self.assertEqual(self.run_recovery(job, outbox, short, newer_download=True)[0], "cancelled")
        self.assertEqual(short, before)
        self.assertEqual(job.status, "Cancelled")

    def test_video_http_outcome_classification(self):
        import requests
        from aos.services.transactional_outbox import (
            _video_http_outcome_uncertain, is_ambiguous_dispatch_error,
            OutboxUncertainDispatchError,
        )
        for code in (408, 409, 425, 500, 502, 503, 504):
            response = requests.Response()
            response.status_code = code
            self.assertTrue(_video_http_outcome_uncertain(requests.HTTPError(response=response)))
        response = requests.Response()
        response.status_code = 422
        self.assertFalse(_video_http_outcome_uncertain(requests.HTTPError(response=response)))
        self.assertTrue(_video_http_outcome_uncertain(requests.HTTPError()))
        self.assertTrue(is_ambiguous_dispatch_error(OutboxUncertainDispatchError("unknown")))
