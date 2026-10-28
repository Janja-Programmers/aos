"""Username claims, account visibility and immutable-identity regression coverage."""

from __future__ import annotations

import datetime as dt
import secrets
from unittest.mock import MagicMock, patch

import frappe
from frappe.tests import IntegrationTestCase
from frappe.utils import now_datetime

from aos.api.accounts.profile import check_username_impl, resolve_username_impl, update_my_profile_impl
from aos.api.social.search_users import search_users_impl
from aos.services.accounts.errors import AccountConflictError, AccountValidationError
from aos.services.accounts.identity import ensure_public_account_id
from aos.services.accounts.username import check_username_available, claim_username, normalize_username
from aos.tests.feature_test_helpers import AOSFeatureTestMixin


class UsernameValidationTests(IntegrationTestCase):
    def test_normalizes_at_and_case_without_changing_identifiers(self):
        self.assertEqual(normalize_username("  @Daniel_42  "), "daniel_42")
        self.assertEqual(normalize_username("DANIEL"), "daniel")

    def test_invalid_reserved_and_lookalike_handles_are_rejected(self):
        for bad in (None, 55, [], "a", "@a", "99dan", "a-b", "a b", "møte", "@Ａlice", "@x" * 20):
            with self.subTest(value=bad), self.assertRaises(AccountValidationError):
                normalize_username(bad)
        for reserved in ("Admin", "@SUPPORT", "aos_staff", "shorts"):
            with self.subTest(value=reserved), self.assertRaisesRegex(AccountValidationError, "reserved"):
                normalize_username(reserved)

    def test_duplicate_claim_is_reported_as_conflict_even_after_advisory_check(self):
        profile = MagicMock()
        profile.name = "ACC-AAAAAAAAAAAAAAAAAAAA"
        profile.username = ""
        with (
            patch("aos.services.accounts.username._is_reserved", return_value=False),
            patch("aos.services.accounts.username.frappe.new_doc") as new_doc,
        ):
            new_doc.return_value.insert.side_effect = frappe.DuplicateEntryError("duplicate")
            with self.assertRaises(AccountConflictError) as caught:
                claim_username(profile, "available_handle")
        self.assertEqual(caught.exception.code, "USERNAME_UNAVAILABLE")


class UsernameIntegrationTests(AOSFeatureTestMixin, IntegrationTestCase):
    def setUp(self):
        self.prefix = self.make_prefix("username")
        self.created_users = []
        frappe.set_user("Administrator")
        self.configure_test_localization_defaults()
        self.owner = self.make_user("owner")
        self.viewer = self.make_user("viewer")
        self.handle1 = "user" + secrets.token_hex(6)
        self.handle2 = "user" + secrets.token_hex(6)

    def tearDown(self):
        self.cleanup_feature_rows()
        frappe.set_user("Administrator")

    @staticmethod
    def _update(**fields):
        with patch("aos.api.accounts.profile.rate_limit", return_value=None):
            return update_my_profile_impl(**fields)

    @staticmethod
    def _check(username):
        with patch("aos.api.accounts.profile.rate_limit", return_value=None):
            return check_username_impl(username=username)

    @staticmethod
    def _resolve(username):
        with patch("aos.api.accounts.profile.rate_limit", return_value=None):
            return resolve_username_impl(username=username)

    def test_existing_account_claim_preserves_immutable_account_id(self):
        account_id = ensure_public_account_id(self.owner)
        frappe.set_user(self.owner)
        self.assertTrue(self._check(self.handle1)["data"]["available"])
        response = self._update(username="@" + self.handle1.upper())
        self.assertTrue(response.get("ok"), response)
        self.assertEqual(response["data"]["username"], self.handle1)
        self.assertEqual(response["data"]["account_id"], account_id)
        self.assertIsNotNone(response["data"]["username_changed_at"])
        self.assertEqual(
            frappe.db.get_value("AOS Username Reservation", self.handle1, "account_id"),
            account_id,
        )
        current = self._check(self.handle1)
        self.assertTrue(current["data"]["available"])
        self.assertTrue(current["data"]["is_current"])
        self.assertTrue(self._update(username=self.handle1)["ok"])

    def test_taken_name_is_unavailable_and_does_not_modify_other_profile(self):
        frappe.set_user(self.owner)
        self.assertTrue(self._update(username=self.handle1)["ok"])
        frappe.set_user(self.viewer)
        self.assertFalse(self._check(self.handle1)["data"]["available"])
        with self.request_rollback_savepoint("username-taken"):
            duplicate = self._update(username=self.handle1)
        self.assertEqual(duplicate.get("error"), "USERNAME_UNAVAILABLE")
        self.assertFalse(frappe.db.get_value("AOS Profile", {"user": self.viewer}, "username"))

    def test_username_rename_cooldown_and_anonymous_old_reservation(self):
        frappe.set_user(self.owner)
        self.assertTrue(self._update(username=self.handle1)["ok"])
        with self.request_rollback_savepoint("username-cooldown"):
            blocked = self._update(username=self.handle2)
        self.assertEqual(blocked.get("error"), "USERNAME_CHANGE_COOLDOWN")
        profile_id = ensure_public_account_id(self.owner)
        frappe.db.set_value(
            "AOS Profile", profile_id, "username_changed_at",
            now_datetime() - dt.timedelta(days=31), update_modified=False,
        )
        renamed = self._update(username=self.handle2)
        self.assertTrue(renamed.get("ok"), renamed)
        self.assertEqual(renamed["data"]["username"], self.handle2)
        self.assertEqual(self._resolve(self.handle1).get("error"), "ACCOUNT_NOT_FOUND")
        self.assertEqual(frappe.db.get_value("AOS Username Reservation", self.handle1, "account_id") or "", "")
        self.assertEqual(int(frappe.db.get_value("AOS Username Reservation", self.handle1, "is_current") or 0), 0)
        self.assertFalse(check_username_available(self.handle1)["available"])
        self.assertEqual(self._resolve(self.handle2)["data"]["account_id"], profile_id)

    def test_owner_and_viewer_share_public_username_but_no_private_identity(self):
        frappe.set_user(self.owner)
        self.assertTrue(self._update(username=self.handle1)["ok"])
        frappe.set_user(self.viewer)
        response = self._resolve("@" + self.handle1.upper())
        self.assertTrue(response.get("ok"), response)
        payload = response["data"]
        self.assertEqual(payload["username"], self.handle1)
        self.assertEqual(payload["account_id"], ensure_public_account_id(self.owner))
        for field in ("email", "phone", "legal_name", "username_changed_at", "internal_user"):
            self.assertNotIn(field, payload)

    def test_social_discovery_finds_username_without_exposing_internal_user(self):
        frappe.set_user(self.owner)
        self.assertTrue(self._update(username=self.handle1)["ok"])
        frappe.set_user(self.viewer)
        with patch("aos.api.social.search_users.rate_limit", return_value=None):
            result = search_users_impl(query="@" + self.handle1[:8])
        self.assertTrue(result.get("ok"), result)
        matches = [item for item in result["data"]["items"] if item["username"] == self.handle1]
        self.assertEqual(len(matches), 1)
        self.assertNotIn("user", matches[0])

    def test_unavailable_account_is_not_resolved_by_username(self):
        frappe.set_user(self.owner)
        self.assertTrue(self._update(username=self.handle1)["ok"])
        frappe.db.set_value("AOS Profile", ensure_public_account_id(self.owner), "account_status", "Suspended", update_modified=False)
        frappe.set_user(self.viewer)
        self.assertEqual(self._resolve(self.handle1).get("error"), "ACCOUNT_NOT_FOUND")

    def test_username_is_not_a_substitute_for_account_id(self):
        frappe.set_user(self.owner)
        self.assertTrue(self._update(username=self.handle1)["ok"])
        from aos.api.accounts.profile import get_profile_impl
        with patch("aos.api.accounts.profile.rate_limit", return_value=None):
            result = get_profile_impl(account_id=self.handle1)
        self.assertEqual(result.get("error"), "INVALID_ACCOUNT_ID")
