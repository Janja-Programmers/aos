"""Guest-readable, minimal profile identity for external link previews only."""
from __future__ import annotations

import frappe

from aos.api.shared.rate_limit import rate_limit, rate_limit_key, request_ip
from aos.api.shared.responses import fail, ok
from aos.services.accounts.constants import ACCOUNT_STATUS_ACTIVE
from aos.services.accounts.errors import AccountError
from aos.services.accounts.http import set_private_no_store
from aos.services.accounts.identity import normalize_public_account_id
from aos.services.accounts.repository import AccountRepository
from aos.services.accounts.username import normalize_username
from aos.services.media.media_service import MediaService


def get_profile_share_preview_impl(**kwargs):
    """No authenticated session, bio, contacts or relationship data are required or returned."""
    set_private_no_store()
    try:
        limited = rate_limit(
            key=rate_limit_key("accounts", "share_preview", "ip", request_ip()),
            ttl_seconds=60,
            limit=120,
            message="Too many preview requests. Please try again shortly.",
        )
        if limited:
            return limited
        if set(kwargs) not in ({"account_id"}, {"username"}):
            return fail("Provide exactly one public account reference.", error="VALIDATION_ERROR")
        username = None
        if "username" in kwargs:
            username = normalize_username(kwargs["username"])
            account_id = frappe.db.get_value("AOS Profile", {"username": username}, "name")
        else:
            account_id = normalize_public_account_id(kwargs["account_id"])
        if not account_id:
            return fail("Profile unavailable.", error="NOT_FOUND")
        row = AccountRepository.account_by_public_id(account_id)
        if (
            not row
            or int(row.enabled or 0) != 1
            or str(row.account_status or "") != ACCOUNT_STATUS_ACTIVE
            or (username is not None and row.username != username)
        ):
            return fail("Profile unavailable.", error="NOT_FOUND")
        avatar = None
        if row.profile_image_media:
            try:
                avatar = MediaService().get_public_url(row.profile_image_media) or None
            except Exception:
                # Unavailable/non-public image never prevents a text-only preview.
                pass
        return ok("Profile preview fetched.", data={
            "account_id": row.account_id,
            "username": row.username or None,
            "display_name": str(row.display_name or "AOS User").strip()[:180] or "AOS User",
            "avatar": avatar,
        })
    except AccountError:
        return fail("Profile unavailable.", error="NOT_FOUND")
    except Exception:
        frappe.log_error("Profile share preview failed.", "AOS Profile Preview Failed")
        return fail("Profile preview temporarily unavailable.", error="SERVICE_UNAVAILABLE", http_status=503)
