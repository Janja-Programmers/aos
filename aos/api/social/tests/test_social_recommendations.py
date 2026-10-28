"""Database-backed Social graph recommendation regressions."""

from __future__ import annotations

from unittest.mock import patch

import frappe
from frappe.tests.utils import FrappeTestCase

from aos.api.social.recommendations import dismiss_suggested_account_impl, get_suggested_accounts_impl
from aos.services.accounts.identity import public_account_id_for_user
from aos.services.social.errors import SocialCursorError
from aos.services.social.recommendations import MAX_CANDIDATES, SocialRecommendationService
from aos.tests.feature_test_helpers import AOSFeatureTestMixin


class TestSocialRecommendations(AOSFeatureTestMixin, FrappeTestCase):
    def setUp(self):
        self.prefix = self.make_prefix("sgr")
        self.created_users = []
        frappe.set_user("Administrator")
        self.actor = self.make_user("viewer")
        self.seed = self.make_user("seed")
        self.target = self.make_user("candidate")
        frappe.set_user(self.actor)

    def tearDown(self):
        frappe.set_user("Administrator")
        email_like = f"{self.prefix}-%@example.com"
        frappe.db.sql(
            """DELETE FROM `tabAOS Social Suggestion Dismissal`
               WHERE viewer_user LIKE %s OR suggested_user LIKE %s""",
            (email_like, email_like),
        )
        frappe.db.sql(
            "DELETE FROM `tabAOS Follow` WHERE follower_user LIKE %s OR following_user LIKE %s",
            (email_like, email_like),
        )
        frappe.db.sql(
            "DELETE FROM `tabAOS User Block` WHERE blocker_user LIKE %s OR blocked_user LIKE %s",
            (email_like, email_like),
        )
        self.cleanup_feature_rows()

    def _edge(self, follower: str, target: str):
        frappe.get_doc({"doctype": "AOS Follow", "follower_user": follower, "following_user": target}).insert(ignore_permissions=True)

    def _list(self, **kwargs):
        with patch("aos.api.social.recommendations.rate_limit", return_value=None):
            return get_suggested_accounts_impl(**kwargs)

    def _dismiss(self, **kwargs):
        with patch("aos.api.social.recommendations.rate_limit", return_value=None):
            return dismiss_suggested_account_impl(**kwargs)

    def _find(self, **kwargs):
        response = self._list(**kwargs)
        self.assertTrue(response["ok"], response)
        return {item["account_id"]: item for item in response["data"]["items"]}, response["data"]

    def test_mutual_friend_requires_reciprocal_edges_on_both_hops(self):
        self._edge(self.actor, self.seed)
        self._edge(self.seed, self.actor)
        self._edge(self.seed, self.target)
        self._edge(self.target, self.seed)
        results, _ = self._find(surface="friends", limit=30)
        item = results[public_account_id_for_user(self.target)]
        self.assertEqual(item["suggestion_reason"], "mutual_connections")
        self.assertFalse(item["is_following"])
        self.assertNotIn(self.target, str(item))
        self.assertNotIn(self.seed, str(item))

    def test_one_way_shared_follow_is_not_labeled_mutual_friend(self):
        self._edge(self.actor, self.seed)
        self._edge(self.seed, self.target)
        results, _ = self._find(limit=30)
        self.assertEqual(results[public_account_id_for_user(self.target)]["suggestion_reason"], "followed_by_people_you_follow")

    def test_current_follow_and_both_block_directions_are_excluded_at_read_time(self):
        self._edge(self.actor, self.seed)
        self._edge(self.seed, self.target)
        _, first = self._find(limit=30)
        self.assertIn(public_account_id_for_user(self.target), {row["account_id"] for row in first["items"]})
        # The snapshot still contains the target; the DB eligibility check must win.
        self._edge(self.actor, self.target)
        results, _ = self._find(limit=30)
        self.assertNotIn(public_account_id_for_user(self.target), results)
        frappe.db.sql("DELETE FROM `tabAOS Follow` WHERE follower_user=%s AND following_user=%s", (self.actor, self.target))
        frappe.get_doc({"doctype": "AOS User Block", "blocker_user": self.target, "blocked_user": self.actor, "status": "Active"}).insert(ignore_permissions=True)
        results, _ = self._find(limit=30)
        self.assertNotIn(public_account_id_for_user(self.target), results)
        frappe.db.sql("DELETE FROM `tabAOS User Block` WHERE blocker_user=%s AND blocked_user=%s", (self.target, self.actor))
        frappe.get_doc({"doctype": "AOS User Block", "blocker_user": self.actor, "blocked_user": self.target, "status": "Active"}).insert(ignore_permissions=True)
        results, _ = self._find(limit=30)
        self.assertNotIn(public_account_id_for_user(self.target), results)

    def test_blocked_intermediate_and_inactive_candidate_are_not_suggested(self):
        self._edge(self.actor, self.seed)
        self._edge(self.seed, self.target)
        frappe.get_doc({"doctype": "AOS User Block", "blocker_user": self.seed, "blocked_user": self.actor, "status": "Active"}).insert(ignore_permissions=True)
        # Exclusion must also be true at the graph discovery stage.
        candidates = SocialRecommendationService()._candidates(self.actor)
        self.assertFalse(any(c["user"] == self.target and c["shared"] for c in candidates))
        frappe.db.set_value("AOS Profile", {"user": self.target}, "account_status", "Suspended", update_modified=False)
        results, _ = self._find(limit=30)
        self.assertNotIn(public_account_id_for_user(self.target), results)

    def test_dismissal_is_idempotent_and_durable_across_cached_suggestions(self):
        self._edge(self.actor, self.seed)
        self._edge(self.seed, self.target)
        results, _ = self._find()
        account_id = public_account_id_for_user(self.target)
        self.assertIn(account_id, results)
        first = self._dismiss(account_id=account_id)
        second = self._dismiss(account_id=account_id)
        self.assertTrue(first["ok"], first)
        self.assertTrue(first["data"]["changed"])
        self.assertFalse(second["data"]["changed"])
        self.assertEqual(frappe.db.count("AOS Social Suggestion Dismissal", {"viewer_user": self.actor, "suggested_user": self.target}), 1)
        results, _ = self._find()
        self.assertNotIn(account_id, results)

    def test_authentication_validation_and_cursor_owner_scope(self):
        frappe.set_user("Guest")
        denied = self._list(limit=5)
        self.assertFalse(denied["ok"])
        frappe.set_user(self.actor)
        unknown = self._list(viewer_user=self.target)
        self.assertEqual(unknown["error"], "SOCIAL_UNKNOWN_FIELD")
        invalid_surface = self._list(surface="some-other-screen")
        self.assertEqual(invalid_surface["error"], "SOCIAL_INVALID_SUGGESTION_SURFACE")
        self._edge(self.actor, self.seed)
        self._edge(self.seed, self.target)
        # Direct contract guarantee: opaque snapshots cannot be used by another viewer.
        with patch("aos.services.social.recommendations._cache_get", return_value={"version": 1, "sid": "abc", "ranked": []}):
            with patch("aos.services.social.recommendations.pagination", return_value=(5, {"sid": "abc", "viewer": "wrong", "surface": "home", "offset": 0})):
                with self.assertRaises(SocialCursorError):
                    SocialRecommendationService().get(actor=self.actor, payload={})

    def test_cursor_pagination_and_surface_binding(self):
        frappe.set_user("Administrator")
        more = [self.make_user(f"extra{i}") for i in range(3)]
        frappe.set_user(self.actor)
        self._edge(self.actor, self.seed)
        for user in [self.target, *more]:
            self._edge(self.seed, user)
        first = self._list(surface="followers", limit=1)
        self.assertTrue(first["ok"], first)
        self.assertTrue(first["data"]["has_more"], first)
        cursor = first["data"]["next_cursor"]
        second = self._list(surface="followers", limit=1, cursor=cursor)
        self.assertTrue(second["ok"], second)
        self.assertNotEqual(first["data"]["items"][0]["account_id"], second["data"]["items"][0]["account_id"])
        wrong_surface = self._list(surface="friends", limit=1, cursor=cursor)
        self.assertEqual(wrong_surface["error"], "SOCIAL_INVALID_CURSOR")

    def test_cold_start_pool_includes_unconnected_active_profiles(self):
        with patch("aos.services.social.recommendations.SocialRecommendationRepository.fallback", return_value=[self.target]):
            candidates = SocialRecommendationService()._candidates(self.actor)
        self.assertTrue(any(row["user"] == self.target for row in candidates))

    def test_candidate_pool_and_sql_are_bounded(self):
        source = SocialRecommendationService()
        for field in ("second_hop", "inbound", "fallback"):
            self.assertTrue(hasattr(source.repository, field))
        candidates = source._candidates(self.actor)
        self.assertLessEqual(len(candidates), MAX_CANDIDATES)
