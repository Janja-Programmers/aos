"""Regression tests for opt-in publication and independently fenced moderation."""
from __future__ import annotations

import json
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import MagicMock, patch

from aos.services import moderation_service
from aos.services.shorts import policy, publication


class TestShortsBackgroundPublication(TestCase):
    def short(self, **overrides):
        return SimpleNamespace(**({
            "name": "SHR-SYNTHETIC", "owner": "owner@example.invalid",
            "lifecycle_status": "Draft", "processing_status": "Ready",
            "moderation_status": "Draft", "revision": 2, "moderation_generation": 3,
            "posted_on": None, "save": MagicMock(),
        } | overrides))

    def test_visibility_requires_explicit_background_state_and_readiness(self):
        for status in ("Approved", "Background Pending", "Flagged", "Error", "Pending", "Rejected", "Hidden", "Draft"):
            with self.subTest(status=status):
                short = self.short(lifecycle_status="Published", moderation_status=status)
                self.assertEqual(policy.distribution_eligible(short), status in {"Approved", "Background Pending", "Flagged", "Error"})
                short.processing_status = "Queued"
                self.assertFalse(policy.distribution_eligible(short))
                short.processing_status = "Ready"
                short.lifecycle_status = "Hidden"
                self.assertFalse(policy.distribution_eligible(short))

    def test_submission_flag_and_durable_enqueue(self):
        for enabled in (False, True):
            short = self.short()
            with (
                patch.object(publication, "background_publication_enabled", return_value=enabled),
                patch.object(moderation_service, "enqueue_short_moderation", return_value=object()) as enqueue,
                patch.object(publication, "announce_publication") as announce,
            ):
                publication.begin_moderation(short, source="test")
                self.assertEqual(short.lifecycle_status, "Published" if enabled else "Pending Review")
                self.assertEqual(short.moderation_status, "Background Pending" if enabled else "Pending")
                self.assertEqual(short.moderation_generation, 4)
                enqueue.assert_called_once_with(short.name, source="test", was_visible=False)
                self.assertEqual(announce.call_count, int(enabled))

    def test_disabled_moderation_records_staff_error(self):
        short = self.short()
        with (
            patch.object(publication, "background_publication_enabled", return_value=True),
            patch.object(moderation_service, "enqueue_short_moderation", return_value=None),
            patch.object(publication, "alert_review") as alert,
            patch.object(publication, "announce_publication"),
        ):
            publication.begin_moderation(short, source="test")
            self.assertEqual((short.lifecycle_status, short.moderation_status), ("Published", "Error"))
            alert.assert_called_once_with(short, outcome="error")

    def test_background_results_do_not_unpublish_or_repeat_notifications(self):
        for decision in ("allow", "review", "reject"):
            short = self.short(lifecycle_status="Published", moderation_status="Background Pending")
            job = SimpleNamespace(name="JOB", target_name=short.name, context_json=json.dumps({"revision": 2, "moderation_generation": 3}))
            audit = MagicMock()
            def get_doc(doctype, *args):
                return audit if isinstance(doctype, dict) else short
            with (
                patch.object(moderation_service.frappe, "db", new_callable=MagicMock) as db,
                patch.object(moderation_service.frappe, "get_doc", side_effect=get_doc),
                patch.object(moderation_service, "_enqueue_short_search_index"),
                patch.object(publication, "alert_review") as alert,
                patch.object(publication, "announce_publication") as announce,
            ):
                db.exists.return_value = True
                moderation_service._apply_short_decision(job, decision, ["fixture"])
                moderation_service._apply_short_decision(job, decision, ["fixture"])
                self.assertEqual(short.lifecycle_status, "Published")
                self.assertEqual(short.moderation_status, "Approved" if decision == "allow" else "Flagged")
                self.assertEqual(alert.call_count, int(decision != "allow"))
                audit.insert.assert_called_once()
                announce.assert_not_called()

    def test_stale_generation_and_hidden_lifecycle_ignore_callback(self):
        for lifecycle, generation in (("Hidden", 3), ("Published", 4)):
            short = self.short(lifecycle_status=lifecycle, moderation_status="Background Pending", moderation_generation=generation)
            job = SimpleNamespace(name="JOB", target_name=short.name, context_json=json.dumps({"revision": 2, "moderation_generation": 3}))
            with (
                patch.object(moderation_service.frappe, "db", new_callable=MagicMock) as db,
                patch.object(moderation_service.frappe, "get_doc", return_value=short),
            ):
                db.exists.return_value = True
                moderation_service._apply_short_decision(job, "allow", [])
                short.save.assert_not_called()

    def test_background_terminal_failure_preserves_publication(self):
        short = self.short(lifecycle_status="Published", moderation_status="Background Pending")
        job = SimpleNamespace(target_doctype="AOS Short", target_name=short.name, context_json=json.dumps({"revision": 2, "moderation_generation": 3}))
        with (
            patch.object(moderation_service.frappe, "db", new_callable=MagicMock) as db,
            patch.object(moderation_service.frappe, "get_doc", return_value=short),
            patch.object(publication, "alert_review") as alert,
        ):
            db.sql.return_value = [(short.name,)]
            moderation_service._hold_target_for_review(job, "fixture", preserve_prepublication=True)
            self.assertEqual((short.lifecycle_status, short.moderation_status), ("Published", "Error"))
            alert.assert_called_once_with(short, outcome="error")
