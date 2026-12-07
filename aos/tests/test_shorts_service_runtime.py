from __future__ import annotations

import uuid
from unittest.mock import patch

import frappe
from frappe.tests.utils import FrappeTestCase

from aos.services.shorts import service
from aos.services.shorts.identity import short_view_identity_key
from aos.services.analytics_service import AnalyticsService
from aos.services.accounts.identity import public_account_id_for_user
from aos.tests.feature_test_helpers import AOSFeatureTestMixin


class TestShortsServiceRuntime(AOSFeatureTestMixin, FrappeTestCase):
    """Focused runtime regressions for Shorts state and durable playback events."""

    def setUp(self):
        self.prefix = f"shorts-runtime-{uuid.uuid4().hex[:10]}"
        self.created_users: list[str] = []
        self.created_short_names: list[str] = []
        frappe.set_user("Administrator")

    def tearDown(self):
        frappe.set_user("Administrator")
        self.restore_localization_test_state()
        super().tearDown()

    def _published_short(self, label: str = "creator"):
        user = self.make_user(label)
        frappe.set_user(user)
        short = self.make_short(owner=user)
        short.reload()
        self.assertEqual(short.owner, user)
        return user, short

    def test_profile_shorts_returns_only_viewer_visible_published_target_content(self):
        target = self.make_user("profile-target")
        viewer = self.make_user("profile-viewer")

        frappe.set_user(target)
        public_short = self.make_short(owner=target)
        private_short = self.make_short(owner=target)
        private_short.audience = "only_me"
        private_short.save(ignore_permissions=True)
        draft_short = self.make_short(owner=target)
        draft_short.lifecycle_status = "Draft"
        draft_short.moderation_status = "Draft"
        draft_short.save(ignore_permissions=True)

        frappe.set_user(viewer)
        unrelated = self.make_short(owner=viewer)
        with patch("aos.services.shorts.service._rate"):
            response = service.profile_shorts(
                account_id=public_account_id_for_user(target),
                limit=20,
            )

        self.assertTrue(response.get("ok"), response)
        self.assertEqual(response["data"]["account_id"], public_account_id_for_user(target))
        ids = [item["id"] for item in response["data"]["items"]]
        self.assertEqual(ids, [public_short.name])
        self.assertNotIn(private_short.name, ids)
        self.assertNotIn(draft_short.name, ids)
        self.assertNotIn(unrelated.name, ids)
        self.assertNotIn("lifecycle_status", response["data"]["items"][0])
        self.assertIsNone(response["data"]["next_cursor"])

    def test_profile_likes_counts_only_published_approved_ready_everyone_shorts(self):
        creator = self.make_user("likes-owner")
        viewer = self.make_user("likes-viewer")
        creator_id = public_account_id_for_user(creator)
        other_id = public_account_id_for_user(viewer)

        frappe.set_user(creator)
        public_video = self.make_short(owner=creator)
        public_photo = frappe.get_doc({
            "doctype": "AOS Short", "content_type": "Photo",
            "lifecycle_status": "Published", "moderation_status": "Approved",
            "processing_status": "Not Required", "audience": "everyone",
            "caption": "Public test photo",
        }).insert(ignore_permissions=True)
        self._track_created("created_short_names", public_photo.name)
        restricted = self.make_short(owner=creator)
        restricted.audience = "followers"
        restricted.save(ignore_permissions=True)
        private = self.make_short(owner=creator)
        private.audience = "only_me"
        private.save(ignore_permissions=True)
        draft = self.make_short(owner=creator)
        draft.lifecycle_status = "Draft"
        draft.moderation_status = "Draft"
        draft.save(ignore_permissions=True)
        rejected = self.make_short(owner=creator)
        rejected.lifecycle_status = "Rejected"
        rejected.moderation_status = "Rejected"
        rejected.save(ignore_permissions=True)
        unready = self.make_short(owner=creator)
        unready.lifecycle_status = "Processing"
        unready.processing_status = "Queued"
        unready.moderation_status = "Pending"
        unready.save(ignore_permissions=True)
        for short, count in ((public_video, 8), (public_photo, 11), (restricted, 7),
                             (private, 4), (draft, 100), (rejected, 40), (unready, 20)):
            frappe.db.set_value("AOS Short", short.name, "like_count", count,
                                update_modified=False)

        with patch("aos.services.shorts.service._rate"):
            frappe.set_user(creator)
            owner = service.get_profile_likes(account_id=creator_id)
            frappe.set_user(viewer)
            other = service.get_profile_likes(account_id=creator_id)
            empty = service.get_profile_likes(account_id=other_id)

        expected = {"account_id": creator_id, "total_likes": 19, "total_shorts": 2}
        self.assertEqual(owner["data"], expected)
        self.assertEqual(other["data"], expected)
        self.assertEqual(empty["data"], {"account_id": other_id, "total_likes": 0, "total_shorts": 0})

    def test_profile_likes_denies_blocked_and_unavailable_profiles(self):
        from aos.services.shorts.errors import ShortsNotFoundError, ShortsPermissionError
        owner = self.make_user("likes-protected")
        viewer = self.make_user("likes-stranger")
        account_id = public_account_id_for_user(owner)
        frappe.set_user(viewer)
        blocked = {owner: {"is_blocked": True, "can_view_profile": False}}
        with patch("aos.services.shorts.service._rate"), patch(
            "aos.services.social.serializers.relationship_map", return_value=blocked
        ):
            with self.assertRaises(ShortsNotFoundError):
                service.get_profile_likes(account_id=account_id)
        with patch("aos.services.shorts.service._rate"), patch(
            "aos.services.shorts.policy.creator_is_available", return_value=False
        ):
            with self.assertRaises(ShortsNotFoundError):
                service.get_profile_likes(account_id=account_id)
        with patch("aos.services.shorts.service._rate"):
            with self.assertRaises(ShortsNotFoundError):
                service.get_profile_likes(account_id="ACC-AAAAAAAAAAAAAAAAAAAA")
        frappe.set_user("Guest")
        with self.assertRaises(ShortsPermissionError):
            service.get_profile_likes(account_id=account_id)

    def test_list_short_likes_keyset_and_public_account_projection(self):
        from aos.services.shorts.errors import ShortsCursorError

        owner, short = self._published_short("list-likes-owner")
        first = self.make_user("list-likes-first")
        second = self.make_user("list-likes-second")
        other = self.make_short(owner=owner)
        liked_at = "2026-01-01 00:00:00"
        for user in (first, second, owner):
            frappe.set_user(user)
            like = frappe.get_doc({
                "doctype": "AOS Short Like", "short": short.name, "user": user,
            }).insert(ignore_permissions=True)
            frappe.db.set_value("AOS Short Like", like.name, "creation", liked_at, update_modified=False)
        frappe.set_user(owner)
        frappe.get_doc({
            "doctype": "AOS Follow", "follower_user": owner, "following_user": first,
        }).insert(ignore_permissions=True)
        frappe.db.set_value("AOS Profile", {"user": first}, "is_verified", 1)
        expected = frappe.get_all("AOS Short Like", filters={"short": short.name},
                                  fields=["user"], order_by="creation desc, name desc")
        with patch("aos.services.shorts.service._rate"):
            from aos.api.v1.shorts import list_short_likes

            page = list_short_likes(short_id=short.name, limit=1)["data"]
            self.assertEqual(page["like_count"], 3)
            items = list(page["items"])
            cursor = page["next_cursor"]
            self.assertTrue(cursor)
            with self.assertRaises(ShortsCursorError):
                service.list_short_likes(short_id=other.name, cursor=cursor)
            with self.assertRaises(ShortsCursorError):
                service.list_short_likes(short_id=short.name, cursor="!" + cursor[1:])
            frappe.set_user(first)
            with self.assertRaises(ShortsCursorError):
                service.list_short_likes(short_id=short.name, cursor=cursor)
            frappe.set_user(owner)
            for _ in range(2):
                page = service.list_short_likes(short_id=short.name, limit=1, cursor=cursor)["data"]
                items.extend(page["items"])
                cursor = page["next_cursor"]
            self.assertIsNone(cursor)
            self.assertEqual([row["account_id"] for row in items],
                             [public_account_id_for_user(row.user) for row in expected])
            first_item = next(row for row in items if row["account_id"] == public_account_id_for_user(first))
            self.assertTrue(first_item["is_following"])
            self.assertTrue(first_item["is_verified"])
            self.assertEqual(set(first_item), {
                "account_id", "display_name", "username", "avatar", "is_verified", "liked_at",
                "is_self", "is_following", "is_followed_by", "is_friend", "relationship_status",
                "action_label", "can_follow", "can_view_profile",
            })
            self.assertNotIn(first, str(items))
            frappe.set_user(second)
            service.unlike_short(short_id=short.name)
            frappe.set_user(owner)
            refreshed = service.list_short_likes(short_id=short.name)["data"]
            self.assertEqual(refreshed["like_count"], 2)
            self.assertNotIn(public_account_id_for_user(second), [row["account_id"] for row in refreshed["items"]])

    def test_list_short_likes_filters_blocked_and_unavailable_accounts_before_pagination(self):
        owner, short = self._published_short("list-likes-filter-owner")
        viewer = self.make_user("list-likes-filter-viewer")
        outgoing = self.make_user("list-likes-blocked-out")
        incoming = self.make_user("list-likes-blocked-in")
        disabled = self.make_user("list-likes-disabled")
        suspended = self.make_user("list-likes-suspended")
        for user in (owner, outgoing, incoming, disabled, suspended, viewer):
            frappe.set_user(user)
            frappe.get_doc({
                "doctype": "AOS Short Like", "short": short.name, "user": user,
            }).insert(ignore_permissions=True)
        frappe.set_user("Administrator")
        frappe.db.set_value("User", disabled, "enabled", 0)
        frappe.db.set_value("AOS Profile", {"user": suspended}, "account_status", "Suspended")
        for blocker, blocked in ((viewer, outgoing), (incoming, viewer)):
            frappe.set_user(blocker)
            frappe.get_doc({
                "doctype": "AOS User Block", "blocker_user": blocker, "blocked_user": blocked,
                "status": "Active", "reason": "Short likes visibility test",
            }).insert(ignore_permissions=True)
        frappe.set_user(viewer)
        with patch("aos.services.shorts.service._rate"):
            first = service.list_short_likes(short_id=short.name, limit=1)["data"]
            self.assertTrue(first["next_cursor"])
            second = service.list_short_likes(short_id=short.name, limit=1, cursor=first["next_cursor"])["data"]
            self.assertIsNone(second["next_cursor"])
        self.assertEqual({row["account_id"] for row in first["items"] + second["items"]},
                         {public_account_id_for_user(owner), public_account_id_for_user(viewer)})
        self.assertEqual(first["like_count"], 6)

    def test_list_short_likes_enforces_current_short_visibility_and_read_only_contract(self):
        from aos.services.shorts.errors import ShortsError, ShortsNotFoundError, ShortsPermissionError
        from aos.api.v1.shorts import list_short_likes

        owner, short = self._published_short("list-likes-access-owner")
        viewer = self.make_user("list-likes-access-viewer")
        frappe.set_user(viewer)
        with patch("aos.services.shorts.service._rate"):
            empty = service.list_short_likes(short_id=short.name)["data"]
            self.assertEqual(empty["items"], [])
            self.assertIsNone(empty["next_cursor"])
            self.assertEqual(empty["like_count"], 0)
            self.assertFalse(list_short_likes(short_id=short.name, user=owner)["ok"])
            for invalid in (0, -1, 51, True, 2.5, "bad"):
                with self.assertRaises(ShortsError):
                    service.list_short_likes(short_id=short.name, limit=invalid)
            for audience in ("followers", "friends", "only_me"):
                frappe.db.set_value("AOS Short", short.name, "audience", audience)
                with self.assertRaises(ShortsNotFoundError):
                    service.list_short_likes(short_id=short.name)
            frappe.db.set_value("AOS Short", short.name, "audience", "followers")
            frappe.get_doc({
                "doctype": "AOS Follow", "follower_user": viewer, "following_user": owner,
            }).insert(ignore_permissions=True)
            self.assertTrue(service.list_short_likes(short_id=short.name)["ok"])
            frappe.db.set_value("AOS Short", short.name, "audience", "everyone")
            frappe.get_doc({
                "doctype": "AOS User Block", "blocker_user": viewer, "blocked_user": owner,
                "status": "Active", "reason": "Short likes creator block test",
            }).insert(ignore_permissions=True)
            with self.assertRaises(ShortsNotFoundError):
                service.list_short_likes(short_id=short.name)
            frappe.set_user(owner)
            frappe.db.set_value("AOS Short", short.name, "lifecycle_status", "Draft")
            self.assertTrue(service.list_short_likes(short_id=short.name)["ok"])
            frappe.db.set_value("AOS Short", short.name, "lifecycle_status", "Deleted")
            with self.assertRaises(ShortsNotFoundError):
                service.list_short_likes(short_id=short.name)
            frappe.set_user("Guest")
            with self.assertRaises(ShortsPermissionError):
                service.list_short_likes(short_id=short.name)

    def test_public_profile_reposts_are_scoped_to_profile_owner_and_visibility(self):
        target = self.make_user("reposter")
        creator = self.make_user("repost-creator")
        viewer = self.make_user("repost-viewer")
        frappe.set_user(creator)
        public_short = self.make_short(owner=creator)
        private_short = self.make_short(owner=creator)

        # Reposts must originate from a visible Short. Preserve a valid
        # historical repost, then revoke its public visibility to exercise
        # filtering of existing relationships rather than an invalid insert.
        frappe.set_user(target)
        for short in (public_short, private_short):
            frappe.get_doc({
                "doctype": "AOS Short Repost", "short": short.name, "user": target,
            }).insert(ignore_permissions=True)

        frappe.set_user(creator)
        private_short.audience = "only_me"
        private_short.save(ignore_permissions=True)
        self.assertTrue(frappe.db.exists(
            "AOS Short Repost", {"short": private_short.name, "user": target},
        ))

        frappe.set_user(viewer)
        # A new repost of an already-private Short must still fail closed.
        with self.assertRaises(frappe.ValidationError):
            frappe.get_doc({
                "doctype": "AOS Short Repost", "short": private_short.name, "user": viewer,
            }).insert(ignore_permissions=True)
        unrelated = self.make_short(owner=viewer)
        frappe.get_doc({
            "doctype": "AOS Short Repost", "short": unrelated.name, "user": viewer,
        }).insert(ignore_permissions=True)
        with patch("aos.services.shorts.service._rate"):
            response = service.profile_shorts(
                account_id=public_account_id_for_user(target),
                collection="reposted", limit=10,
            )
        self.assertTrue(response.get("ok"), response)
        ids = [item["id"] for item in response["data"]["items"]]
        self.assertEqual(ids, [public_short.name])
        self.assertNotIn(private_short.name, ids)
        self.assertNotIn(unrelated.name, ids)
        self.assertNotIn("lifecycle_status", response["data"]["items"][0])

        with patch("aos.services.shorts.service._rate"):
            with self.assertRaises(service.ShortsError):
                service.profile_shorts(
                    account_id=public_account_id_for_user(target), collection="liked",
                )

        frappe.get_doc({
            "doctype": "AOS User Block", "blocker_user": viewer,
            "blocked_user": target, "status": "Active",
            "reason": "Profile repost visibility test",
        }).insert(ignore_permissions=True)
        with patch("aos.services.shorts.service._rate"):
            with self.assertRaises(service.ShortsNotFoundError):
                service.profile_shorts(
                    account_id=public_account_id_for_user(target), collection="reposted",
                )

    def test_private_download_media_url_requires_correct_short_attachment(self):
        from unittest.mock import MagicMock
        from aos.services.media.media_service import MediaService, MediaPermissionError

        owner, short = self._published_short("media-owner")
        viewer = self.make_user("media-viewer")
        rendition = self.make_media(
            owner=owner, purpose="short_download", filename="AOS.mp4",
            content_type="video/mp4", visibility="Private",
        )
        short.allow_downloads = 1
        short.download_media = rendition.name
        short.save(ignore_permissions=True)
        signer = MagicMock()
        signer.presigned_get_url.return_value = "https://media.example.test/signed.mp4"
        signer.stat_object.return_value = type("Stat", (), {"size": 1024, "content_type": "video/mp4", "etag": "etag"})()
        media_service = MediaService(storage=signer)
        with patch.object(media_service, "get_media_doc", return_value=type("Media", (), {
            "purpose": "short_download", "visibility": "Private", "owner_user": owner,
            "attached_doctype": "AOS Short", "attached_name": short.name,
            "status": "Attached", "bucket": "private", "object_key": f"shorts/downloads/{short.name}/brand-v2/test/AOS.mp4",
            "content_type": "video/mp4", "size_bytes": 1024, "etag": "etag", "derived_from_media": short.playback_media,
        })()):
            url = media_service.get_authorized_short_download_url(
                short_id=short.name, user=viewer, expiry_minutes=60,
            )
            self.assertEqual(url, "https://media.example.test/signed.mp4")
            signer.presigned_get_url.assert_called_once_with(
                "private", f"shorts/downloads/{short.name}/brand-v2/test/AOS.mp4", expiry_minutes=10,
                attachment_filename=f"AOS-{short.name}.mp4",
            )
            with self.assertRaises(MediaPermissionError):
                media_service.get_authorized_short_download_url(
                    short_id=short.name, user="Guest",
                )

        with patch.object(media_service, "get_media_doc", return_value=type("Media", (), {
            "purpose": "short_download", "visibility": "Private", "owner_user": owner,
            "attached_doctype": "AOS Short", "attached_name": "SHR-WRONG",
            "status": "Attached", "bucket": "private", "object_key": f"shorts/downloads/{short.name}/brand-v2/test/AOS.mp4",
            "content_type": "video/mp4", "size_bytes": 1024, "etag": "etag", "derived_from_media": short.playback_media,
        })()):
            with self.assertRaises(MediaPermissionError):
                media_service.get_authorized_short_download_url(
                    short_id=short.name, user=viewer,
                )

    def test_outdated_download_rendition_queues_refresh_without_grant(self):
        from types import SimpleNamespace
        from unittest.mock import MagicMock
        from aos.services.media.media_service import MediaService

        owner, short = self._published_short("download-refresh-owner")
        short.playback_media = self.make_media(owner=owner, purpose="short_video_playback", filename="play.mp4", content_type="video/mp4").name
        rendition = self.make_media(
            owner=owner, purpose="short_download", filename="AOS.mp4",
            content_type="video/mp4", visibility="Private",
        )
        frappe.db.set_value("AOS Media Object", rendition.name, {
            "attached_doctype": "AOS Short", "attached_name": short.name,
            "attached_field": "download_media", "status": "Attached", "derived_from_media": short.playback_media,
        })
        short.download_media = rendition.name
        short.save(ignore_permissions=True)
        storage = MagicMock()
        with (
            patch("aos.services.shorts.service._rate"),
            patch("aos.services.shorts.processing.enqueue_processing_job", return_value=SimpleNamespace(name="job-refresh")) as enqueue,
            patch("aos.services.shorts.service._record_download_grant") as grant,
            patch.object(MediaService, "storage", new=storage),
        ):
            result = service.download_short(short_id=short.name, idempotency_key="qa-refresh")
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["data"]["status"], "Processing")
        enqueue.assert_called_once()
        grant.assert_not_called()
        storage.stat_object.assert_not_called()
        storage.presigned_get_url.assert_not_called()
        self.assertEqual(frappe.db.get_value("AOS Short", short.name, "download_media"), rendition.name)

    def test_missing_current_download_regenerates_without_grant(self):
        from types import SimpleNamespace
        from unittest.mock import MagicMock
        from aos.services.media.media_service import MediaService
        from aos.services.storage.base import StorageNotFoundError

        owner, short = self._published_short("missing-download")
        short.playback_media = self.make_media(owner=owner, purpose="short_video_playback", filename="play.mp4", content_type="video/mp4").name
        rendition = self.make_media(owner=owner, purpose="short_download", filename="AOS.mp4", content_type="video/mp4", visibility="Private")
        frappe.db.set_value("AOS Media Object", rendition.name, {
            "object_key": f"shorts/downloads/{short.name}/brand-v2/test/AOS.mp4",
            "attached_doctype": "AOS Short", "attached_name": short.name,
            "attached_field": "download_media", "status": "Attached", "derived_from_media": short.playback_media,
        })
        short.download_media = rendition.name
        short.save(ignore_permissions=True)
        storage = MagicMock()
        storage.stat_object.side_effect = StorageNotFoundError("missing")
        with (
            patch("aos.services.shorts.service._rate"),
            patch.object(MediaService, "storage", new=storage),
            patch("aos.services.shorts.processing.enqueue_processing_job", return_value=SimpleNamespace(name="job-regenerate")) as enqueue,
            patch("aos.services.shorts.service._record_download_grant") as grant,
        ):
            result = service.download_short(short_id=short.name, idempotency_key="qa-missing")
        self.assertEqual(result["data"]["processing_job_id"], "job-regenerate")
        enqueue.assert_called_once()
        grant.assert_not_called()
        storage.presigned_get_url.assert_not_called()
        self.assertEqual(frappe.db.get_value("AOS Short", short.name, "download_media"), rendition.name)

    def test_download_storage_outage_is_not_a_regeneration(self):
        from aos.services.media.media_service import MediaStorageError

        owner, short = self._published_short("storage-outage")
        rendition = self.make_media(owner=owner, purpose="short_download", filename="AOS.mp4", content_type="video/mp4", visibility="Private")
        frappe.db.set_value("AOS Media Object", rendition.name, "object_key", f"shorts/downloads/{short.name}/brand-v2/test/AOS.mp4")
        short.download_media = rendition.name
        short.save(ignore_permissions=True)
        with (
            patch("aos.services.shorts.service._rate"),
            patch("aos.services.media.media_service.MediaService.get_authorized_short_download_url", side_effect=MediaStorageError("unavailable")),
            patch("aos.services.shorts.processing.enqueue_processing_job") as enqueue,
            patch("aos.services.shorts.service._record_download_grant") as grant,
        ):
            with self.assertRaises(service.ShortsError) as raised:
                service.download_short(short_id=short.name, idempotency_key="qa-outage")
        self.assertEqual(raised.exception.http_status, 503)
        enqueue.assert_not_called()
        grant.assert_not_called()

    def test_non_owner_download_grant_is_idempotent_after_scoped_authorization(self):
        owner, short = self._published_short("download-owner")
        viewer = self.make_user("download-viewer")
        # Simulates a finished private rendition. URL signing is tested
        # separately against the Media owner's permission boundary.
        short.allow_downloads = 1
        rendition = self.make_media(
            owner=owner, purpose="short_download", filename="AOS.mp4",
            content_type="video/mp4", visibility="Private",
        )
        frappe.db.set_value("AOS Media Object", rendition.name, "object_key", f"shorts/downloads/{short.name}/brand-v2/test/AOS.mp4")
        short.download_media = rendition.name
        short.save(ignore_permissions=True)
        frappe.set_user(viewer)
        with (
            patch("aos.services.shorts.service._rate"),
            patch(
                "aos.services.media.media_service.MediaService.get_authorized_short_download_url",
                return_value="https://media.example.test/AOS.mp4",
            ) as signer,
        ):
            first = service.download_short(short_id=short.name, idempotency_key="qa-replay")
            second = service.download_short(short_id=short.name, idempotency_key="qa-replay")
        self.assertTrue(first["ok"], first)
        self.assertEqual(second["data"]["status"], "Ready")
        self.assertEqual(first["data"]["url"], "https://media.example.test/AOS.mp4")
        self.assertEqual(first["data"]["delivery"], "attachment")
        self.assertEqual(signer.call_count, 2)
        self.assertEqual(frappe.db.get_value("AOS Short", short.name, "download_count"), 1)

        short.reload()
        short.allow_downloads = 0
        short.save(ignore_permissions=True)
        with patch("aos.services.shorts.service._rate"):
            with self.assertRaises(service.ShortsPermissionError):
                service.download_short(short_id=short.name, idempotency_key="qa-denied")
        self.assertEqual(frappe.db.get_value("AOS Short", short.name, "download_count"), 1)

    def test_profile_shorts_honours_follow_audience_and_block_policy(self):
        target = self.make_user("profile-follow-target")
        viewer = self.make_user("profile-follow-viewer")

        frappe.set_user(target)
        followers_short = self.make_short(owner=target)
        followers_short.audience = "followers"
        followers_short.save(ignore_permissions=True)

        frappe.set_user(viewer)
        with patch("aos.services.shorts.service._rate"):
            before_follow = service.profile_shorts(
                account_id=public_account_id_for_user(target), limit=20
            )
        self.assertEqual(before_follow["data"]["items"], [])

        frappe.get_doc(
            {
                "doctype": "AOS Follow",
                "following_user": target,
                "follower_user": viewer,
            }
        ).insert(ignore_permissions=True)
        with patch("aos.services.shorts.service._rate"):
            after_follow = service.profile_shorts(
                account_id=public_account_id_for_user(target), limit=20
            )
        self.assertEqual(
            [item["id"] for item in after_follow["data"]["items"]],
            [followers_short.name],
        )

        frappe.get_doc(
            {
                "doctype": "AOS User Block",
                "blocker_user": viewer,
                "blocked_user": target,
                "status": "Active",
                "reason": "Shorts profile visibility test",
            }
        ).insert(ignore_permissions=True)
        with patch("aos.services.shorts.service._rate"):
            blocked = service.profile_shorts(
                account_id=public_account_id_for_user(target), limit=20
            )
        self.assertEqual(blocked["data"]["items"], [])

    def test_published_content_edit_requires_fresh_moderation(self):
        user, short = self._published_short()
        prior_generation = int(short.moderation_generation or 0)
        prior_revision = int(short.revision or 0)

        with (
            patch("aos.services.shorts.service._rate"),
            patch("aos.services.shorts.service.classify_short"),
            patch("aos.services.shorts.serializers.MediaService.get_url", return_value="https://media.example.test/draft.mp4"),
        ):
            response = service.update_short(
                short_id=short.name,
                version=str(short.modified),
                caption="Updated content requiring a new moderation decision",
            )

        self.assertTrue(response.get("ok"), response)
        short.reload()
        self.assertEqual(short.lifecycle_status, "Draft")
        self.assertEqual(short.moderation_status, "Draft")
        self.assertEqual(int(short.moderation_generation or 0), prior_generation + 1)
        self.assertEqual(int(short.revision or 0), prior_revision + 1)
        self.assertFalse(short.moderation_decided_by)
        self.assertFalse(short.moderation_decided_at)

    def test_published_permission_edit_does_not_force_remoderation(self):
        user, short = self._published_short()
        prior_generation = int(short.moderation_generation or 0)

        with (
            patch("aos.services.shorts.service._rate"),
            patch("aos.services.shorts.service.classify_short"),
            patch("aos.services.shorts.serializers.MediaService.get_url", return_value="https://media.example.test/draft.mp4"),
        ):
            response = service.update_short(
                short_id=short.name,
                version=str(short.modified),
                allow_downloads=1,
            )

        self.assertTrue(response.get("ok"), response)
        short.reload()
        self.assertEqual(short.lifecycle_status, "Published")
        self.assertEqual(short.moderation_status, "Approved")
        self.assertEqual(int(short.moderation_generation or 0), prior_generation)
        self.assertEqual(int(short.allow_downloads or 0), 1)

    def test_owner_video_preview_failure_does_not_discard_draft_update(self):
        _user, short = self._published_short()
        from aos.services.media.media_service import MediaStorageError

        with (
            patch("aos.services.shorts.service._rate"),
            patch("aos.services.shorts.service.classify_short"),
            patch(
                "aos.services.shorts.serializers.MediaService.get_url",
                side_effect=MediaStorageError("Storage is temporarily unavailable"),
            ),
        ):
            response = service.update_short(
                short_id=short.name,
                version=str(short.modified),
                caption="Draft edit even when object storage is unavailable",
            )
        self.assertTrue(response.get("ok"), response)
        self.assertIsNone(response["data"]["raw_video_preview_url"])
        self.assertEqual(response["data"]["raw_video_media"], short.raw_video_media)
        short.reload()
        self.assertEqual(short.lifecycle_status, "Draft")
        self.assertEqual(short.caption, "Draft edit even when object storage is unavailable")

    def test_comment_replies_have_a_cursor_read_path(self):
        _user, short = self._published_short()
        with patch("aos.services.shorts.service._rate"):
            root = service.create_comment(short_id=short.name, comment="Root comment")
            root_id = root["data"]["id"]
            reply = service.create_comment(
                short_id=short.name,
                parent_comment_id=root_id,
                comment="First reply",
            )
            response = service.list_comment_replies(comment_id=root_id, limit=20)

        self.assertTrue(response.get("ok"), response)
        self.assertEqual(response["data"]["root_comment_id"], root_id)
        self.assertEqual([item["id"] for item in response["data"]["items"]], [reply["data"]["id"]])
        self.assertIsNone(response["data"]["next_cursor"])

    def test_comment_reactions_switch_idempotently_and_keep_dislikes_private(self):
        owner, short = self._published_short("comment-reactions-owner")
        viewer = self.make_user("comment-reactions-viewer")
        from aos.api.v1 import shorts as api

        frappe.set_user(owner)
        with patch("aos.services.shorts.service._rate"):
            root = service.create_comment(short_id=short.name, comment="Root reaction test")["data"]["id"]
            reply = service.create_comment(short_id=short.name, parent_comment_id=root, comment="Reply")["data"]["id"]
            frappe.set_user(viewer)
            for cid in (root, reply):
                for endpoint, liked, disliked, changed in (
                    (api.like_comment, True, False, True),
                    (api.like_comment, True, False, False),
                    (api.dislike_comment, False, True, True),
                    (api.dislike_comment, False, True, False),
                    (api.unlike_comment, False, True, False),
                    (api.like_comment, True, False, True),
                    (api.undislike_comment, True, False, False),
                    (api.unlike_comment, False, False, True),
                    (api.dislike_comment, False, True, True),
                    (api.undislike_comment, False, False, True),
                    (api.undislike_comment, False, False, False),
                    (api.dislike_comment, False, True, True),
                ):
                    result = endpoint(comment_id=cid)
                    self.assertTrue(result["ok"], result)
                    self.assertEqual(result["data"], {
                        "comment_id": cid, "liked": liked, "disliked": disliked,
                        "changed": changed, "like_count": int(liked),
                    })
                    self.assertEqual(frappe.db.count("AOS Short Comment Like", {"comment": cid, "user": viewer}), int(liked))
                    self.assertEqual(frappe.db.count("AOS Short Comment Dislike", {"comment": cid, "user": viewer}), int(disliked))
                    self.assertEqual(int(frappe.db.get_value("AOS Short Comment", cid, "dislike_count") or 0), int(disliked))
                self.assertEqual(service.list_comment_likes(comment_id=cid)["data"]["items"], [])
            for current in (viewer, owner, "Guest"):
                frappe.set_user(current)
                root_data = service.list_comments(short_id=short.name)["data"]["items"][0]
                reply_data = service.list_comment_replies(comment_id=root)["data"]["items"][0]
                for item in (root_data, reply_data):
                    self.assertEqual(item["disliked"], current == viewer)
                    self.assertFalse(item["liked"])
                    self.assertNotIn("dislike_count", item)
                    self.assertEqual(item["like_count"], 0)

    def test_comment_reactions_rollback_failed_switch_and_protect_direct_insert(self):
        from aos.api.v1 import shorts as api
        from aos.services.shorts.errors import ShortsError

        owner, short = self._published_short("comment-switch-owner")
        with patch("aos.services.shorts.service._rate"):
            cid = service.create_comment(short_id=short.name, comment="Switch rollback")["data"]["id"]
            self.assertTrue(api.like_comment(comment_id=cid)["ok"])
            # Force a failure after removing the opposite reaction. The API
            # savepoint must restore both the relation and its counter.
            with patch(
                "aos.aos.doctype.aos_short_comment_dislike.aos_short_comment_dislike.validate_insert",
                side_effect=ShortsError("Injected switch failure."),
            ):
                self.assertFalse(api.dislike_comment(comment_id=cid)["ok"])
            self.assertEqual(frappe.db.count("AOS Short Comment Like", {"comment": cid, "user": owner}), 1)
            self.assertEqual(frappe.db.count("AOS Short Comment Dislike", {"comment": cid, "user": owner}), 0)
            self.assertEqual(frappe.db.get_value("AOS Short Comment", cid, "like_count"), 1)
            with self.assertRaises(ShortsError):
                frappe.get_doc({"doctype": "AOS Short Comment Dislike", "comment": cid, "user": owner}).insert(ignore_permissions=True)
            self.assertTrue(api.dislike_comment(comment_id=cid)["ok"])

    def test_comment_reaction_authorization_and_deleted_thread(self):
        from aos.services.shorts.errors import ShortsNotFoundError, ShortsPermissionError
        from aos.services.shorts.identity import generate_comment_id

        owner, short = self._published_short("comment-auth-owner")
        viewer = self.make_user("comment-auth-viewer")
        author = self.make_user("comment-auth-author")
        with patch("aos.services.shorts.service._rate"), patch("aos.services.shorts.service.NotificationService"):
            frappe.set_user(author)
            cid = service.create_comment(short_id=short.name, comment="Protected root")["data"]["id"]
            reply = service.create_comment(short_id=short.name, parent_comment_id=cid, comment="Protected reply")["data"]["id"]
            actions = (service.like_comment, service.unlike_comment, service.dislike_comment, service.undislike_comment, service.list_comment_likes)
            frappe.set_user(viewer)
            for action in actions:
                with self.assertRaises(ShortsNotFoundError):
                    action(comment_id=generate_comment_id())
            frappe.db.set_value("AOS Short", short.name, "audience", "only_me")
            for action in actions:
                with self.assertRaises(ShortsNotFoundError):
                    action(comment_id=cid)
            frappe.db.set_value("AOS Short", short.name, "audience", "everyone")
            frappe.get_doc({"doctype": "AOS User Block", "blocker_user": viewer, "blocked_user": owner, "status": "Active"}).insert(ignore_permissions=True)
            for action in actions:
                with self.assertRaises(ShortsNotFoundError):
                    action(comment_id=cid)
            frappe.set_user(author)
            frappe.get_doc({"doctype": "AOS User Block", "blocker_user": author, "blocked_user": owner, "status": "Active"}).insert(ignore_permissions=True)
            frappe.set_user(owner)
            for action in actions:
                with self.assertRaises(ShortsNotFoundError):
                    action(comment_id=cid)
            frappe.set_user(author)
            service.delete_comment(comment_id=cid)
            frappe.set_user(viewer)
            for action in actions:
                with self.assertRaises(ShortsNotFoundError):
                    action(comment_id=reply)
            frappe.set_user("Guest")
            for action in actions:
                with self.assertRaises(ShortsPermissionError):
                    action(comment_id=cid)

    def test_comment_likes_keyset_scope_and_filtered_projection(self):
        from aos.services.shorts.errors import ShortsCursorError, ShortsError
        from aos.api.v1 import shorts as api

        owner, short = self._published_short("comment-likes-owner")
        first = self.make_user("comment-likes-first")
        second = self.make_user("comment-likes-second")
        blocked = self.make_user("comment-likes-blocked")
        with patch("aos.services.shorts.service._rate"):
            frappe.set_user(owner)
            cid = service.create_comment(short_id=short.name, comment="List likes")["data"]["id"]
            reply = service.create_comment(short_id=short.name, parent_comment_id=cid, comment="Another target")["data"]["id"]
            for user in (owner, first, second, blocked):
                frappe.set_user(user)
                self.assertTrue(api.like_comment(comment_id=cid)["ok"])
            for relation in frappe.get_all("AOS Short Comment Like", filters={"comment": cid}, pluck="name"):
                frappe.db.set_value("AOS Short Comment Like", relation, "creation", "2026-01-01 00:00:00", update_modified=False)
            frappe.set_user(blocked)
            frappe.get_doc({"doctype": "AOS User Block", "blocker_user": blocked, "blocked_user": owner, "status": "Active"}).insert(ignore_permissions=True)
            frappe.set_user(owner)
            page = api.list_comment_likes(comment_id=cid, limit=1)["data"]
            self.assertEqual(page["like_count"], 4)
            cursor = page["next_cursor"]
            self.assertTrue(cursor)
            items = list(page["items"])
            with self.assertRaises(ShortsCursorError):
                service.list_comment_likes(comment_id=reply, cursor=cursor)
            with self.assertRaises(ShortsCursorError):
                service.list_short_likes(short_id=short.name, cursor=cursor)
            with self.assertRaises(ShortsCursorError):
                service.list_comment_likes(comment_id=cid, cursor=cursor + "!")
            frappe.set_user(first)
            with self.assertRaises(ShortsCursorError):
                service.list_comment_likes(comment_id=cid, cursor=cursor)
            frappe.set_user(owner)
            for invalid in (0, -1, 51, True, 2.5, "bad"):
                with self.assertRaises(ShortsError):
                    service.list_comment_likes(comment_id=cid, limit=invalid)
            for _ in range(2):
                page = service.list_comment_likes(comment_id=cid, limit=1, cursor=cursor)["data"]
                items.extend(page["items"])
                cursor = page["next_cursor"]
            self.assertIsNone(cursor)
            self.assertEqual(len(items), 3)
            self.assertEqual({item["account_id"] for item in items}, {public_account_id_for_user(user) for user in (owner, first, second)})
            self.assertNotIn(first, str(items))
            self.assertNotIn("dislike_count", str(items))
            frappe.set_user(first)
            api.dislike_comment(comment_id=cid)
            frappe.set_user(owner)
            self.assertEqual(service.list_comment_likes(comment_id=cid)["data"]["like_count"], 3)
            self.assertNotIn(public_account_id_for_user(first), [item["account_id"] for item in service.list_comment_likes(comment_id=cid)["data"]["items"]])

    def test_retry_safe_feedback_and_share_do_not_double_count(self):
        user, short = self._published_short()
        with patch("aos.services.shorts.service._rate"):
            first_feedback = service.not_interested(short_id=short.name)
            second_feedback = service.not_interested(short_id=short.name)
            first_share = service.record_share(short_id=short.name, event_id="retry-key", channel="copy_link")
            second_share = service.record_share(short_id=short.name, event_id="retry-key", channel="copy_link")

        self.assertTrue(first_feedback.get("ok") and second_feedback.get("ok"))
        self.assertTrue(first_share.get("ok") and second_share.get("ok"))
        self.assertEqual(
            frappe.db.count(
                "AOS Short Feedback",
                {"short": short.name, "user": user, "feedback_type": "not_interested"},
            ),
            1,
        )
        self.assertEqual(
            frappe.db.count(
                "AOS Short Event",
                {"short": short.name, "user": user, "event_type": "share"},
            ),
            1,
        )
        short.reload()
        self.assertEqual(int(short.share_count or 0), 1)

    def test_unpublished_owner_previews_do_not_create_playback_analytics(self):
        user, short = self._published_short()
        states = [
            ("Draft", "Ready", "Draft"),
            ("Processing", "Processing", "Draft"),
            ("Failed", "Failed", "Draft"),
            ("Pending Review", "Ready", "Pending"),
            ("Published", "Ready", "Pending"),
            ("Published", "Failed", "Approved"),
        ]
        for lifecycle, processing, moderation in states:
            with self.subTest(lifecycle=lifecycle, processing=processing, moderation=moderation):
                frappe.db.set_value("AOS Short", short.name, {
                    "lifecycle_status": lifecycle, "processing_status": processing,
                    "moderation_status": moderation,
                })
                events = [
                    {"short_id": short.name, "type": typ, "playback_id": "private-preview",
                     "event_id": typ, "watch_total_ms": 2500}
                    for typ in ("impression", "playback_start", "watch", "qualified_view", "complete", "rewatch", "early_skip", "follow_from_content")
                ]
                with patch("aos.services.shorts.service._rate"):
                    response = service.record_events(events=events, session_id="private-preview-session")
                self.assertEqual(response["data"]["accepted"], 0)
                self.assertEqual(frappe.db.count("AOS Short Event", {"short": short.name}), 0)
                self.assertEqual(frappe.db.count("AOS Short Playback", {"short": short.name}), 0)
                self.assertEqual(frappe.db.count("AOS Short View", {"short": short.name, "user": user}), 0)

    def test_owner_preview_is_private_and_deleted_detail_is_denied(self):
        owner, short = self._published_short()
        from aos.services.shorts.errors import ShortsNotFoundError
        frappe.db.set_value("AOS Short", short.name, {"lifecycle_status": "Draft", "moderation_status": "Draft"})
        with patch("aos.services.shorts.serializers.MediaService.get_url", return_value="https://media.test/private.mp4") as get_url:
            response = service.get_short(short_id=short.name)
        self.assertEqual(response["data"]["raw_video_preview_url"], "https://media.test/private.mp4")
        get_url.assert_any_call(media_id=short.raw_video_media, user=owner, expiry_minutes=10)
        frappe.set_user(self.make_user("preview-other"))
        with self.assertRaises(ShortsNotFoundError):
            service.get_short(short_id=short.name)
        frappe.set_user(owner)
        frappe.db.set_value("AOS Short", short.name, "lifecycle_status", "Deleted")
        with self.assertRaises(ShortsNotFoundError):
            service.get_short(short_id=short.name)

    def test_qualified_view_idempotency_uses_playback_identity_not_event_id(self):
        user, short = self._published_short()
        event = {
            "short_id": short.name, "type": "qualified_view", "event_id": "one",
            "playback_id": "iteration-1", "watch_total_ms": 2500,
        }
        with patch("aos.services.shorts.service._rate"):
            first = service.record_events(events=[event], session_id="device-session")
            repeated = service.record_events(events=[{**event, "event_id": "two"}], session_id="device-session")
            next_playback = service.record_events(events=[{**event, "event_id": "three", "playback_id": "iteration-2"}], session_id="device-session")
        self.assertEqual(first["data"]["accepted"], 1)
        self.assertEqual(repeated["data"]["accepted"], 0)
        self.assertEqual(next_playback["data"]["accepted"], 1)
        self.assertEqual(frappe.db.count("AOS Short Event", {"short": short.name, "event_type": "qualified_view"}), 2)
        self.assertEqual(frappe.db.count("AOS Short View", {"short": short.name, "user": user}), 1)
        self.assertEqual(
            frappe.db.get_value("AOS Short View", {"short": short.name, "user": user}, "identity_key"),
            short_view_identity_key(short_id=short.name, user=user),
        )

    def test_watch_checkpoint_credits_only_monotonic_progress(self):
        _user, short = self._published_short()
        base = {"short_id": short.name, "type": "watch", "playback_id": "one-playback"}
        events = [
            {**base, "event_id": "e1", "watch_total_ms": 900},
            {**base, "event_id": "e2", "watch_total_ms": 900},
            {**base, "event_id": "e3", "watch_total_ms": 2000},
            {**base, "event_id": "e3", "watch_total_ms": 2000},
            {**base, "event_id": "e4", "watch_total_ms": 1700},
        ]
        with patch("aos.services.shorts.service._rate"):
            result = service.record_events(events=events, session_id="device-session")
        self.assertEqual(result["data"]["accepted"], 2)
        rows = frappe.get_all("AOS Short Event", filters={"short": short.name, "event_type": "watch"}, fields=["watch_ms"])
        self.assertEqual(sorted(int(row.watch_ms) for row in rows), [900, 1100])
        self.assertEqual(AnalyticsService.fresh_playback_metrics(short.name)["watch_time_ms"], 2000)
        self.assertEqual(frappe.db.count("AOS Short Playback", {"short": short.name}), 1)

    def test_qualified_view_rejects_under_threshold(self):
        _user, short = self._published_short()
        event = {"short_id": short.name, "type": "qualified_view", "event_id": "early", "playback_id": "early-cycle", "watch_total_ms": 400}
        with patch("aos.services.shorts.service._rate"):
            response = service.record_events(events=[event], session_id="device-session")
        self.assertEqual(response["data"]["accepted"], 0)
        self.assertEqual(frappe.db.count("AOS Short View", {"short": short.name}), 0)

    def test_event_rollback_does_not_poison_next_attempt(self):
        _user, short = self._published_short()
        event = {"short_id": short.name, "type": "watch", "event_id": "rollback", "playback_id": "cycle", "watch_total_ms": 1250}
        frappe.db.savepoint("test_shorts_rollback")
        with patch("aos.services.shorts.service._rate"):
            response = service.record_events(events=[event], session_id="device-session")
        self.assertEqual(response["data"]["accepted"], 1)
        frappe.db.rollback(save_point="test_shorts_rollback")
        with patch("aos.services.shorts.service._rate"):
            retry = service.record_events(events=[event], session_id="device-session")
        self.assertEqual(retry["data"]["accepted"], 1)
        self.assertEqual(AnalyticsService.fresh_playback_metrics(short.name)["watch_time_ms"], 1250)

    def test_daily_rollup_is_replayable_and_marks_offsets_only_after_sql_upsert(self):
        _user, short = self._published_short()
        event = {"short_id": short.name, "type": "watch", "event_id": "watch-one", "playback_id": "cycle", "watch_total_ms": 1800}
        with patch("aos.services.shorts.service._rate"):
            service.record_events(events=[event], session_id="device-session")
        pending = frappe.db.count("AOS Short Event", {"short": short.name, "rollup_pending": 1})
        self.assertEqual(pending, 1)
        result = AnalyticsService.reconcile_pending_events(limit=2000)
        self.assertGreaterEqual(result["events_reconciled"], 1)
        self.assertEqual(frappe.db.count("AOS Short Event", {"short": short.name, "rollup_pending": 1}), 0)
        first = AnalyticsService.fresh_playback_metrics(short.name)
        AnalyticsService.rebuild_short_history(short.name)
        self.assertEqual(AnalyticsService.fresh_playback_metrics(short.name), first)

    def test_guest_profile_only_shows_public_shorts(self):
        owner, public_short = self._published_short()
        private = self.make_short(owner=owner)
        private.audience = "only_me"
        private.save(ignore_permissions=True)
        frappe.set_user("Guest")
        with patch("aos.services.shorts.service._rate"):
            response = service.profile_shorts(account_id=public_account_id_for_user(owner), limit=10)
        self.assertEqual([item["id"] for item in response["data"]["items"]], [public_short.name])

    def test_root_comment_deletion_cascades_soft_state_and_count(self):
        user, short = self._published_short()
        with patch("aos.services.shorts.service._rate"):
            root = service.create_comment(short_id=short.name, comment="parent")["data"]["id"]
            child = service.create_comment(short_id=short.name, comment="reply", parent_comment_id=root)["data"]["id"]
            service.delete_comment(comment_id=root)
        self.assertEqual(frappe.db.get_value("AOS Short Comment", root, "status"), "deleted")
        self.assertEqual(frappe.db.get_value("AOS Short Comment", child, "status"), "deleted")
        self.assertEqual(int(frappe.db.get_value("AOS Short", short.name, "comment_count") or 0), 0)

    def test_reuse_draft_persists_explicit_composition_and_defaults(self):
        from aos.services.shorts.errors import ShortsError

        owner, source = self._published_short("composition-owner")
        raw = self.make_media(owner=owner, purpose="short_video_raw", content_type="video/mp4", filename="response.mp4", visibility="Private")
        with patch("aos.services.shorts.serializers.MediaService.get_url", return_value="https://media.example.test/response.mp4"):
            with self.assertRaises(ShortsError):
                service.create_side_by_side_draft(source_short_id=source.name, raw_video_media=raw.name, composition_layout="sequential")
            result = service.create_side_by_side_draft(
                source_short_id=source.name, raw_video_media=raw.name,
                composition_layout="top_bottom", source_framing="blur", creator_framing="fill",
            )
            self.assertTrue(result["ok"])
            self._track_created("created_short_names", result["data"]["id"])
            saved = frappe.get_doc("AOS Short", result["data"]["id"])
            self.assertEqual((saved.composition_layout, saved.source_framing, saved.creator_framing), ("top_bottom", "blur", "fill"))
            self.assertEqual(result["data"]["reuse"]["composition_layout"], "top_bottom")
            self.assertEqual(result["data"]["reuse"]["source_framing"], "blur")
            self.assertEqual(result["data"]["reuse"]["creator_framing"], "fill")
            raw_segment = self.make_media(owner=owner, purpose="short_video_raw", content_type="video/mp4", filename="response2.mp4", visibility="Private")
            segment = service.create_segment_reuse_draft(source_short_id=source.name, raw_video_media=raw_segment.name, source_start_ms=0, source_end_ms=1000)
            self.assertTrue(segment["ok"])
            self._track_created("created_short_names", segment["data"]["id"])
            self.assertEqual(segment["data"]["reuse"]["composition_layout"], "sequential")
            self.assertEqual(segment["data"]["reuse"]["source_framing"], "fit")
            self.assertEqual(segment["data"]["reuse"]["creator_framing"], "fit")
