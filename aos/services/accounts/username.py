"""Atomic, non-reusable Accounts usernames (handles).

The reservation primary key is authoritative for claims and former names.
The profile username is the current public projection, never a relation key.
"""

from __future__ import annotations

import datetime as dt
import re
from typing import Any

import frappe
from frappe.utils import get_datetime, now_datetime

from .errors import AccountConflictError, AccountValidationError

_USERNAME_RE = re.compile(r"^[a-z][a-z0-9_]{2,29}$", re.ASCII)
RESERVED_USERNAMES = frozenset({
    "admin", "administrator", "aos", "official", "support", "help", "security",
    "staff", "system", "root", "moderator", "moderation", "verification",
    "null", "undefined", "www", "api", "profile", "profiles", "shorts",
    "chat", "account", "accounts", "sellers", "seller", "team", "contact",
    "privacy", "terms", "login", "register", "logout", "settings", "notifications",
})
USERNAME_CHANGE_COOLDOWN_DAYS = 30
RESERVATION_DOCTYPE = "AOS Username Reservation"


def normalize_username(value: Any) -> str:
    """Canonical ASCII handle without @; reject Unicode lookalikes and controls."""
    if not isinstance(value, str):
        raise AccountValidationError("Invalid username.", code="INVALID_USERNAME")
    value = value.strip()
    if value.startswith("@"):
        value = value[1:]
    normalized = value.lower()
    if not _USERNAME_RE.fullmatch(normalized):
        raise AccountValidationError("Username must be 3-30 letters, numbers or underscores and start with a letter.", code="INVALID_USERNAME")
    if normalized in RESERVED_USERNAMES or normalized.startswith("aos_"):
        raise AccountValidationError("This username is reserved.", code="USERNAME_RESERVED")
    return normalized


def _reservation_owner(username: str) -> str | None:
    return frappe.db.get_value(RESERVATION_DOCTYPE, username, "account_id")


def _is_reserved(username: str) -> bool:
    # Retired usernames retain their primary-key tombstone but no account_id.
    # Existence, not the old owner, determines global availability.
    return bool(frappe.db.exists(RESERVATION_DOCTYPE, username))


def check_username_available(value: Any, *, my_account_id: str | None = None, my_username: str | None = None) -> dict[str, Any]:
    username = normalize_username(value)
    reserved = _is_reserved(username)
    current = bool(reserved and my_account_id and my_username == username and _reservation_owner(username) == my_account_id)
    return {"username": username, "available": current or not reserved, "is_current": current}


def claim_username(profile, value: Any, *, enforce_cooldown: bool = True) -> bool:
    """Call with locked Profile row in same transaction; insert is the race arbiter.

    Reservation rows never transfer between accounts, including after a rename
    or a deleted account's permanent purge. No historical backfill is needed.
    """
    username = normalize_username(value)
    previous = str(getattr(profile, "username", "") or "")
    if username == previous:
        return False
    changed_at = getattr(profile, "username_changed_at", None)
    if previous and enforce_cooldown and changed_at:
        earliest = get_datetime(changed_at) + dt.timedelta(days=USERNAME_CHANGE_COOLDOWN_DAYS)
        if now_datetime() < earliest:
            raise AccountConflictError("Username can only be changed once every 30 days.", code="USERNAME_CHANGE_COOLDOWN")
    # Treat all past usernames as permanently reserved, including the owner's
    # former names; there is no reclaim/transfer path in the client API.
    if _is_reserved(username):
        raise AccountConflictError("Username is unavailable.", code="USERNAME_UNAVAILABLE")
    reservation = frappe.new_doc(RESERVATION_DOCTYPE)
    reservation.username = username
    reservation.account_id = profile.name
    reservation.is_current = 1
    reservation.claimed_at = now_datetime()
    try:
        reservation.insert(ignore_permissions=True)
    except frappe.DuplicateEntryError as exc:
        raise AccountConflictError("Username is unavailable.", code="USERNAME_UNAVAILABLE") from exc
    if previous:
        # Retain only a non-identifying tombstone for retired usernames.
        frappe.db.set_value(
            RESERVATION_DOCTYPE, previous,
            {"account_id": "", "is_current": 0, "retired_at": now_datetime()},
            update_modified=False,
        )
    profile.username = username
    profile.username_changed_at = now_datetime()
    profile.flags.aos_username_change_authorized = True
    return True
