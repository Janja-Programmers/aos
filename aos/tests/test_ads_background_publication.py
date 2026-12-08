"""Regression coverage for Ads post-publication moderation policy and fences."""
from __future__ import annotations

import json
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import MagicMock, patch

from aos.services.ads import publication, visibility
from aos.services.ads.errors import AdsConflictError
from aos.services.ads.lifecycle import owner_capabilities


class TestAdsBackgroundPublication(TestCase):
    def ad(self, **overrides):
        values = dict(name="AD-FIXTURE", status="Active", moderation_status="Background Pending",
                      moderation_revision=2, moderation_generation=3, modified="current", seller="SELLER",
                      public_id="public-fixture", title="Fixture", decline_reason=None,
                      published_on="published", flags=SimpleNamespace(), save=MagicMock(), meta=MagicMock())
        values.update(overrides)
        return SimpleNamespace(**values)

    def job(self, **overrides):
        values = dict(name="JOB-FIXTURE", target_name="AD-FIXTURE", content_version="2:3",
                      context_json=json.dumps({"revision": 2, "moderation_generation": 3}))
        values.update(overrides)
        return SimpleNamespace(**values)

    def test_flag_is_strict_boolean(self):
        for value in (None, False, "true", "false", 1, True):
            with self.subTest(value=value), patch.object(publication.frappe, "conf", {"aos_ads_background_moderation": value}):
                self.assertIs(publication.background_enabled(), value is True)

    def test_new_revision_and_retry_generation(self):
        ad = self.ad()
        publication.prepare_moderation(ad, background=True)
        self.assertEqual((ad.moderation_revision, ad.moderation_generation, ad.moderation_status), (3, 4, "Background Pending"))
        publication.prepare_moderation(ad, background=False, content_changed=False)
        self.assertEqual((ad.moderation_revision, ad.moderation_generation, ad.moderation_status), (3, 5, "Pending"))
        self.assertFalse(publication.matches_job(ad, self.job()))

    def test_only_matching_revision_and_generation_can_decide(self):
        ad = self.ad()
        self.assertTrue(publication.matches_job(ad, self.job()))
        for job in (self.job(content_version="2:2"), self.job(context_json='{"revision":1,"moderation_generation":3}'),
                    self.job(context_json="[]"), self.job(context_json="invalid")):
            self.assertFalse(publication.matches_job(ad, job))
        ad.moderation_generation = 4
        self.assertFalse(publication.matches_job(ad, self.job()))

    def test_preexisting_jobs_require_unchanged_reviewing_record(self):
        ad = self.ad(status="Reviewing", moderation_generation=0, moderation_revision=0, moderation_status=None)
        job = self.job(content_version="current", context_json="{}")
        self.assertTrue(publication.matches_job(ad, job))
        ad.status = "Active"
        self.assertFalse(publication.matches_job(ad, job))
        ad.status = "Reviewing"
        ad.modified = "newer"
        self.assertFalse(publication.matches_job(ad, job))

    def test_background_allow_review_reject_and_duplicate_delivery(self):
        for decision, expected_status, expected_moderation in (
            ("allow", "Active", "Approved"), ("review", "Active", "Flagged"),
            ("reject", "Reviewing", "Quarantined"),
        ):
            ad = self.ad()
            with (self.subTest(decision=decision),
                patch.object(publication, "lock_ad"),
                patch.object(publication.frappe, "db", MagicMock()) as db,
                patch.object(publication.frappe, "get_doc", return_value=ad),
                patch.object(publication, "record_decision") as audit,
                patch.object(publication, "alert_review") as alert,
                patch.object(publication, "enqueue_discovery_refresh") as refresh,
            ):
                db.exists.return_value = True
                # Quarantine changes marketplace state but does not emit the
                # permanent seller-rejection notification.
                db.get_value.return_value = None
                publication.apply_result(self.job(), decision, "fixture")
                publication.apply_result(self.job(), decision, "fixture")
                self.assertEqual((ad.status, ad.moderation_status), (expected_status, expected_moderation))
                audit.assert_called_once()
                self.assertEqual(alert.call_count, int(decision != "allow"))
                self.assertEqual(refresh.call_count, int(decision == "reject"))
                ad.save.assert_called_once()

    def test_sold_expired_never_reactivated_and_rejection_blocks_return(self):
        for status in ("Sold", "Expired"):
            ad = self.ad(status=status)
            with (self.subTest(status=status),
                patch.object(publication, "_current_target", return_value=ad),
                patch.object(publication, "record_decision"), patch.object(publication, "alert_review"),
            ):
                publication.apply_result(self.job(), "reject", "fixture")
                self.assertEqual(ad.status, status)
                self.assertEqual(ad.moderation_status, "Quarantined")
                with self.assertRaises(AdsConflictError):
                    publication.assert_can_activate(ad)
                self.assertFalse(owner_capabilities(status, ad.moderation_status)["can_renew" if status == "Expired" else "can_mark_available"])

    def test_terminal_or_decided_target_cannot_be_changed(self):
        for status, moderation, generation in (("Deleted", "Background Pending", 3), ("Suspended", "Background Pending", 3),
                                               ("Active", "Approved", 3), ("Active", "Background Pending", 4)):
            ad = self.ad(status=status, moderation_status=moderation, moderation_generation=generation)
            with (self.subTest(status=status, moderation=moderation, generation=generation),
                patch.object(publication, "lock_ad"), patch.object(publication.frappe, "db", MagicMock()) as db,
                patch.object(publication.frappe, "get_doc", return_value=ad),
            ):
                db.exists.return_value = True
                publication.apply_result(self.job(), "reject", "fixture")
                publication.apply_failure(self.job())
                ad.save.assert_not_called()

    def test_terminal_failure_preserves_active_listing(self):
        ad = self.ad()
        with (patch.object(publication, "_current_target", return_value=ad),
              patch.object(publication, "record_decision") as audit, patch.object(publication, "alert_review") as alert):
            publication.apply_failure(self.job())
            self.assertEqual((ad.status, ad.moderation_status), ("Active", "Error"))
            audit.assert_called_once()
            alert.assert_called_once_with(ad, outcome="error")

    def test_restricted_media_omits_quarantine_for_guest(self):
        rows = [SimpleNamespace(name="restricted", seller="seller", status="Reviewing", moderation_status="Quarantined"),
                SimpleNamespace(name="visible", seller="seller", status="Active", moderation_status="Flagged")]
        with patch.object(visibility.frappe, "get_all", return_value=rows):
            self.assertEqual(visibility.moderation_restricted_media_ads(["restricted", "visible"], viewer="Guest"), {"restricted"})
