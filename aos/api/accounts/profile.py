"""Thin Accounts profile API handlers."""

from __future__ import annotations

import frappe

from aos.api.shared.auth import require_login
from aos.api.shared.public_errors import safe_fail_from_exception
from aos.api.shared.rate_limit import rate_limit, rate_limit_key
from aos.api.shared.responses import fail, ok
from aos.services.accounts.errors import AccountError, AccountValidationError
from aos.services.accounts.http import set_private_no_store
from aos.services.accounts.observability import account_log
from aos.services.accounts.profile_service import AccountProfileService
from aos.services.accounts.username import check_username_available, normalize_username
from aos.services.accounts.repository import AccountRepository
from aos.services.accounts.errors import AccountNotFoundError

from .constants import (
    AVATAR_CHANGE_LIMIT_PER_HOUR_PER_USER,
    CHECK_USERNAME_LIMIT_PER_MINUTE_PER_USER,
    RESOLVE_USERNAME_LIMIT_PER_MINUTE_PER_USER,
    USERNAME_CHANGE_LIMIT_PER_HOUR_PER_USER,
    GET_MY_PROFILE_LIMIT_PER_MINUTE_PER_USER,
    GET_PUBLIC_PROFILE_LIMIT_PER_MINUTE_PER_USER,
    UPDATE_MY_PROFILE_LIMIT_PER_MINUTE_PER_USER,
)


def _failure(exc: AccountError):
    return safe_fail_from_exception(
        exc,
        fallback="Account request could not be completed.",
        error=exc.code,
        http_status=exc.http_status,
    )


def _reject_unknown_fields(kwargs: dict, *, allowed: set[str]) -> None:
    unknown = sorted(set(kwargs) - allowed)
    if unknown:
        raise AccountValidationError(
            f"Unsupported profile fields: {', '.join(unknown)}.",
            code="INVALID_PROFILE_FIELD",
        )


def _required_public_account_id(kwargs: dict) -> str:
    _reject_unknown_fields(kwargs, allowed={"account_id"})
    value = kwargs.get("account_id")
    if value in (None, ""):
        raise AccountValidationError("account_id is required.", code="ACCOUNT_ID_REQUIRED")
    return str(value).strip()


def get_my_profile_impl(**kwargs):
    current_user, err = require_login()
    if err:
        return err
    set_private_no_store()

    rl = rate_limit(
        key=rate_limit_key("accounts", "profile", "get", "my", "user", current_user),
        ttl_seconds=60,
        limit=GET_MY_PROFILE_LIMIT_PER_MINUTE_PER_USER,
        message="Too many profile requests. Please try again shortly.",
    )
    if rl:
        return rl

    try:
        _reject_unknown_fields(kwargs, allowed=set())
    except AccountError as exc:
        return _failure(exc)

    try:
        data = AccountProfileService().get_private_profile(user=current_user)
        account_log("account.profile.read", user=current_user)
        return ok("Profile fetched.", data=data)
    except AccountError as exc:
        return _failure(exc)
    except Exception:
        frappe.log_error(frappe.get_traceback(), "AOS Get My Profile Failed")
        return fail("Failed to fetch profile.", error="INTERNAL_ERROR")


def get_profile_impl(**kwargs):
    current_user, err = require_login()
    if err:
        return err
    set_private_no_store()

    rl = rate_limit(
        key=rate_limit_key("accounts", "profile", "get", "public", "user", current_user),
        ttl_seconds=60,
        limit=GET_PUBLIC_PROFILE_LIMIT_PER_MINUTE_PER_USER,
        message="Too many public profile requests. Please try again shortly.",
    )
    if rl:
        return rl

    try:
        target = _required_public_account_id(kwargs)
    except AccountError as exc:
        return _failure(exc)

    try:
        # Public profile payloads are viewer-relative (follow/block capabilities),
        # so authenticated responses must never be stored in a shared cache.
        data = AccountProfileService().get_public_profile(reference=target, viewer=current_user)
        account_log("account.profile.read", user=current_user)
        return ok("Profile fetched.", data=data)
    except AccountError as exc:
        return _failure(exc)
    except Exception:
        frappe.log_error(frappe.get_traceback(), "AOS Get Public Profile Failed")
        return fail("Failed to fetch profile.", error="INTERNAL_ERROR")


def check_username_impl(**kwargs):
    current_user, err = require_login()
    if err:
        return err
    set_private_no_store()
    limited = rate_limit(
        key=rate_limit_key("accounts", "username", "check", "user", current_user),
        ttl_seconds=60, limit=CHECK_USERNAME_LIMIT_PER_MINUTE_PER_USER,
        message="Too many username checks. Please try again shortly.",
    )
    if limited:
        return limited
    try:
        _reject_unknown_fields(kwargs, allowed={"username"})
        row = AccountRepository.account_by_user(current_user)
        if not row:
            raise AccountNotFoundError("Account profile not found.", code="PROFILE_NOT_FOUND")
        return ok("Username availability checked.", data=check_username_available(
            kwargs.get("username"), my_account_id=row.account_id, my_username=row.username,
        ))
    except AccountError as exc:
        return _failure(exc)
    except Exception:
        frappe.log_error(frappe.get_traceback(), "AOS Username Availability Failed")
        return fail("Failed to check username.", error="INTERNAL_ERROR")


def resolve_username_impl(**kwargs):
    current_user, err = require_login()
    if err:
        return err
    set_private_no_store()
    limited = rate_limit(
        key=rate_limit_key("accounts", "username", "resolve", "user", current_user),
        ttl_seconds=60, limit=RESOLVE_USERNAME_LIMIT_PER_MINUTE_PER_USER,
        message="Too many username lookups. Please try again shortly.",
    )
    if limited:
        return limited
    try:
        _reject_unknown_fields(kwargs, allowed={"username"})
        username = normalize_username(kwargs.get("username"))
        account_id = frappe.db.get_value("AOS Profile", {"username": username}, "name")
        if not account_id:
            raise AccountNotFoundError("Account not found.")
        data = AccountProfileService().get_public_profile(reference=account_id, viewer=current_user)
        if data.get("username") != username:
            raise AccountNotFoundError("Account not found.")
        return ok("Profile fetched.", data=data)
    except AccountError as exc:
        return _failure(exc)
    except Exception:
        frappe.log_error(frappe.get_traceback(), "AOS Resolve Username Failed")
        return fail("Failed to resolve username.", error="INTERNAL_ERROR")


def update_my_profile_impl(**kwargs):
    current_user, err = require_login()
    if err:
        return err
    set_private_no_store()

    rl = rate_limit(
        key=rate_limit_key("accounts", "profile", "update", "my", "user", current_user),
        ttl_seconds=60,
        limit=UPDATE_MY_PROFILE_LIMIT_PER_MINUTE_PER_USER,
        message="Too many profile updates. Please slow down.",
    )
    if rl:
        return rl

    if "username" in kwargs:
        username_rl = rate_limit(
            key=rate_limit_key("accounts", "username", "update", "user", current_user),
            ttl_seconds=3600, limit=USERNAME_CHANGE_LIMIT_PER_HOUR_PER_USER,
            message="Too many username changes. Please try again later.",
        )
        if username_rl:
            return username_rl

    if "avatar_media_id" in kwargs or "remove_avatar" in kwargs:
        avatar_rl = rate_limit(
            key=rate_limit_key("accounts", "avatar", "update", "user", current_user),
            ttl_seconds=3600,
            limit=AVATAR_CHANGE_LIMIT_PER_HOUR_PER_USER,
            message="Too many avatar changes. Please try again later.",
        )
        if avatar_rl:
            return avatar_rl

    try:
        data = AccountProfileService().update_profile(user=current_user, payload=kwargs)
        return ok("Profile updated.", data=data)
    except AccountError as exc:
        frappe.db.rollback()
        return _failure(exc)
    except Exception:
        frappe.db.rollback()
        frappe.log_error(frappe.get_traceback(), "AOS Update My Profile Failed")
        return fail("Failed to update profile.", error="INTERNAL_ERROR")
