from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import MagicMock, patch

from aos.services.shorts import publication_status as status
from aos.services.shorts.errors import ShortsNotFoundError


class TestShortPublicationStatus(TestCase):
    def short(self, **kwargs):
        fields = dict(name="SHR-SYNTHETIC", owner="owner@example.invalid", lifecycle_status="Processing",
                      processing_status="Processing", moderation_status="Draft", processing_generation=3)
        return SimpleNamespace(**(fields | kwargs))

    def test_nonowner_is_denied_before_database_access(self):
        with patch.object(status.frappe, "db") as db:
            for viewer in ("Guest", "other@example.invalid"):
                with self.assertRaises(ShortsNotFoundError):
                    status.publication_status(self.short(), viewer=viewer)
            db.sql.assert_not_called()

    def test_published_and_moderation_states_need_no_companion(self):
        with patch.object(status.frappe, "db") as db:
            for lifecycle in ("Published", "Pending Review", "Failed"):
                result = status.publication_status(self.short(lifecycle_status=lifecycle), viewer="owner@example.invalid")
                self.assertEqual(result["lifecycle_status"], lifecycle)
                self.assertIsNone(result["progress"])
            db.sql.assert_not_called()

    def test_generation_and_operation_are_fenced_and_recovery_is_not_active_encoding(self):
        db = MagicMock()
        db.sql.return_value = [SimpleNamespace(status="Manual Review", name="outbox", dispatch_generation=2)]
        with patch.object(status.frappe, "db", db):
            result = status.publication_status(self.short(), viewer="owner@example.invalid")
        self.assertEqual(result["stage"], "recovery_pending")
        self.assertEqual(db.sql.call_args.args[1], ("SHR-SYNTHETIC", 3))
        self.assertNotIn("Download", db.sql.call_args.args[0])
        db.commit.assert_not_called()
        db.set_value.assert_not_called()

    def test_signed_observation_has_generation_check_and_safe_projection(self):
        db = MagicMock()
        db.sql.return_value = [SimpleNamespace(status="Published", name="outbox", dispatch_generation=2)]
        sample = {"stage": "composing", "observed_at": datetime.now(UTC).isoformat(), "frames": 12, "total_frames": 30, "private": "never-returned"}
        with patch.object(status.frappe, "db", db), patch.object(status.frappe, "get_doc"), patch(
            "aos.services.transactional_outbox.query_companion_job_status",
            return_value={"state": "started", "dispatch_generation": 2, "progress": sample},
        ) as query:
            result = status.publication_status(self.short(), viewer="owner@example.invalid")
            self.assertEqual(result["progress"]["frames"], 12)
            self.assertNotIn("private", result["progress"])
            self.assertTrue(query.call_args.kwargs["include_progress"])
            query.return_value["dispatch_generation"] = 1
            self.assertEqual(status.publication_status(self.short(), viewer="owner@example.invalid")["stage"], "status_unavailable")
            query.side_effect = TimeoutError
            self.assertEqual(status.publication_status(self.short(), viewer="owner@example.invalid")["stage"], "status_unavailable")

    def test_malformed_and_old_measurements_are_not_percentages(self):
        self.assertIsNone(status.safe_progress({"stage": []}))
        sample = {"stage": "composing", "observed_at": (datetime.now(UTC) - timedelta(seconds=45)).isoformat(), "frames": 5, "total_frames": 10}
        self.assertNotIn("frames", status.safe_progress(sample))
        sample["observed_at"] = datetime.now(UTC).isoformat()
        sample["frames"] = 11
        self.assertNotIn("frames", status.safe_progress(sample))
