"""Bounded fan-out, cursor durability and retry policy (mocked persistence)."""
from datetime import datetime
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import MagicMock, patch

from aos.services.notifications.service import NotificationService
from aos.services.shorts import notification_fanout as fanout
from aos.tasks import short_notification_fanout as task

NOW = datetime(2026, 12, 7, 6, 0)
SHORT = "SHR-" + "A" * 20
OWNER = "owner@example.invalid"


def job(**overrides):
    return SimpleNamespace(**({
        "name": SHORT, "short_id": SHORT, "creator": OWNER, "status": "Queued",
        "next_run_at": NOW, "through_creation": NOW, "cursor_creation": None,
        "cursor_name": None, "scanned_count": 0, "accepted_count": 0,
        "suppressed_count": 0, "attempt_count": 0,
    } | overrides))


def short(**overrides):
    return SimpleNamespace(**({
        "owner": OWNER, "audience": "everyone", "lifecycle_status": "Published",
        "moderation_status": "Approved", "processing_status": "Ready", "posted_on": NOW,
    } | overrides))


class TestShortsNotificationFanout(TestCase):
    def test_private_publication_never_creates_checkpoint(self):
        with patch.object(fanout, "_short", return_value=short(audience="only_me")), patch.object(fanout.frappe, "get_doc") as get:
            self.assertIsNone(fanout.enqueue_publication_fanout(actor=OWNER, short_id=SHORT))
            get.assert_not_called()

    def test_creation_is_transactional_and_idempotent(self):
        with (
            patch.object(fanout, "_short", return_value=short()),
            patch.object(fanout.frappe, "db", new_callable=MagicMock) as db,
            patch.object(fanout.frappe, "get_doc") as get,
            patch.object(fanout, "now_datetime", return_value=NOW),
        ):
            db.exists.side_effect = [False, True]
            self.assertEqual(fanout.enqueue_publication_fanout(actor=OWNER, short_id=SHORT), SHORT)
            self.assertEqual(fanout.enqueue_publication_fanout(actor=OWNER, short_id=SHORT), SHORT)
            self.assertEqual(get.call_count, 1)
            self.assertEqual(get.call_args.args[0]["through_creation"], NOW)
            get.return_value.insert.assert_called_once_with(ignore_permissions=True)
            db.commit.assert_not_called()

    def test_more_than_500_recipients_and_stable_cursor(self):
        current = job()
        rows = [{"user": f"u{i}@example.invalid", "creation": str(NOW), "name": f"edge{i:04d}"} for i in range(527)]
        pages = [rows[i:i + fanout.BATCH_SIZE] for i in range(0, len(rows), fanout.BATCH_SIZE)]
        with (
            patch.object(fanout, "_short", return_value=short()),
            patch.object(fanout, "creator_is_available", return_value=True),
            patch.object(fanout, "SocialRepository") as repo,
            patch.object(fanout, "public_account_id_for_user", return_value="ACC-" + "A" * 20),
            patch.object(NotificationService, "_display_name", return_value="Creator"),
            patch.object(NotificationService, "notify", return_value=object()) as notify,
            patch.object(fanout.frappe, "db", new_callable=MagicMock) as db,
            patch.object(fanout, "now_datetime", return_value=NOW),
        ):
            repo.return_value.list_active_followers_for_event_page.side_effect = pages
            db.set_value.side_effect = lambda _dt, _name, values: current.__dict__.update(values)
            for page in pages:
                previous = current.cursor_name
                self.assertEqual(fanout._process_locked(current), "completed" if len(page) < fanout.BATCH_SIZE else "advanced")
                args = repo.return_value.list_active_followers_for_event_page.call_args.kwargs
                self.assertEqual(args["after_name"], previous)
                self.assertEqual(args["through_creation"], str(NOW))
            self.assertEqual(current.scanned_count, 527)
            self.assertEqual(current.accepted_count, 527)
            self.assertEqual(current.status, "Completed")
            self.assertEqual(notify.call_count, 527)
            self.assertEqual(len({c.kwargs["dedupe_key"] for c in notify.call_args_list}), 527)
            self.assertTrue(all(c.kwargs["strict"] for c in notify.call_args_list))

    def test_private_transition_cancels_without_enumeration(self):
        with (
            patch.object(fanout, "_short", return_value=short(audience="only_me")),
            patch.object(fanout, "SocialRepository") as repo,
            patch.object(fanout.frappe, "db", new_callable=MagicMock) as db,
        ):
            self.assertEqual(fanout._process_locked(job()), "cancelled")
            self.assertEqual(db.set_value.call_args.args[2]["status"], "Cancelled")
            repo.assert_not_called()

    def test_failed_batch_keeps_cursor_and_backoff(self):
        for attempts in (0, fanout.MAX_ATTEMPTS - 1):
            current = job(attempt_count=attempts, cursor_name="edge0001")
            with (
                patch.object(fanout.frappe, "db", new_callable=MagicMock) as db,
                patch.object(fanout.frappe, "get_doc", return_value=current),
                patch.object(task, "_process_locked", side_effect=RuntimeError("failure")),
                patch.object(task, "now_datetime", return_value=NOW),
            ):
                outcome = task._run_one(SHORT)
                db.rollback.assert_called_once_with(save_point="short_fanout_batch")
                values = db.set_value.call_args.args[2]
                self.assertNotIn("cursor_name", values)
                self.assertNotIn("cursor_creation", values)
                self.assertEqual(values["attempt_count"], attempts + 1)
                self.assertGreater(values["next_run_at"], NOW)
                self.assertEqual(outcome, "failed" if attempts else "retry")
                db.commit.assert_called_once()

    def test_disabled_drain_does_not_query_jobs(self):
        with patch.object(task, "durable_fanout_enabled", return_value=False), patch.object(fanout.frappe, "get_all") as get:
            self.assertEqual(sum(task.drain_short_publication_fanout().values()), 0)
            get.assert_not_called()

    def test_completed_job_is_not_reprocessed(self):
        with (
            patch.object(fanout.frappe, "db", new_callable=MagicMock) as db,
            patch.object(fanout.frappe, "get_doc", return_value=job(status="Completed")),
            patch.object(task, "_process_locked") as process,
        ):
            self.assertEqual(task._run_one(SHORT), "skipped")
            db.rollback.assert_called_once()
            process.assert_not_called()

    def test_short_like_dedupe_is_stable_across_reaction_rows(self):
        with (
            patch.object(NotificationService, "notify") as notify,
            patch.object(NotificationService, "_display_name", return_value="Creator"),
            patch("aos.services.notifications.service.public_account_id_for_user", return_value="ACC-" + "A" * 20),
        ):
            for identity in ("old", "new"):
                NotificationService.notify_short_like(user=OWNER, actor="actor@example.invalid", short_id=SHORT, event_identity=identity)
            self.assertEqual(notify.call_args_list[0].kwargs["dedupe_key"], notify.call_args_list[1].kwargs["dedupe_key"])

    def test_failed_fanout_recovery_requires_effective_record_permissions(self):
        current = job(status="Failed", cursor_name="edge0001")
        for grants in ((False,), (True, False), (True, True, False), (True, True, True)):
            with (
                self.subTest(grants=grants),
                patch.object(fanout.frappe, "session", SimpleNamespace(user=OWNER)),
                patch.object(fanout.frappe, "db", new_callable=MagicMock) as db,
                patch.object(fanout.frappe, "get_doc", return_value=current) as get,
                patch.object(fanout, "has_doctype_permission", side_effect=grants) as permitted,
                patch.object(fanout, "now_datetime", return_value=NOW),
            ):
                if all(grants):
                    fanout.retry_failed_fanout(SHORT)
                    db.set_value.assert_called_once()
                    values = db.set_value.call_args.args[2]
                    self.assertEqual(values["status"], "Queued")
                    self.assertNotIn("cursor_name", values)
                    permitted.assert_called_with(user=OWNER, doctype="AOS Short", ptype="write", docname=SHORT)
                else:
                    with self.assertRaises(fanout.frappe.PermissionError):
                        fanout.retry_failed_fanout(SHORT)
                    db.set_value.assert_not_called()
                    if not grants[0]:
                        get.assert_not_called()
                db.commit.assert_not_called()
