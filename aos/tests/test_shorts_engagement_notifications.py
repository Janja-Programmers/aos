"""Engagement notification authorization, producer contracts and opt-in."""
from __future__ import annotations

from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import MagicMock, patch

from aos.services.notifications.contracts import canonical_event, validate_persistent_payload
from aos.services.notifications.service import NotificationService
from aos.services.shorts import engagement_notifications, notification_policy
from aos.services.shorts.constants import REUSE_SEGMENT, REUSE_SIDE_BY_SIDE

SHORT = "SHR-" + "A" * 20
SOURCE = "SHR-" + "B" * 20
COMMENT = "SHC-" + "A" * 20
REPLY = "SHC-" + "B" * 20
ACCOUNT = "ACC-" + "A" * 20
OWNER = "owner@example.invalid"
ACTOR = "actor@example.invalid"


class TestShortsEngagementNotifications(TestCase):
    def short(self, **overrides):
        return SimpleNamespace(**({
            "name": SHORT, "owner": OWNER, "audience": "everyone",
            "lifecycle_status": "Published", "moderation_status": "Background Pending",
            "processing_status": "Ready", "source_short": None, "reuse_type": None,
        } | overrides))

    def comment(self, **overrides):
        return SimpleNamespace(**({"name": COMMENT, "short": SHORT, "user": OWNER, "parent_comment": None} | overrides))

    def check(self, kind, payload, *, short=None, source=None, comments=None, enabled=True,
              exists=True, blocked=False, denied=None, user=OWNER, actor=ACTOR):
        short = short or self.short()
        comments = comments or {COMMENT: self.comment()}
        with (
            patch.object(notification_policy.frappe, "db", new_callable=MagicMock) as db,
            patch.object(notification_policy, "engagement_notifications_enabled", return_value=enabled),
            patch.object(notification_policy, "creator_is_available", return_value=True),
            patch.object(notification_policy, "is_blocked_between", return_value=blocked),
            patch.object(notification_policy, "can_view", side_effect=lambda row, viewer: row.audience != "only_me" and (row.name, viewer) != denied),
            patch.object(notification_policy, "public_account_id_for_user", return_value=ACCOUNT),
            patch("aos.services.shorts.comment_reactions.authorized_comment", side_effect=lambda cid, viewer: comments[cid]),
        ):
            db.get_value.side_effect = lambda _dt, sid, *_args, **_kwargs: {SHORT: short, SOURCE: source}.get(sid)
            db.exists.return_value = exists
            return notification_policy.suppression_reason(user=user, actor=actor, notification_type=kind, payload=payload)

    def test_comment_like_requires_active_like_and_both_viewers(self):
        data = {"short_id": SHORT, "comment_id": COMMENT}
        self.assertIsNone(self.check("short_comment_like", data))
        for overrides in ({"exists": False}, {"enabled": False}, {"blocked": True},
                          {"denied": (SHORT, ACTOR)}, {"user": "wrong@example.invalid"},
                          {"short": self.short(audience="only_me")},
                          {"comments": {COMMENT: self.comment(short=SOURCE)}}):
            with self.subTest(overrides=overrides):
                self.assertIsNotNone(self.check("short_comment_like", data, **overrides))
        self.assertIsNotNone(self.check("short_comment_like", {"short_id": SHORT}))

    def test_comment_and_reply_mentions_require_matching_relation_and_author(self):
        for parent, source_type in ((None, "comment"), (COMMENT, "reply")):
            target = self.comment(name=REPLY, user=ACTOR, parent_comment=parent)
            data = {"short_id": SHORT, "comment_id": REPLY, "source_type": source_type}
            opts = {"comments": {REPLY: target}}
            self.assertIsNone(self.check("short_mention", data, **opts))
            self.assertIsNotNone(self.check("short_mention", data, exists=False, **opts))
            self.assertIsNotNone(self.check("short_mention", data, enabled=False, **opts))
            self.assertIsNotNone(self.check("short_mention", {**data, "source_type": "caption"}, **opts))
            self.assertIsNotNone(self.check("short_mention", data, actor="other@example.invalid", **opts))

    def test_exact_reply_context_is_bound_to_parent_author_and_short(self):
        data = {"short_id": SHORT, "comment_id": COMMENT, "reply_id": REPLY}
        reply = self.comment(name=REPLY, user=ACTOR, parent_comment=COMMENT)
        self.assertIsNone(self.check("comment_reply", data, comments={COMMENT: self.comment(), REPLY: reply}))
        for changed in ({"parent_comment": None}, {"short": SOURCE}, {"user": OWNER}):
            invalid = self.comment(name=REPLY, **({"user": ACTOR, "parent_comment": COMMENT} | changed))
            self.assertIsNotNone(self.check("comment_reply", data, comments={COMMENT: self.comment(), REPLY: invalid}))
        self.assertIsNotNone(self.check("comment_reply", data))  # deleted or missing reply
        self.assertIsNone(self.check("comment_reply", {"comment_id": COMMENT}))  # older payload
        self.assertIsNone(self.check("short_comment", {"short_id": SHORT, "comment_id": COMMENT}, comments={COMMENT: self.comment(user=ACTOR)}))
        self.assertIsNotNone(self.check("short_comment", {"short_id": SHORT, "comment_id": COMMENT}))

    def test_repost_requires_current_relation(self):
        self.assertIsNone(self.check("short_repost", {"short_id": SHORT}))
        self.assertIsNotNone(self.check("short_repost", {"short_id": SHORT}, exists=False))
        self.assertIsNotNone(self.check("short_repost", {"short_id": SHORT}, short=self.short(audience="only_me")))

    def test_reuse_checks_both_shorts_and_actual_relationship(self):
        for kind, reuse_type in (("short_duet", REUSE_SIDE_BY_SIDE), ("short_stitch", REUSE_SEGMENT)):
            short = self.short(owner=ACTOR, source_short=SOURCE, reuse_type=reuse_type)
            source = self.short(name=SOURCE)
            data = {"short_id": SHORT, "source_short_id": SOURCE}
            self.assertIsNone(self.check(kind, data, short=short, source=source))
            for denied in ((SHORT, OWNER), (SOURCE, ACTOR)):
                self.assertIsNotNone(self.check(kind, data, short=short, source=source, denied=denied))
            self.assertIsNotNone(self.check(kind, data, short=short, source=self.short(name=SOURCE, lifecycle_status="Hidden")))
            self.assertIsNotNone(self.check(kind, data, short=short, source=self.short(name=SOURCE, owner=ACTOR)))
            self.assertIsNotNone(self.check(kind, data, short=self.short(owner=ACTOR, source_short=SOURCE, reuse_type="invalid"), source=source))
            self.assertIsNotNone(self.check(kind, data, short=short, source=source, blocked=True))

    def test_producers_use_canonical_contracts_and_stable_dedupe(self):
        with (
            patch.object(NotificationService, "notify") as notify,
            patch.object(NotificationService, "_display_name", return_value="Test actor"),
            patch("aos.services.notifications.service.public_account_id_for_user", return_value=ACCOUNT),
        ):
            NotificationService.notify_comment_like(user=OWNER, actor=ACTOR, short_id=SHORT, comment_id=COMMENT)
            NotificationService.notify_comment_like(user=OWNER, actor=ACTOR, short_id=SHORT, comment_id=COMMENT)
            NotificationService.notify_short_repost(user=OWNER, actor=ACTOR, short_id=SHORT)
            NotificationService.notify_short_reuse(user=OWNER, actor=ACTOR, short_id=SHORT, source_short_id=SOURCE, reuse_type=REUSE_SIDE_BY_SIDE)
            NotificationService.notify_short_reuse(user=OWNER, actor=ACTOR, short_id=SHORT, source_short_id=SOURCE, reuse_type=REUSE_SEGMENT)
            NotificationService.notify_short_reuse(user=OWNER, actor=ACTOR, short_id=SHORT, source_short_id=SOURCE, reuse_type="invalid")
            self.assertEqual(notify.call_count, 5)
            self.assertEqual(notify.call_args_list[0].kwargs["dedupe_key"], notify.call_args_list[1].kwargs["dedupe_key"])
            for call in notify.call_args_list:
                args = call.kwargs
                self.assertEqual(canonical_event(args["type"]), args["event"])
                self.assertEqual(validate_persistent_payload(args["type"], args["payload"]), args["payload"])

    def test_mention_and_reuse_producers_respect_activation_and_self(self):
        row = self.comment(user=ACTOR)
        short = self.short(owner=ACTOR, source_short=SOURCE, reuse_type=REUSE_SIDE_BY_SIDE)
        with (
            patch.object(engagement_notifications, "engagement_notifications_enabled", return_value=False) as enabled,
            patch.object(engagement_notifications, "resolve_account_reference", return_value=OWNER) as resolve,
            patch.object(engagement_notifications.frappe, "db", new_callable=MagicMock) as db,
            patch.object(NotificationService, "notify_short_mention") as mention,
            patch.object(NotificationService, "notify_short_reuse") as reuse,
        ):
            engagement_notifications.notify_comment_mentions(row, [ACCOUNT])
            engagement_notifications.notify_reuse_publication(short)
            resolve.assert_not_called()
            db.get_value.assert_not_called()
            enabled.return_value = True
            db.get_value.return_value = OWNER
            engagement_notifications.notify_comment_mentions(row, [ACCOUNT])
            engagement_notifications.notify_reuse_publication(short)
            mention.assert_called_once()
            reuse.assert_called_once()
            resolve.return_value = ACTOR
            db.get_value.return_value = ACTOR
            engagement_notifications.notify_comment_mentions(row, [ACCOUNT])
            engagement_notifications.notify_reuse_publication(short)
            self.assertEqual(mention.call_count, 1)
            self.assertEqual(reuse.call_count, 1)
