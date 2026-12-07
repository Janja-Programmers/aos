"""Lifecycle notifications are private, generation-fenced and opt-in."""
from __future__ import annotations

from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import MagicMock, patch

from aos.services.notifications.contracts import canonical_event, validate_persistent_payload
from aos.services.notifications.service import NotificationService
from aos.services.shorts import notification_policy, publication


SHORT_ID = "SHR-" + "A" * 20
OWNER = "owner@example.invalid"


class TestShortsLifecycleNotifications(TestCase):
    def short(self, **overrides):
        return SimpleNamespace(**({
            "owner": OWNER, "name": SHORT_ID, "audience": "only_me",
            "lifecycle_status": "Published", "moderation_status": "Background Pending",
            "processing_status": "Ready", "processing_generation": 3, "moderation_generation": 5,
        } | overrides))

    def check(self, kind, short, *, user=OWNER, actor=None, enabled=True, **payload):
        with (
            patch.object(notification_policy.frappe, "db", new_callable=MagicMock) as db,
            patch.object(notification_policy, "lifecycle_notifications_enabled", return_value=enabled),
        ):
            db.get_value.return_value = short
            return notification_policy.suppression_reason(
                user=user, actor=actor, notification_type=kind, payload={"short_id": SHORT_ID, **payload},
            )

    def test_publication_owner_only_even_for_private_short(self):
        short = self.short()
        self.assertIsNone(self.check("short_approved", short))
        self.assertIsNotNone(self.check("short_approved", short, user="follower@example.invalid"))
        self.assertIsNotNone(self.check("short_approved", short, actor="other@example.invalid"))
        self.assertIsNotNone(self.check("short_approved", short, enabled=False))
        self.assertIsNotNone(self.check("short_approved", self.short(lifecycle_status="Deleted")))
        self.assertIsNotNone(self.check("short_approved", self.short(lifecycle_status="Hidden")))
        self.assertIsNotNone(self.check("short_approved", self.short(processing_status="Queued")))

    def test_failure_only_for_current_terminal_generation(self):
        short = self.short(lifecycle_status="Failed", processing_status="Failed")
        self.assertIsNone(self.check("short_processing_failed", short, processing_generation="3"))
        self.assertIsNotNone(self.check("short_processing_failed", short, processing_generation="2"))
        self.assertIsNotNone(self.check("short_processing_failed", self.short(), processing_generation="3"))
        self.assertIsNotNone(self.check("short_processing_failed", self.short(lifecycle_status="Processing", processing_status="Retry Waiting"), processing_generation="3"))

    def test_moderation_actions_match_current_generation_and_state(self):
        for action, lifecycle, moderation in (("hide", "Hidden", "Hidden"), ("reject", "Hidden", "Rejected"), ("reject", "Rejected", "Rejected"), ("restore", "Published", "Approved")):
            with self.subTest(action=action, lifecycle=lifecycle):
                short = self.short(lifecycle_status=lifecycle, moderation_status=moderation)
                self.assertIsNone(self.check("short_moderation_action", short, action=action, moderation_generation="5"))
                self.assertIsNotNone(self.check("short_moderation_action", short, action=action, moderation_generation="4"))
                self.assertIsNotNone(self.check("short_moderation_action", short, action="flagged", moderation_generation="5"))
        self.assertIsNotNone(self.check("short_moderation_action", self.short(), action="hide", moderation_generation="5"))

    def test_first_publication_only_and_no_approval_notification_on_retry(self):
        short = self.short()
        with (
            patch("aos.services.shorts.mentions.notify_published_mentions") as mentions,
            patch("aos.services.search_ranking_service.enqueue_short_search_index") as index,
            patch.object(NotificationService, "notify_short_approved") as owner,
            patch.object(NotificationService, "notify_new_short") as followers,
        ):
            publication.announce_publication(short, first_publication=True)
            publication.announce_publication(short, first_publication=False)
            owner.assert_called_once_with(user=OWNER, short_id=SHORT_ID)
            followers.assert_called_once_with(actor=OWNER, short_id=SHORT_ID)
            self.assertEqual(mentions.call_count, 2)
            self.assertEqual(index.call_count, 2)

    def test_failure_producer_does_not_announce_retries_or_stale_generation(self):
        with (
            patch.object(publication.frappe, "db", new_callable=MagicMock) as db,
            patch.object(NotificationService, "notify_short_processing_failed") as notify,
        ):
            db.get_value.return_value = self.short(lifecycle_status="Processing", processing_status="Retry Waiting")
            publication.announce_processing_failure(SHORT_ID, generation=3)
            db.get_value.return_value = self.short(lifecycle_status="Failed", processing_status="Failed")
            publication.announce_processing_failure(SHORT_ID, generation=2)
            notify.assert_not_called()
            publication.announce_processing_failure(SHORT_ID, generation=3)
            notify.assert_called_once_with(user=OWNER, short_id=SHORT_ID, generation=3)

    def test_producers_use_canonical_contract_and_stable_dedupe(self):
        with patch.object(NotificationService, "notify") as notify:
            NotificationService.notify_short_approved(user=OWNER, short_id=SHORT_ID)
            NotificationService.notify_short_processing_failed(user=OWNER, short_id=SHORT_ID, generation=3)
            NotificationService.notify_short_moderation_action(user=OWNER, short_id=SHORT_ID, action="hide", reason="Policy reason", decision_token="5")
            NotificationService.notify_short_moderation_action(user=OWNER, short_id=SHORT_ID, action="restore", reason=None, decision_token="6")
            NotificationService.notify_short_moderation_action(user=OWNER, short_id=SHORT_ID, action="flagged", reason="Private evidence", decision_token="7")
            self.assertEqual(notify.call_count, 4)
            keys = set()
            for call in notify.call_args_list:
                args = call.kwargs
                self.assertEqual(canonical_event(args["type"]), args["event"])
                self.assertEqual(validate_persistent_payload(args["type"], args["payload"]), args["payload"])
                self.assertNotIn("actor", args)
                keys.add(args["dedupe_key"])
            self.assertEqual(len(keys), 4)

    def test_activation_flag_is_strict_boolean(self):
        for value in (None, False, "true", "false", 1, True):
            with patch.object(notification_policy.frappe, "conf", {"aos_shorts_lifecycle_notifications": value}):
                self.assertIs(notification_policy.lifecycle_notifications_enabled(), value is True)
