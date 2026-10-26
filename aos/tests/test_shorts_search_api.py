"""Search discovery fixtures use real Shorts/MariaDB paths, not mocked feeds."""
from __future__ import annotations

import uuid
from unittest.mock import patch

import frappe
from frappe.tests.utils import FrappeTestCase

from aos.services.shorts import service
from aos.services.shorts.errors import ShortsCursorError, ShortsError
from aos.services.shorts.endpoints import ENDPOINT_SPECS, MUTATING_ENDPOINTS
from aos.services.shorts.validation import validate_public_kwargs
from aos.tests.feature_test_helpers import AOSFeatureTestMixin


class TestShortsSearchAPI(AOSFeatureTestMixin, FrappeTestCase):
    def setUp(self):
        self.prefix = f"short-search-{uuid.uuid4().hex[:10]}"
        self.created_users: list[str] = []
        self.created_short_names: list[str] = []
        frappe.set_user("Administrator")
        self.creator = self.make_user("creator")
        self.viewer = self.make_user("viewer")
        self.term = f"coast{uuid.uuid4().hex[:12]}"

    def tearDown(self):
        frappe.set_user("Administrator")
        self.restore_localization_test_state()
        super().tearDown()

    def make_matching_short(self, *, caption="", hashtag="", content_type="Video", audience="everyone", mode=""):
        frappe.set_user(self.creator)
        if content_type == "Video":
            short = self.make_short(owner=self.creator)
            short.caption = caption
            short.audience = audience
            short.save(ignore_permissions=True)
        else:
            short = frappe.get_doc({
                "doctype": "AOS Short", "content_type": "Photo", "caption": caption,
                "lifecycle_status": "Published", "processing_status": "Not Required",
                "moderation_status": "Approved", "audience": audience,
                "allow_comments": 1,
            })
            short.insert(ignore_permissions=True)
            self._track_created("created_short_names", short.name)
        if hashtag:
            frappe.get_doc({
                "doctype": "AOS Short Hashtag", "short": short.name, "hashtag": hashtag,
            }).insert(ignore_permissions=True)
        if mode:
            frappe.get_doc({
                "doctype": "AOS Short Mode", "short": short.name, "mode": mode,
            }).insert(ignore_permissions=True)
        return short

    def search(self, **kwargs):
        with patch("aos.services.shorts.service._rate"):
            return service.search_shorts(**kwargs)

    def test_search_ranked_keyword_matches_and_keyset_pagination(self):
        exact = self.make_matching_short(hashtag=self.term, mode="learn")
        caption = self.make_matching_short(caption=f"Enjoy the {self.term} sunset", mode="vibes")
        partial = self.make_matching_short(hashtag=f"the{self.term}week", mode="geo")
        private = self.make_matching_short(caption=self.term, audience="only_me")
        draft = self.make_matching_short(caption=self.term)
        draft.lifecycle_status = "Draft"
        draft.moderation_status = "Draft"
        draft.save(ignore_permissions=True)
        hidden = self.make_matching_short(caption=self.term)
        hidden.lifecycle_status = "Hidden"
        hidden.moderation_status = "Hidden"
        hidden.save(ignore_permissions=True)

        frappe.set_user(self.viewer)
        seen = []
        cursor = None
        for _ in range(4):
            response = self.search(q=self.term, limit=1, cursor=cursor)
            self.assertTrue(response.get("ok"), response)
            self.assertEqual(response["data"]["query"], self.term)
            seen.extend(item["id"] for item in response["data"]["items"])
            self.assertTrue(all("lifecycle_status" not in item for item in response["data"]["items"]))
            cursor = response["data"]["next_cursor"]
            if not cursor:
                break
        self.assertEqual(seen, [exact.name, caption.name, partial.name])
        self.assertNotIn(private.name, seen)
        self.assertNotIn(draft.name, seen)
        self.assertNotIn(hidden.name, seen)
        self.assertIsNone(cursor)
        # A hashtag-prefixed query searches the tag relation, not unrelated captions.
        hashtag_results = self.search(q=f"#{self.term}")
        self.assertEqual(
            [item["id"] for item in hashtag_results["data"]["items"]],
            [exact.name, partial.name],
        )

    def test_filters_and_cursor_are_bound_to_exact_search_scope(self):
        video = self.make_matching_short(caption=self.term, mode="learn")
        photo = self.make_matching_short(caption=self.term, content_type="Photo", mode="geo")
        frappe.set_user(self.viewer)
        all_results = self.search(q=self.term)
        self.assertEqual(set(x["id"] for x in all_results["data"]["items"]), {video.name, photo.name})
        self.assertEqual([x["id"] for x in self.search(q=self.term, content_type="Video")["data"]["items"]], [video.name])
        self.assertEqual([x["id"] for x in self.search(q=self.term, content_type="Photo", mode="geo")["data"]["items"]], [photo.name])
        self.assertEqual(self.search(q=self.term, mode="shop")["data"]["items"], [])
        first = self.search(q=self.term, limit=1)
        cursor = first["data"]["next_cursor"]
        self.assertTrue(cursor)
        with self.assertRaises(ShortsCursorError):
            self.search(q=self.term + "new", limit=1, cursor=cursor)
        with self.assertRaises(ShortsCursorError):
            self.search(q=self.term, content_type="Video", cursor=cursor)

    def test_guest_privacy_and_blocking_are_enforced_after_search_match(self):
        public = self.make_matching_short(caption=self.term)
        self.make_matching_short(caption=self.term, audience="friends")
        self.make_matching_short(caption=self.term, audience="only_me")
        frappe.set_user("Guest")
        response = self.search(q=self.term)
        self.assertEqual([x["id"] for x in response["data"]["items"]], [public.name])
        frappe.set_user(self.viewer)
        frappe.get_doc({
            "doctype": "AOS User Block", "blocker_user": self.viewer,
            "blocked_user": self.creator, "status": "Active", "reason": "Search privacy test",
        }).insert(ignore_permissions=True)
        self.assertEqual(self.search(q=self.term)["data"]["items"], [])

    def test_query_constraints_and_literal_wildcards(self):
        self.make_matching_short(caption=f"{self.term} special")
        frappe.set_user(self.viewer)
        for args in (
            {"q": ""}, {"q": "a"}, {"q": 123}, {"q": "a" * 101},
            {"q": self.term, "content_type": "video"},
            {"q": self.term, "mode": "fictional"},
            {"q": self.term, "limit": 51}, {"q": self.term, "limit": 0},
        ):
            with self.subTest(args=args), self.assertRaises(ShortsError):
                self.search(**args)
        # Unlike an unescaped SQL LIKE, '%' and '_' cannot match arbitrary captions.
        self.assertEqual(self.search(q=f"{self.term}%")["data"]["items"], [])
        self.assertEqual(self.search(q=f"{self.term}_")["data"]["items"], [])
        self.assertEqual(self.search(q="##")["data"]["items"], [])

    def test_strict_guest_get_contract(self):
        self.assertEqual(ENDPOINT_SPECS["search_shorts"].fields,
                         frozenset({"q", "content_type", "mode", "limit", "cursor"}))
        self.assertNotIn("search_shorts", MUTATING_ENDPOINTS)
        with self.assertRaises(ShortsError):
            validate_public_kwargs({"q": self.term, "owner": self.viewer}, ENDPOINT_SPECS["search_shorts"])
