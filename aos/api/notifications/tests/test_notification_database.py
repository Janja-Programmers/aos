from __future__ import annotations

import uuid
from unittest.mock import patch

import frappe
from frappe.tests.utils import FrappeTestCase

from aos.api.notifications.notification import (
    clear_notifications_impl,
    delete_notification_impl,
    list_notifications_impl,
    mark_all_notifications_read_impl,
    mark_notification_read_impl,
)
from aos.api.notifications.push_config import get_push_config_impl
from aos.api.notifications.token import deactivate_push_token_impl, register_push_token_impl
from aos.api.social.block import block_user_impl
from aos.services.account_deletion_service import (
    _cancel_notification_delivery_jobs,
    _deactivate_push_tokens,
    _remove_push_tokens,
)
from aos.services.accounts.identity import ensure_public_account_id
from aos.services.notifications.delivery import (
    create_notification_delivery_job,
    dispatch_notification_delivery_job,
)
from aos.services.notifications.service import NotificationService
from aos.services.notifications.devices import get_token_hash
from aos.services.notifications.web_push import WebPushConfig
from aos.tests.feature_test_helpers import AOSFeatureTestMixin


class TestNotificationDatabase(AOSFeatureTestMixin, FrappeTestCase):
    """DB-backed Notification behavior on a configured Frappe test site."""

    def setUp(self):
        self.prefix = self.make_prefix("notification")
        self.created_users: list[str] = []
        frappe.set_user("Administrator")
        self.owner = self.make_user("owner")
        self.actor = self.make_user("actor")
        self.other = self.make_user("other")
        ensure_public_account_id(self.owner)
        ensure_public_account_id(self.actor)
        ensure_public_account_id(self.other)
        frappe.set_user(self.owner)

    def tearDown(self):
        frappe.set_user("Administrator")
        email_like = f"{self.prefix}-%@example.com"
        jobs = frappe.get_all(
            "AOS Notification Delivery Job",
            filters={"user": ["like", email_like]},
            pluck="name",
            limit=0,
        )
        if jobs:
            frappe.db.sql(
                "DELETE FROM `tabAOS Transactional Outbox` WHERE job_doctype = 'AOS Notification Delivery Job' AND job_name IN %(jobs)s",
                {"jobs": tuple(jobs)},
            )
        frappe.db.sql(
            "DELETE FROM `tabAOS Notification Delivery Job` WHERE user LIKE %s",
            (email_like,),
        )
        self.cleanup_feature_rows()
        frappe.set_user("Administrator")

    @staticmethod
    def _without_inbox_limits():
        return patch("aos.api.notifications.notification.rate_limit", return_value=None)

    @staticmethod
    def _without_device_limits():
        return patch("aos.api.notifications.token.rate_limit", return_value=None)

    @staticmethod
    def _without_push_config_limits():
        return patch("aos.api.notifications.push_config.rate_limit", return_value=None)

    def _notify_follow(self, *, user: str | None = None, actor: str | None = None, dedupe_key: str | None = None):
        with patch("aos.services.notifications.service.NotificationService._deliver"):
            return NotificationService.notify_follow(
                user=user or self.owner,
                follower=actor or self.actor,
                dedupe_key=dedupe_key or f"{self.prefix}:follow:{uuid.uuid4().hex}",
            )

    def test_authentication_required_for_inbox_and_device_endpoints(self):
        frappe.set_user("Guest")
        with self._without_inbox_limits():
            self.assertFalse(list_notifications_impl().get("ok"))
            self.assertFalse(mark_notification_read_impl(notification_id="missing").get("ok"))
            self.assertFalse(mark_all_notifications_read_impl().get("ok"))
            self.assertFalse(delete_notification_impl(notification_id="missing").get("ok"))
            self.assertFalse(clear_notifications_impl().get("ok"))
        with self._without_device_limits():
            self.assertFalse(
                register_push_token_impl(
                    token="fcm_test_token_abcdefghijklmnopqrstuvwxyz_0123456789",
                    device_type="android",
                ).get("ok")
            )

    def test_owner_only_inbox_read_delete_and_strict_unknown_fields(self):
        notification = self._notify_follow()
        self.assertTrue(notification)

        with self._without_inbox_limits():
            listed = list_notifications_impl(category="activity", limit=10)
            unknown = list_notifications_impl(unexpected="x")
        self.assertTrue(listed.get("ok"), listed)
        self.assertIn(notification.name, {item["id"] for item in listed["data"]["items"]})
        self.assertGreaterEqual(listed["data"]["unread_count"], 1)
        self.assertEqual(unknown.get("error"), "INVALID_NOTIFICATION_INPUT")
        self.assertNotIn(self.owner, repr(listed["data"]["items"]))

        frappe.set_user(self.other)
        with self._without_inbox_limits():
            cross_read = mark_notification_read_impl(notification_id=notification.name)
            cross_delete = delete_notification_impl(notification_id=notification.name)
            cross_list = list_notifications_impl(category="activity")
        self.assertEqual(cross_read.get("error"), "NOTIFICATION_NOT_FOUND")
        self.assertEqual(cross_delete.get("error"), "NOTIFICATION_NOT_FOUND")
        self.assertNotIn(notification.name, {item["id"] for item in cross_list["data"]["items"]})
        self.assertTrue(frappe.db.exists("AOS Notification", notification.name))

    def test_all_inbox_and_unread_count_fail_closed_on_unsupported_stored_types(self):
        stale_name = f"stale-{uuid.uuid4().hex}"
        frappe.db.sql(
            """
            INSERT INTO `tabAOS Notification`
                (`name`, `creation`, `modified`, `modified_by`, `owner`, `docstatus`, `idx`,
                 `user`, `type`, `title`, `body`, `payload`, `is_read`)
            VALUES
                (%s, NOW(6), NOW(6), 'Administrator', 'Administrator', 0, 0,
                 %s, 'media_processing_completed', 'Old media success', 'Old success row', '{}', 0)
            """,
            (stale_name, self.owner),
        )
        active = self._notify_follow(dedupe_key=f"{self.prefix}:supported")

        with self._without_inbox_limits():
            listed = list_notifications_impl(category="all", limit=20)

        self.assertTrue(listed.get("ok"), listed)
        ids = {item["id"] for item in listed["data"]["items"]}
        self.assertIn(active.name, ids)
        self.assertNotIn(stale_name, ids)
        self.assertEqual(listed["data"]["unread_count"], 1)

    def test_mark_read_and_mark_all_are_idempotent_and_owner_scoped(self):
        first = self._notify_follow(dedupe_key=f"{self.prefix}:first")
        second = self._notify_follow(dedupe_key=f"{self.prefix}:second")
        with self._without_inbox_limits():
            one = mark_notification_read_impl(notification_id=first.name)
            repeated = mark_notification_read_impl(notification_id=first.name)
            all_read = mark_all_notifications_read_impl()
        self.assertTrue(one.get("ok"), one)
        self.assertTrue(repeated.get("ok"), repeated)
        self.assertTrue(all_read.get("ok"), all_read)
        self.assertEqual(int(frappe.db.get_value("AOS Notification", first.name, "is_read") or 0), 1)
        self.assertEqual(int(frappe.db.get_value("AOS Notification", second.name, "is_read") or 0), 1)

    def test_notification_center_realtime_creation_is_post_commit_recipient_scoped_and_public_safe(self):
        with patch("aos.services.notifications.realtime._after_commit") as after_commit:
            with patch("aos.services.notifications.service.NotificationService._deliver"):
                notification = NotificationService.notify_follow(
                    user=self.owner,
                    follower=self.actor,
                    dedupe_key=f"{self.prefix}:realtime-created",
                )
        self.assertTrue(notification)
        after_commit.assert_called_once()
        callback = after_commit.call_args.args[0]

        with patch("aos.services.notifications.realtime.frappe.publish_realtime") as publish:
            callback()
        publish.assert_called_once()
        call = publish.call_args.kwargs
        self.assertEqual(call["event"], "aos_notification_center")
        self.assertEqual(call["user"], self.owner)
        self.assertNotIn("room", call)
        message = call["message"]
        self.assertEqual(message["action"], "created")
        self.assertEqual(message["notification"]["id"], notification.name)
        self.assertGreaterEqual(message["unread_count"], 1)
        self.assertNotIn(self.owner, repr(message))
        self.assertNotIn(self.actor, repr(message))

    def test_short_notifications_respect_audience_and_current_inbox_access(self):
        from aos.services.notifications.delivery import _delivery_suppression_reason
        from types import SimpleNamespace

        frappe.set_user(self.actor)
        short = self.make_short(owner=self.actor)
        frappe.get_doc({"doctype": "AOS Follow", "following_user": self.actor,
                        "follower_user": self.owner}).insert(ignore_permissions=True)
        # Use the real publication producer with a mocked transport only.
        def publish():
            with patch("aos.services.notifications.service.NotificationService._deliver"), patch(
                "aos.services.notifications.service.publish_created_after_commit"
            ):
                NotificationService.notify_new_short(actor=self.actor, short_id=short.name)

        for audience in ("only_me", "friends"):
            frappe.db.set_value("AOS Short", short.name, "audience", audience)
            publish()
            self.assertFalse(frappe.db.exists("AOS Notification", {"user": self.owner, "type": "new_short"}))
        frappe.db.set_value("AOS Short", short.name, "audience", "followers")
        publish()
        notification_id = frappe.db.get_value("AOS Notification", {"user": self.owner, "type": "new_short"}, "name")
        self.assertTrue(notification_id)
        job = SimpleNamespace(user=self.owner, delivery_kind="persistent", notification=notification_id, event="aos_new_short")
        self.assertIsNone(_delivery_suppression_reason(job))
        frappe.set_user(self.owner)
        with self._without_inbox_limits():
            visible = list_notifications_impl(category="activity", limit=1)
            self.assertEqual(visible["data"]["items"][0]["id"], notification_id)
            self.assertEqual(visible["data"]["unread_count"], 1)
            frappe.db.set_value("AOS Short", short.name, "audience", "only_me")
            hidden = list_notifications_impl(category="activity", limit=1)
            self.assertEqual(hidden["data"]["items"], [])
            self.assertEqual(hidden["data"]["unread_count"], 0)
            self.assertIsNone(hidden["data"]["next_cursor"])
            self.assertEqual(mark_notification_read_impl(notification_id=notification_id)["error"], "NOTIFICATION_NOT_FOUND")
            self.assertEqual(delete_notification_impl(notification_id=notification_id)["error"], "NOTIFICATION_NOT_FOUND")
        self.assertIsNotNone(_delivery_suppression_reason(job))

    def test_durable_short_fanout_cutoff_and_private_transition(self):
        from frappe.utils import add_to_date, now_datetime
        from aos.services.shorts import notification_fanout as fanout

        frappe.set_user(self.actor)
        short = self.make_short(owner=self.actor)
        old = frappe.get_doc({"doctype": "AOS Follow", "following_user": self.actor,
                              "follower_user": self.owner}).insert(ignore_permissions=True)
        new = frappe.get_doc({"doctype": "AOS Follow", "following_user": self.actor,
                              "follower_user": self.other}).insert(ignore_permissions=True)
        cutoff = now_datetime()
        frappe.db.set_value("AOS Follow", old.name, "creation", add_to_date(cutoff, seconds=-1))
        frappe.db.set_value("AOS Follow", new.name, "creation", add_to_date(cutoff, seconds=1))
        frappe.db.set_value("AOS Short", short.name, "posted_on", cutoff)
        with patch.dict(frappe.conf, {"aos_shorts_durable_fanout": True}), patch.object(
            NotificationService, "_deliver"
        ), patch("aos.services.notifications.service.publish_created_after_commit"):
            NotificationService.notify_new_short(actor=self.actor, short_id=short.name)
            NotificationService.notify_new_short(actor=self.actor, short_id=short.name)
            self.assertEqual(frappe.db.count(fanout.DOCTYPE, {"short_id": short.name}), 1)
            job = frappe.get_doc(fanout.DOCTYPE, short.name, for_update=True)
            self.assertEqual(fanout._process_locked(job), "completed")
            self.assertEqual(frappe.db.get_value(fanout.DOCTYPE, short.name, "scanned_count"), 1)
            self.assertTrue(frappe.db.exists("AOS Notification", {"user": self.owner, "type": "new_short"}))
            self.assertFalse(frappe.db.exists("AOS Notification", {"user": self.other, "type": "new_short"}))
            # A later privacy change must suppress already-persisted notifications.
            frappe.db.set_value("AOS Short", short.name, "audience", "only_me")
            from aos.services.notifications.repository import get_unread_count
            self.assertEqual(get_unread_count(self.owner), 0)

    def test_grouped_short_likes_privacy_read_delete_and_later_event(self):
        from datetime import timedelta
        from frappe.utils import now_datetime

        frappe.set_user(self.owner)
        short = self.make_short(owner=self.owner)
        third = self.make_user("third-group-actor")
        ensure_public_account_id(third)
        hour = (now_datetime() - timedelta(hours=2)).replace(minute=0, second=0, microsecond=0)

        def like(actor, minute):
            frappe.set_user(actor)
            relation = frappe.get_doc({"doctype": "AOS Short Like", "short": short.name,
                                       "user": actor}).insert(ignore_permissions=True)
            doc = NotificationService.notify_short_like(user=self.owner, actor=actor, short_id=short.name)
            self.assertTrue(doc)
            frappe.db.set_value("AOS Notification", doc.name, "creation", hour + timedelta(minutes=minute),
                                update_modified=False)
            return doc.name, relation.name

        with patch.dict(frappe.conf, {"aos_shorts_notification_aggregation": True}), patch.object(
            NotificationService, "_deliver"
        ), patch("aos.services.notifications.service.publish_created_after_commit"), patch(
            "aos.api.notifications.notification.publish_group_state_after_commit"
        ), self._without_inbox_limits():
            first, first_like = like(self.actor, 1)
            second, _ = like(self.other, 2)
            frappe.set_user(self.owner)
            individual = list_notifications_impl(category="activity")["data"]
            self.assertEqual(individual["unread_count"], 2)
            grouped = list_notifications_impl(category="activity", grouped=1)["data"]
            self.assertEqual(grouped["unread_count"], 1)
            self.assertEqual(len(grouped["items"]), 1)
            self.assertEqual(grouped["items"][0]["id"], second)
            self.assertEqual(grouped["items"][0]["aggregation"]["actor_count"], 2)
            self.assertNotIn(self.actor, repr(grouped["items"]))
            later, _ = like(third, 3)
            frappe.set_user(self.owner)
            self.assertTrue(mark_notification_read_impl(notification_id=second, grouped=1)["ok"])
            for name in (first, second):
                self.assertEqual(int(frappe.db.get_value("AOS Notification", name, "is_read")), 1)
            self.assertEqual(int(frappe.db.get_value("AOS Notification", later, "is_read")), 0)
            # Suppress an actor before the group mutation: retained hidden rows are not consumed.
            frappe.db.delete("AOS Short Like", {"name": first_like})
            result = delete_notification_impl(notification_id=second, grouped=1)
            self.assertTrue(result["ok"], result)
            self.assertTrue(frappe.db.exists("AOS Notification", first))
            self.assertFalse(frappe.db.exists("AOS Notification", second))
            self.assertTrue(frappe.db.exists("AOS Notification", later))
            refreshed = list_notifications_impl(category="activity", grouped=1)["data"]
            self.assertEqual(refreshed["unread_count"], 1)
            self.assertEqual(refreshed["items"][0]["aggregation"]["actor_count"], 1)
            self.assertEqual(refreshed["items"][0]["id"], later)
            frappe.db.set_value("AOS Short", short.name, "audience", "only_me")
            self.assertEqual(list_notifications_impl(category="activity", grouped=1)["data"]["items"], [])
            self.assertEqual(delete_notification_impl(notification_id=later, grouped=1)["error"],
                             "NOTIFICATION_NOT_FOUND")

    def test_short_owner_preview_does_not_authorize_engagement_notifications(self):
        frappe.set_user(self.owner)
        short = self.make_short(owner=self.owner)
        for lifecycle, moderation, audience in (
            ("Published", "Approved", "only_me"), ("Draft", "Draft", "everyone"),
            ("Hidden", "Approved", "everyone"),
        ):
            frappe.db.set_value("AOS Short", short.name, {
                "lifecycle_status": lifecycle, "moderation_status": moderation, "audience": audience,
            })
            with patch("aos.services.notifications.service.NotificationService._deliver") as deliver:
                self.assertIsNone(NotificationService.notify_short_like(user=self.owner, actor=self.actor, short_id=short.name))
                deliver.assert_not_called()

    def test_short_comment_engagement_notification_relation_and_inbox_lifecycle(self):
        from aos.services.shorts import service

        frappe.set_user(self.owner)
        short = self.make_short(owner=self.owner)
        with patch.dict(frappe.conf, {"aos_shorts_engagement_notifications": True}), patch(
            "aos.services.shorts.service._rate"
        ), patch.object(NotificationService, "_deliver"), self._without_inbox_limits():
            comment = service.create_comment(short_id=short.name, comment="Comment for reaction")['data']['id']
            frappe.set_user(self.actor)
            self.assertTrue(service.like_comment(comment_id=comment)['ok'])
            self.assertTrue(service.like_comment(comment_id=comment)['ok'])
            filters = {"user": self.owner, "actor": self.actor, "type": "short_comment_like"}
            self.assertEqual(frappe.db.count("AOS Notification", filters), 1)
            notification = frappe.db.get_value("AOS Notification", filters, "name")
            frappe.set_user(self.owner)
            self.assertIn(notification, {row['id'] for row in list_notifications_impl(category="activity")['data']['items']})
            frappe.set_user(self.actor)
            self.assertTrue(service.dislike_comment(comment_id=comment)['ok'])
            frappe.set_user(self.owner)
            self.assertNotIn(notification, {row['id'] for row in list_notifications_impl(category="activity")['data']['items']})
            frappe.set_user(self.actor)
            self.assertTrue(service.like_comment(comment_id=comment)['ok'])
            self.assertEqual(frappe.db.count("AOS Notification", filters), 1)
            frappe.db.set_value("AOS Short", short.name, "audience", "only_me")
            frappe.set_user(self.owner)
            self.assertNotIn(notification, {row['id'] for row in list_notifications_impl(category="activity")['data']['items']})

    def test_comment_mentions_replies_and_repost_use_canonical_context(self):
        from aos.services.shorts import service
        from aos.services.notifications.repository import inbox_row_visible

        frappe.set_user(self.owner)
        short = self.make_short(owner=self.owner)
        with patch.dict(frappe.conf, {"aos_shorts_engagement_notifications": True}), patch(
            "aos.services.shorts.service._rate"
        ), patch.object(NotificationService, "_deliver"), self._without_inbox_limits():
            root = service.create_comment(short_id=short.name, comment="Parent")['data']['id']
            frappe.set_user(self.actor)
            target = ensure_public_account_id(self.other)
            reply = service.create_comment(short_id=short.name, parent_comment_id=root, comment="Mention in reply",
                                           mention_account_ids=[target, target])['data']['id']
            self.assertEqual(frappe.db.count("AOS Short Mention", {"comment": reply, "mentioned_account": target}), 1)
            service.repost_short(short_id=short.name)
            frappe.set_user(self.owner)
            items = list_notifications_impl(category="activity")['data']['items']
            reply_event = next(row for row in items if row['type'] == 'comment_reply')
            self.assertEqual(reply_event['payload']['comment_id'], root)
            self.assertEqual(reply_event['payload']['reply_id'], reply)
            repost = next(row for row in items if row['type'] == 'short_repost')
            frappe.set_user(self.other)
            mention = next(row for row in list_notifications_impl(category="activity")['data']['items'] if row['type'] == 'short_mention')
            self.assertEqual(mention['payload']['comment_id'], reply)
            self.assertEqual(mention['payload']['source_type'], 'reply')
            frappe.set_user(self.actor)
            service.undo_repost_short(short_id=short.name)
            service.delete_comment(comment_id=reply)
            for recipient, event in ((self.owner, reply_event), (self.owner, repost), (self.other, mention)):
                row = frappe.db.get_value("AOS Notification", event['id'], ["type", "actor", "payload"], as_dict=True)
                self.assertFalse(inbox_row_visible(recipient, row))

    def test_public_short_link_denies_blocked_authenticated_viewer(self):
        from aos.services.shorts.policy import can_view

        frappe.set_user(self.actor)
        short = self.make_short(owner=self.actor)
        self.assertTrue(can_view(short, viewer=self.owner))
        self.assertTrue(can_view(short, viewer=None))
        frappe.get_doc({"doctype": "AOS User Block", "blocker_user": self.actor,
                        "blocked_user": self.owner, "status": "Active"}).insert(ignore_permissions=True)
        self.assertFalse(can_view(short, viewer=self.owner))
        self.assertTrue(can_view(short, viewer=self.actor))

    def test_signed_delivery_preflight_is_read_only_and_requires_exact_fields(self):
        from aos.api.notifications.callback import handle_delivery_callback_impl

        payload = {"operation": "authorize_short_delivery", "job_id": "fixture-job",
                   "idempotency_key": "fixture-key", "dispatch_id": "fixture-key",
                   "dispatch_generation": 1, "dispatch_token": "fixture-token"}
        with patch("aos.api.notifications.callback.read_signed_json_callback_payload", return_value=payload), patch(
            "aos.api.notifications.callback.authorize_short_notification_delivery", return_value=False
        ) as authorize, patch("aos.api.notifications.callback.execute_callback_atomically") as mutate:
            response = handle_delivery_callback_impl()
            self.assertTrue(response["ok"])
            self.assertIs(response["data"]["allowed"], False)
            authorize.assert_called_once_with(payload)
            mutate.assert_not_called()
            payload["unexpected"] = True
            response = handle_delivery_callback_impl()
            self.assertEqual(response["error"], "DELIVERY_CALLBACK_INVALID")
            mutate.assert_not_called()

    def test_realtime_creation_rechecks_social_block_before_foreground_delivery(self):
        with patch("aos.services.notifications.realtime._after_commit") as after_commit:
            with patch("aos.services.notifications.service.NotificationService._deliver"):
                notification = NotificationService.notify_follow(
                    user=self.owner,
                    follower=self.actor,
                    dedupe_key=f"{self.prefix}:realtime-block-recheck",
                )
        self.assertTrue(notification)
        after_commit.assert_called_once()
        callback = after_commit.call_args.args[0]

        frappe.set_user(self.owner)
        with patch("aos.api.social.block.rate_limit", return_value=None):
            blocked = block_user_impl(account_id=ensure_public_account_id(self.actor))
        self.assertTrue(blocked.get("ok"), blocked)

        with patch("aos.services.notifications.realtime.frappe.publish_realtime") as publish:
            callback()
        publish.assert_not_called()

    def test_read_mutations_return_authoritative_unread_count_and_schedule_realtime_once(self):
        first = self._notify_follow(dedupe_key=f"{self.prefix}:realtime-read-one")
        second = self._notify_follow(dedupe_key=f"{self.prefix}:realtime-read-two")
        with self._without_inbox_limits():
            with patch("aos.api.notifications.notification.publish_state_after_commit") as publish_state:
                one = mark_notification_read_impl(notification_id=first.name)
                repeated = mark_notification_read_impl(notification_id=first.name)
                all_read = mark_all_notifications_read_impl()
        self.assertEqual(one["data"]["unread_count"], 1)
        self.assertEqual(repeated["data"]["unread_count"], 1)
        self.assertEqual(all_read["data"]["unread_count"], 0)
        actions = [call.kwargs["action"] for call in publish_state.call_args_list]
        self.assertEqual(actions.count("read"), 1)
        self.assertEqual(actions.count("read_all"), 1)
        self.assertEqual(int(frappe.db.get_value("AOS Notification", second.name, "is_read") or 0), 1)

    def test_duplicate_notification_retry_does_not_emit_duplicate_realtime_creation(self):
        dedupe_key = f"{self.prefix}:realtime-dedupe"
        with patch("aos.services.notifications.service.NotificationService._deliver"):
            with patch(
                "aos.services.notifications.service.publish_created_after_commit"
            ) as publish_created:
                first = NotificationService.notify_follow(
                    user=self.owner, follower=self.actor, dedupe_key=dedupe_key
                )
                second = NotificationService.notify_follow(
                    user=self.owner, follower=self.actor, dedupe_key=dedupe_key
                )
        self.assertEqual(first.name, second.name)
        publish_created.assert_called_once_with(user=self.owner, notification_id=first.name)

    def test_web_push_bootstrap_is_authenticated_strict_and_public_only(self):
        frappe.set_user("Guest")
        with self._without_push_config_limits():
            guest = get_push_config_impl()
        self.assertFalse(guest.get("ok"))

        frappe.set_user(self.owner)
        public_config = WebPushConfig(
            enabled=True,
            api_key="AOSFirebasePublicApiKey0123456789abcdef",
            auth_domain="auth.aos.example",
            project_id="aos-production-2026",
            messaging_sender_id="123456789012",
            app_id="1:123456789012:web:abcdef0123456789",
            vapid_public_key="B" + "a" * 86,
        )
        with self._without_push_config_limits():
            with patch(
                "aos.api.notifications.push_config.get_web_push_config",
                return_value=public_config,
            ):
                response = get_push_config_impl()
                unknown = get_push_config_impl(unexpected="x")
        self.assertTrue(response.get("ok"), response)
        self.assertEqual(unknown.get("error"), "INVALID_NOTIFICATION_INPUT")
        data = response["data"]
        self.assertTrue(data["enabled"])
        self.assertEqual(data["firebase"]["projectId"], "aos-production-2026")
        self.assertEqual(data["vapidPublicKey"], "B" + "a" * 86)
        serialized = repr(data).lower()
        for forbidden in ("private_key", "service_account", "callback_secret", "service_secret"):
            self.assertNotIn(forbidden, serialized)


    def test_delivery_suppression_survives_recipient_deleted_after_job_creation(self):
        notification = self._notify_follow(dedupe_key=f"{self.prefix}:deleted-recipient-race")
        job = create_notification_delivery_job(
            user=self.owner,
            event="aos_follow",
            title="New Follower",
            body="AOS User started following you",
            payload={"follower": ensure_public_account_id(self.actor)},
            notification_id=notification.name,
            delivery_kind="persistent",
            enqueue=False,
        )
        missing_user = f"{self.prefix}-deleted@example.com"
        frappe.db.set_value(
            "AOS Notification Delivery Job",
            job.name,
            "user",
            missing_user,
            update_modified=False,
        )

        with patch(
            "aos.services.notifications.delivery.complete_outbox_without_callback"
        ) as complete_outbox:
            result = dispatch_notification_delivery_job(job.name)

        self.assertEqual(result.status, "Skipped")
        self.assertEqual(result.last_error, "recipient_missing")
        self.assertTrue(result.completed_at)
        complete_outbox.assert_called_once_with(
            job_doctype="AOS Notification Delivery Job",
            job_name=job.name,
            status="skipped",
        )
        persisted = frappe.get_doc("AOS Notification Delivery Job", job.name)
        self.assertEqual(persisted.status, "Skipped")
        self.assertEqual(persisted.user, missing_user)

    def test_delivery_suppression_survives_notification_deleted_after_job_creation(self):
        notification = self._notify_follow(dedupe_key=f"{self.prefix}:deleted-notification-race")
        job = create_notification_delivery_job(
            user=self.owner,
            event="aos_follow",
            title="New Follower",
            body="AOS User started following you",
            payload={"follower": ensure_public_account_id(self.actor)},
            notification_id=notification.name,
            delivery_kind="persistent",
            enqueue=False,
        )
        frappe.db.delete("AOS Notification", {"name": notification.name})

        with patch(
            "aos.services.notifications.delivery.complete_outbox_without_callback"
        ) as complete_outbox:
            result = dispatch_notification_delivery_job(job.name)

        self.assertEqual(result.status, "Skipped")
        self.assertEqual(result.last_error, "notification_missing")
        self.assertTrue(result.completed_at)
        complete_outbox.assert_called_once_with(
            job_doctype="AOS Notification Delivery Job",
            job_name=job.name,
            status="skipped",
        )
        persisted = frappe.get_doc("AOS Notification Delivery Job", job.name)
        self.assertEqual(persisted.status, "Skipped")
        self.assertEqual(persisted.notification, notification.name)

    def test_persistent_delivery_data_includes_canonical_inbox_identity(self):
        notification = self._notify_follow(dedupe_key=f"{self.prefix}:fcm-identity")
        job = create_notification_delivery_job(
            user=self.owner,
            event="aos_follow",
            title="New Follower",
            body="AOS User started following you",
            payload={"follower": ensure_public_account_id(self.actor)},
            notification_id=notification.name,
            delivery_kind="persistent",
            enqueue=False,
        )
        import json

        data = json.loads(job.payload_json)
        self.assertEqual(data["event"], "aos_follow")
        self.assertEqual(data["notification_id"], notification.name)
        self.assertEqual(data["notification_type"], "follow")

    def test_cursor_pagination_is_stable_when_creation_timestamps_tie(self):
        docs = [
            self._notify_follow(dedupe_key=f"{self.prefix}:page:{index}")
            for index in range(3)
        ]
        same_time = "2026-08-14 10:00:00.000000"
        for doc in docs:
            frappe.db.set_value(
                "AOS Notification", doc.name, "creation", same_time, update_modified=False
            )

        with self._without_inbox_limits():
            first = list_notifications_impl(category="activity", limit=1)
            second = list_notifications_impl(
                category="activity", limit=1, before=first["data"]["next_cursor"]
            )
        self.assertTrue(first.get("ok"), first)
        self.assertTrue(second.get("ok"), second)
        self.assertNotEqual(first["data"]["items"][0]["id"], second["data"]["items"][0]["id"])

    def test_notification_dedupe_and_outbox_are_atomic_under_caller_transaction(self):
        outer = f"notification_outer_{uuid.uuid4().hex[:10]}"
        frappe.db.savepoint(outer)
        doc = NotificationService.notify_follow(
            user=self.owner,
            follower=self.actor,
            dedupe_key=f"{self.prefix}:atomic-follow",
        )
        self.assertTrue(doc)
        job = frappe.db.get_value(
            "AOS Notification Delivery Job",
            {"notification": doc.name},
            "name",
        )
        self.assertTrue(job)
        self.assertTrue(
            frappe.db.exists(
                "AOS Transactional Outbox",
                {"job_doctype": "AOS Notification Delivery Job", "job_name": job},
            )
        )
        frappe.db.rollback(save_point=outer)
        self.assertFalse(frappe.db.exists("AOS Notification", doc.name))
        self.assertFalse(frappe.db.exists("AOS Notification Delivery Job", job))
        self.assertFalse(
            frappe.db.exists(
                "AOS Transactional Outbox",
                {"job_doctype": "AOS Notification Delivery Job", "job_name": job},
            )
        )

    def test_notification_infrastructure_failure_rolls_back_only_notification_savepoint(self):
        with (
            patch(
                "aos.services.notifications.service.NotificationService._deliver",
                side_effect=RuntimeError("outbox unavailable"),
            ),
            patch("aos.services.notifications.service.frappe.log_error") as log_error,
        ):
            doc = NotificationService.notify_follow(
                user=self.owner,
                follower=self.actor,
                dedupe_key=f"{self.prefix}:failed-intent",
            )
        log_error.assert_called_once()
        self.assertIsNone(doc)
        self.assertFalse(
            frappe.db.exists(
                "AOS Notification",
                {"dedupe_key": f"{self.prefix}:failed-intent"},
            )
        )
        # The surrounding transaction remains usable after the local rollback.
        marker = self._notify_follow(dedupe_key=f"{self.prefix}:after-failure")
        self.assertTrue(marker)

    def test_duplicate_notification_retry_repairs_missing_delivery_job(self):
        dedupe_key = f"{self.prefix}:repair-missing-job"
        notification = NotificationService._create_notification(
            user=self.owner,
            type="follow",
            title="New Follower",
            body="Feature Actor started following you",
            actor=self.actor,
            payload={"follower": ensure_public_account_id(self.actor)},
            dedupe_key=dedupe_key,
        )
        self.assertTrue(notification)
        self.assertFalse(
            frappe.db.exists(
                "AOS Notification Delivery Job",
                {"notification": notification.name},
            )
        )

        retried = NotificationService.notify_follow(
            user=self.owner,
            follower=self.actor,
            dedupe_key=dedupe_key,
        )
        self.assertEqual(retried.name, notification.name)
        job = frappe.db.get_value(
            "AOS Notification Delivery Job",
            {"notification": notification.name},
            "name",
        )
        self.assertTrue(job)
        self.assertEqual(
            frappe.db.count(
                "AOS Transactional Outbox",
                {"job_doctype": "AOS Notification Delivery Job", "job_name": job},
            ),
            1,
        )

    def test_delivery_job_is_deduplicated_by_notification_identity(self):
        notification = self._notify_follow(dedupe_key=f"{self.prefix}:delivery-dedupe")
        kwargs = dict(
            user=self.owner,
            event="aos_follow",
            title="New Follower",
            body="Feature Actor started following you",
            payload={"follower": ensure_public_account_id(self.actor)},
            notification_id=notification.name,
            delivery_kind="persistent",
            enqueue=True,
        )
        first = create_notification_delivery_job(**kwargs)
        second = create_notification_delivery_job(**kwargs)
        self.assertEqual(first.name, second.name)
        self.assertEqual(
            frappe.db.count("AOS Notification Delivery Job", {"notification": notification.name}),
            1,
        )
        self.assertEqual(
            frappe.db.count(
                "AOS Transactional Outbox",
                {"job_doctype": "AOS Notification Delivery Job", "job_name": first.name},
            ),
            1,
        )

    def test_device_registration_rotation_cross_account_takeover_and_owner_only_deactivation(self):
        token_one = "fcm_test_token_one_abcdefghijklmnopqrstuvwxyz_0123456789"
        token_two = "fcm_test_token_two_abcdefghijklmnopqrstuvwxyz_0123456789"
        device_id = f"{self.prefix}-device-01"
        with self._without_device_limits():
            first = register_push_token_impl(
                token=token_one, device_type="android", device_id=device_id, registration_kind="token"
            )
            rotated = register_push_token_impl(
                token=token_two, device_type="android", device_id=device_id, registration_kind="token"
            )
        self.assertTrue(first.get("ok"), first)
        self.assertTrue(rotated.get("ok"), rotated)
        row_name = rotated["data"]["id"]
        row = frappe.db.get_value(
            "AOS Push Token", row_name, ["user", "token_hash", "is_active"], as_dict=True
        )
        self.assertEqual(row.user, self.owner)
        self.assertEqual(row.token_hash, get_token_hash(token_two))
        self.assertEqual(int(row.is_active or 0), 1)
        self.assertNotIn(token_two, repr(rotated))

        frappe.set_user(self.other)
        with self._without_device_limits():
            takeover = register_push_token_impl(
                token=token_two, device_type="android", device_id=device_id, registration_kind="token"
            )
        self.assertTrue(takeover.get("ok"), takeover)
        self.assertEqual(frappe.db.get_value("AOS Push Token", row_name, "user"), self.other)

        frappe.set_user(self.owner)
        with self._without_device_limits():
            hidden = deactivate_push_token_impl(token=token_two, registration_kind="token")
        self.assertTrue(hidden.get("ok"), hidden)
        self.assertEqual(int(frappe.db.get_value("AOS Push Token", row_name, "is_active") or 0), 1)

        frappe.set_user(self.other)
        with self._without_device_limits():
            deactivated = deactivate_push_token_impl(token=token_two, registration_kind="token")
        self.assertTrue(deactivated.get("ok"), deactivated)
        self.assertEqual(int(frappe.db.get_value("AOS Push Token", row_name, "is_active") or 0), 0)

    def test_registration_kind_is_explicit_for_token_and_fid(self):
        fid = "c1234567890abcdefghijkl"
        device_id = f"{self.prefix}-web-fid"
        with self._without_device_limits():
            registered = register_push_token_impl(
                token=fid,
                registration_kind="fid",
                device_type="web",
                device_id=device_id,
            )
        self.assertTrue(registered.get("ok"), registered)
        row_name = registered["data"]["id"]
        row = frappe.db.get_value(
            "AOS Push Token",
            row_name,
            ["token_hash", "registration_kind", "device_type", "is_active"],
            as_dict=True,
        )
        self.assertEqual(row.token_hash, get_token_hash(fid))
        self.assertEqual(row.registration_kind, "fid")
        self.assertEqual(row.device_type, "web")
        self.assertEqual(int(row.is_active or 0), 1)
        self.assertNotIn(fid, repr(registered))

        token = "fcm_canonical_token_abcdefghijklmnopqrstuvwxyz_0123456789"
        with self._without_device_limits():
            missing_kind = register_push_token_impl(
                token=token, device_type="android", device_id=f"{self.prefix}-token"
            )
            token_result = register_push_token_impl(
                token=token,
                registration_kind="token",
                device_type="android",
                device_id=f"{self.prefix}-token",
            )
        self.assertEqual(missing_kind.get("error"), "DEVICE_TOKEN_INVALID")
        self.assertTrue(token_result.get("ok"), token_result)
        self.assertEqual(
            frappe.db.get_value(
                "AOS Push Token", token_result["data"]["id"], "registration_kind"
            ),
            "token",
        )

        with self._without_device_limits():
            deactivated = deactivate_push_token_impl(token=fid, registration_kind="fid")
        self.assertTrue(deactivated.get("ok"), deactivated)
        self.assertEqual(int(frappe.db.get_value("AOS Push Token", row_name, "is_active") or 0), 0)

    def test_account_deactivation_disables_device_tokens(self):
        token = "fcm_deactivate_token_abcdefghijklmnopqrstuvwxyz_0123456789"
        with self._without_device_limits():
            registered = register_push_token_impl(
                token=token,
                device_type="android",
                device_id=f"{self.prefix}-deactivate-device",
                registration_kind="token",
            )
        self.assertTrue(registered.get("ok"), registered)
        from frappe.utils import now_datetime

        count = _deactivate_push_tokens(user=self.owner, now=now_datetime())
        self.assertEqual(count, 1)
        self.assertEqual(
            int(
                frappe.db.get_value(
                    "AOS Push Token", registered["data"]["id"], "is_active"
                )
                or 0
            ),
            0,
        )

    def test_account_deletion_cancels_pending_jobs_and_removes_device_tokens(self):
        token = "fcm_delete_token_abcdefghijklmnopqrstuvwxyz_0123456789"
        with self._without_device_limits():
            registered = register_push_token_impl(
                token=token,
                device_type="android",
                device_id=f"{self.prefix}-delete-device",
                registration_kind="token",
            )
        self.assertTrue(registered.get("ok"), registered)

        notification = self._notify_follow(dedupe_key=f"{self.prefix}:delete-job")
        job = create_notification_delivery_job(
            user=self.owner,
            event="aos_follow",
            title="New Follower",
            body="Feature Actor started following you",
            payload={"follower": ensure_public_account_id(self.actor)},
            notification_id=notification.name,
            delivery_kind="persistent",
            enqueue=True,
        )
        frappe.set_user("Administrator")
        from frappe.utils import now_datetime

        cancelled = _cancel_notification_delivery_jobs(user=self.owner, now=now_datetime())
        removed = _remove_push_tokens(user=self.owner)
        self.assertGreaterEqual(cancelled, 1)
        self.assertGreaterEqual(removed, 1)
        self.assertEqual(frappe.db.get_value("AOS Notification Delivery Job", job.name, "status"), "Cancelled")
        self.assertFalse(frappe.db.exists("AOS Push Token", registered["data"]["id"]))


