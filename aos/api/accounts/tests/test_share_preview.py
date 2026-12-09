from __future__ import annotations

from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from aos.api.accounts.share_preview import get_profile_share_preview_impl

MODULE = "aos.api.accounts.share_preview"
ACCOUNT = "ACC-AAAAAAAAAAAAAAAAAAAA"


class ProfileSharePreviewTests(TestCase):
    def setUp(self):
        self.row = SimpleNamespace(
            account_id=ACCOUNT, username="example_user", display_name="Example",
            enabled=1, account_status="Active", profile_image_media="MEDIA-example",
            bio="not public here", user="private@example.invalid",
        )
        for target in ("set_private_no_store", "request_ip", "rate_limit", "ok", "fail"):
            mock = self.enterContext(patch(f"{MODULE}.{target}"))
            setattr(self, target, mock)
        self.rate_limit.return_value = None
        self.ok.side_effect = lambda message, data: {"ok": True, "data": data}
        self.fail.side_effect = lambda message, **kwargs: {"ok": False, **kwargs}
        self.lookup = self.enterContext(patch(f"{MODULE}.AccountRepository.account_by_public_id", return_value=self.row))
        self.media = self.enterContext(patch(f"{MODULE}.MediaService"))
        self.media.return_value.get_public_url.return_value = "https://example.invalid/avatar.jpg"

    def test_guest_projection_is_explicitly_minimal(self):
        result = get_profile_share_preview_impl(account_id=ACCOUNT)
        self.assertEqual(result["data"], {
            "account_id": ACCOUNT, "username": "example_user", "display_name": "Example",
            "avatar": "https://example.invalid/avatar.jpg",
        })
        self.media.return_value.get_public_url.assert_called_once_with("MEDIA-example")

    def test_inactive_disabled_or_missing_account_is_not_disclosed(self):
        for status, enabled in [("Deleted", 1), ("Suspended", 1), ("Active", 0)]:
            self.row.account_status, self.row.enabled = status, enabled
            self.assertFalse(get_profile_share_preview_impl(account_id=ACCOUNT)["ok"])
        self.lookup.return_value = None
        self.assertFalse(get_profile_share_preview_impl(account_id=ACCOUNT)["ok"])
        self.media.assert_not_called()

    def test_handle_uses_current_username_only(self):
        with patch(f"{MODULE}.frappe") as framework:
            framework.db.get_value.return_value = ACCOUNT
            self.assertTrue(get_profile_share_preview_impl(username="@Example_User")["ok"])
            self.row.username = "renamed_user"
            self.assertFalse(get_profile_share_preview_impl(username="example_user")["ok"])

    def test_invalid_references_rejected_before_lookup(self):
        for kwargs in ({}, {"account_id": "private@example.invalid"}, {"username": "example_user", "account_id": ACCOUNT}, {"account_id": ACCOUNT, "sid": "x"}):
            self.assertFalse(get_profile_share_preview_impl(**kwargs)["ok"])
        self.lookup.assert_not_called()

    def test_rate_limit_and_unavailable_avatar(self):
        self.rate_limit.return_value = {"ok": False, "error": "RATE_LIMIT"}
        self.assertEqual(get_profile_share_preview_impl(account_id=ACCOUNT)["error"], "RATE_LIMIT")
        self.lookup.assert_not_called()
        self.rate_limit.return_value = None
        self.media.return_value.get_public_url.side_effect = RuntimeError("private media")
        self.assertIsNone(get_profile_share_preview_impl(account_id=ACCOUNT)["data"]["avatar"])
