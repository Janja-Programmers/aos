"""Authenticated AOS in-app Notification Center APIs."""

from __future__ import annotations

import uuid
from typing import Any

import frappe

from aos.api.shared.auth import require_login
from aos.api.shared.rate_limit import rate_limit
from aos.api.shared.responses import fail, ok
from aos.services.accounts.http import set_private_no_store
from aos.services.notifications.realtime import publish_group_state_after_commit, publish_state_after_commit
from aos.services.notifications.contracts import CATEGORY_ALL, CATEGORY_TYPES, NOTIFICATION_TYPES, VALID_CATEGORIES
from aos.services.notifications.aggregation import (
    AggregationUnavailable, InvalidAggregationCursor, aggregation_enabled, grouped_count, grouped_page,
    locked_group_members,
)
from aos.services.notifications.repository import count_visible_notifications, get_unread_count, inbox_row_visible
from aos.services.notifications.serializers import serialize_notifications
from aos.services.notifications.validation import (
    NotificationInputError,
    reject_unknown_fields,
    require_identifier,
)

from .constants import (
    CLEAR_NOTIFICATIONS_LIMIT_PER_MINUTE_PER_USER,
    DELETE_NOTIFICATION_LIMIT_PER_MINUTE_PER_USER,
    LIST_NOTIFICATIONS_LIMIT_PER_MINUTE_PER_USER,
    MARK_ALL_NOTIFICATIONS_READ_LIMIT_PER_MINUTE_PER_USER,
    MARK_NOTIFICATION_READ_LIMIT_PER_MINUTE_PER_USER,
    NOTIFICATION_DEFAULT_LIMIT,
    NOTIFICATION_MAX_LIMIT,
)


def _input_error(message: str):
    return fail(message, error="INVALID_NOTIFICATION_INPUT", http_status=400)


def _grouped_mode(value):
    if value is None or value is False or str(value) == "0":
        return False
    if value is True or str(value) == "1":
        if aggregation_enabled():
            return True
        raise NotificationInputError("Grouped notifications are not enabled.")
    raise NotificationInputError("grouped must be 0 or 1.")


def _unread(user, grouped):
    return grouped_count(user, unread_only=True) if grouped else get_unread_count(user)


def _aggregation_unavailable():
    return fail("Grouped inbox temporarily unavailable. Retry or use the individual inbox.",
                error="NOTIFICATION_GROUPS_UNAVAILABLE", http_status=503)


def _rollback_savepoint(savepoint: str) -> None:
    try:
        frappe.db.rollback(save_point=savepoint)
    except Exception:
        pass


def _resolve_category(value):
    category = str(value or CATEGORY_ALL).strip().lower()
    if category not in VALID_CATEGORIES:
        return None, None, _input_error(
            "Invalid notification category. Allowed values are: "
            f"{', '.join(VALID_CATEGORIES)}."
        )
    notification_types = CATEGORY_TYPES.get(category)
    if category == CATEGORY_ALL:
        notification_types = tuple(sorted(NOTIFICATION_TYPES))
    return category, notification_types, None


def _resolve_limit(value):
    try:
        limit = int(value or NOTIFICATION_DEFAULT_LIMIT)
    except (TypeError, ValueError):
        return None, _input_error("limit must be a valid integer.")
    if limit < 1 or limit > NOTIFICATION_MAX_LIMIT:
        return None, _input_error(f"limit must be between 1 and {NOTIFICATION_MAX_LIMIT}.")
    return limit, None


def _build_notification_filters(*, current_user: str, notification_types: tuple[str, ...] | None = None):
    filters: dict[str, Any] = {"user": current_user}
    if notification_types:
        filters["type"] = ("in", list(notification_types))
    return filters


def _get_cursor(*, notification_id: str, current_user: str, notification_types: tuple[str, ...] | None):
    filters = _build_notification_filters(
        current_user=current_user,
        notification_types=notification_types,
    )
    filters["name"] = notification_id
    return frappe.db.get_value("AOS Notification", filters, ["creation", "name"], as_dict=True)


def _list_rows(
    *,
    current_user: str,
    notification_types: tuple[str, ...] | None,
    cursor: dict[str, Any] | None,
    limit: int,
):
    conditions = ["`user` = %s"]
    params: list[Any] = [current_user]
    if notification_types:
        placeholders = ", ".join(["%s"] * len(notification_types))
        conditions.append(f"`type` IN ({placeholders})")
        params.extend(notification_types)
    if cursor:
        conditions.append("(`creation` < %s OR (`creation` = %s AND `name` < %s))")
        params.extend([cursor["creation"], cursor["creation"], cursor["name"]])
    params.append(limit + 1)
    return frappe.db.sql(
        f"""
        SELECT
            `name`, `type`, `title`, `body`, `actor`, `payload`, `is_read`, `creation`
        FROM `tabAOS Notification`
        WHERE {' AND '.join(conditions)}
        ORDER BY `creation` DESC, `name` DESC
        LIMIT %s
        """,
        tuple(params),
        as_dict=True,
    )


def list_notifications_impl(**kwargs):
    set_private_no_store()
    current_user, err = require_login()
    if err:
        return err
    rl = rate_limit(
        key=f"aos:notifications:list:user:{current_user}",
        ttl_seconds=60,
        limit=LIST_NOTIFICATIONS_LIMIT_PER_MINUTE_PER_USER,
        message="Too many requests. Please try again shortly.",
    )
    if rl:
        return rl
    try:
        reject_unknown_fields(kwargs, allowed={"category", "limit", "before", "grouped"})
        grouped = _grouped_mode(kwargs.get("grouped"))
    except NotificationInputError as exc:
        return _input_error(str(exc))
    category, notification_types, category_err = _resolve_category(kwargs.get("category"))
    if category_err:
        return category_err
    limit, limit_err = _resolve_limit(kwargs.get("limit"))
    if limit_err:
        return limit_err
    before = str(kwargs.get("before") or "").strip() or None
    if before and len(before) > (2048 if grouped else 180):
        return _input_error("Invalid 'before' notification for the selected category.")

    try:
        if grouped:
            items, next_cursor = grouped_page(current_user, category, notification_types, before=before, limit=limit)
            return ok("Notifications fetched.", data={"category": category, "items": items,
                "unread_count": _unread(current_user, True), "next_cursor": next_cursor})
        cursor = None
        if before:
            cursor = _get_cursor(
                notification_id=before,
                current_user=current_user,
                notification_types=notification_types,
            )
            if not cursor:
                return _input_error("Invalid 'before' notification for the selected category.")
        # Fill a page with authorized rows, rather than leaking hidden event IDs
        # as cursors or returning a prematurely empty page.
        visible = []
        while len(visible) <= limit:
            rows = _list_rows(
                current_user=current_user,
                notification_types=notification_types,
                cursor=cursor,
                limit=max(100, limit),
            )
            visible.extend(row for row in rows if inbox_row_visible(current_user, row))
            if len(rows) <= max(100, limit):
                break
            cursor = rows[-1]
        has_more = len(visible) > limit
        page = visible[:limit]
        return ok(
            "Notifications fetched.",
            data={
                "category": category,
                "items": serialize_notifications(page),
                "unread_count": get_unread_count(current_user),
                "next_cursor": page[-1].name if has_more and page else None,
            },
        )
    except InvalidAggregationCursor:
        return _input_error("Invalid or expired grouped inbox cursor.")
    except AggregationUnavailable:
        return _aggregation_unavailable()
    except Exception:
        frappe.log_error(frappe.get_traceback(), "AOS List Notifications Failed")
        return fail("Failed to fetch notifications.", error="INTERNAL_ERROR")


def mark_notification_read_impl(**kwargs):
    set_private_no_store()
    current_user, err = require_login()
    if err:
        return err
    rl = rate_limit(
        key=f"aos:notifications:read:user:{current_user}",
        ttl_seconds=60,
        limit=MARK_NOTIFICATION_READ_LIMIT_PER_MINUTE_PER_USER,
        message="Too many requests. Please try again shortly.",
    )
    if rl:
        return rl
    try:
        reject_unknown_fields(kwargs, allowed={"notification_id", "grouped"})
        grouped = _grouped_mode(kwargs.get("grouped"))
        notification_id = require_identifier(kwargs.get("notification_id"), field="notification_id")
    except NotificationInputError as exc:
        return _input_error(str(exc))
    savepoint = f"aos_notification_read_{uuid.uuid4().hex[:10]}"
    try:
        frappe.db.savepoint(savepoint)
        rows = frappe.db.sql(
            f"""
            SELECT name, is_read, type, actor, payload, creation
            FROM `tabAOS Notification`
            WHERE name = %s AND user = %s
            LIMIT 1
            {"" if grouped else "FOR UPDATE"}
            """,
            (notification_id, current_user),
            as_dict=True,
        )
        row = rows[0] if rows else None
        if not row or not inbox_row_visible(current_user, row):
            return fail("Notification not found.", error="NOTIFICATION_NOT_FOUND", http_status=404)
        members = locked_group_members(current_user, row) if grouped else [row]
        if not any(member["name"] == notification_id for member in members):
            return fail("Notification not found.", error="NOTIFICATION_NOT_FOUND", http_status=404)
        unread_ids = [member["name"] for member in members if not bool(int(member.get("is_read") or 0))]
        if unread_ids:
            frappe.db.sql(
                "UPDATE `tabAOS Notification` SET is_read = 1 WHERE user = %(user)s AND name IN %(ids)s AND is_read = 0",
                {"user": current_user, "ids": tuple(unread_ids)},
            )
        unread_count = _unread(current_user, grouped)
        if unread_ids:
            publish = publish_group_state_after_commit if grouped else publish_state_after_commit
            publish(user=current_user, action="read", notification_id=notification_id)
        return ok(
            "Notification marked as read.",
            data={
                "notification_id": notification_id,
                "unread_count": unread_count,
            },
        )
    except AggregationUnavailable:
        _rollback_savepoint(savepoint)
        return _aggregation_unavailable()
    except Exception:
        _rollback_savepoint(savepoint)
        frappe.log_error(frappe.get_traceback(), "AOS Mark Notification Read Failed")
        return fail("Failed to update notification.", error="INTERNAL_ERROR")


def mark_all_notifications_read_impl(**kwargs):
    set_private_no_store()
    current_user, err = require_login()
    if err:
        return err
    rl = rate_limit(
        key=f"aos:notifications:read_all:user:{current_user}",
        ttl_seconds=60,
        limit=MARK_ALL_NOTIFICATIONS_READ_LIMIT_PER_MINUTE_PER_USER,
        message="Too many requests. Please try again shortly.",
    )
    if rl:
        return rl
    try:
        reject_unknown_fields(kwargs, allowed={"grouped"})
        grouped = _grouped_mode(kwargs.get("grouped"))
    except NotificationInputError as exc:
        return _input_error(str(exc))
    savepoint = f"aos_notification_read_all_{uuid.uuid4().hex[:10]}"
    try:
        frappe.db.savepoint(savepoint)
        unread_before = _unread(current_user, grouped)
        if unread_before:
            frappe.db.sql(
                "UPDATE `tabAOS Notification` SET is_read = 1 WHERE user = %s AND is_read = 0",
                (current_user,),
            )
        unread_count = _unread(current_user, grouped)
        if unread_before:
            publish_state_after_commit(user=current_user, action="read_all")
        return ok(
            "All notifications marked as read.",
            data={"unread_count": unread_count},
        )
    except AggregationUnavailable:
        _rollback_savepoint(savepoint)
        return _aggregation_unavailable()
    except Exception:
        _rollback_savepoint(savepoint)
        frappe.log_error(frappe.get_traceback(), "AOS Mark All Notifications Read Failed")
        return fail("Failed to update notifications.", error="INTERNAL_ERROR")


def delete_notification_impl(**kwargs):
    set_private_no_store()
    current_user, err = require_login()
    if err:
        return err
    rl = rate_limit(
        key=f"aos:notifications:delete:user:{current_user}",
        ttl_seconds=60,
        limit=DELETE_NOTIFICATION_LIMIT_PER_MINUTE_PER_USER,
        message="Too many requests. Please try again shortly.",
    )
    if rl:
        return rl
    try:
        reject_unknown_fields(kwargs, allowed={"notification_id", "grouped"})
        grouped = _grouped_mode(kwargs.get("grouped"))
        notification_id = require_identifier(kwargs.get("notification_id"), field="notification_id")
    except NotificationInputError as exc:
        return _input_error(str(exc))
    savepoint = f"aos_notification_delete_{uuid.uuid4().hex[:10]}"
    try:
        frappe.db.savepoint(savepoint)
        locked = frappe.db.sql(
            f"""
            SELECT name, type, actor, payload, is_read, creation
            FROM `tabAOS Notification`
            WHERE name = %s AND user = %s
            LIMIT 1
            {"" if grouped else "FOR UPDATE"}
            """,
            (notification_id, current_user),
            as_dict=True,
        )
        if not locked or not inbox_row_visible(current_user, locked[0]):
            return fail("Notification not found.", error="NOTIFICATION_NOT_FOUND", http_status=404)
        members = locked_group_members(current_user, locked[0]) if grouped else locked
        ids = [member["name"] for member in members]
        if notification_id not in ids:
            return fail("Notification not found.", error="NOTIFICATION_NOT_FOUND", http_status=404)
        frappe.db.sql("DELETE FROM `tabAOS Notification` WHERE user = %(user)s AND name IN %(ids)s",
                      {"user": current_user, "ids": tuple(ids)})
        unread_count = _unread(current_user, grouped)
        publish = publish_group_state_after_commit if grouped else publish_state_after_commit
        publish(user=current_user, action="deleted", notification_id=notification_id)
        return ok(
            "Notification deleted.",
            data={
                "notification_id": notification_id,
                "unread_count": unread_count,
            },
        )
    except AggregationUnavailable:
        _rollback_savepoint(savepoint)
        return _aggregation_unavailable()
    except Exception:
        _rollback_savepoint(savepoint)
        frappe.log_error(frappe.get_traceback(), "AOS Delete Notification Failed")
        return fail("Failed to delete notification.", error="INTERNAL_ERROR")


def clear_notifications_impl(**kwargs):
    set_private_no_store()
    current_user, err = require_login()
    if err:
        return err
    rl = rate_limit(
        key=f"aos:notifications:clear:user:{current_user}",
        ttl_seconds=60,
        limit=CLEAR_NOTIFICATIONS_LIMIT_PER_MINUTE_PER_USER,
        message="Too many requests. Please try again shortly.",
    )
    if rl:
        return rl
    try:
        reject_unknown_fields(kwargs, allowed={"category", "grouped"})
        grouped = _grouped_mode(kwargs.get("grouped"))
    except NotificationInputError as exc:
        return _input_error(str(exc))
    category, notification_types, category_err = _resolve_category(kwargs.get("category"))
    if category_err:
        return category_err
    savepoint = f"aos_notification_clear_{uuid.uuid4().hex[:10]}"
    try:
        frappe.db.savepoint(savepoint)
        filters = _build_notification_filters(
            current_user=current_user,
            notification_types=notification_types,
        )
        deleted_count = (grouped_count(current_user, notification_types) if grouped
                         else count_visible_notifications(current_user, notification_types))
        if frappe.db.count("AOS Notification", filters=filters):
            individual_deleted_count = count_visible_notifications(current_user, notification_types) if grouped else deleted_count
            frappe.db.delete("AOS Notification", filters)
        else:
            individual_deleted_count = 0
        unread_count = _unread(current_user, grouped)
        if individual_deleted_count:
            publish_state_after_commit(user=current_user, action="cleared", category=category,
                                       deleted_count=individual_deleted_count)
        return ok(
            "Notifications cleared." if deleted_count else "No notifications to clear.",
            data={
                "category": category,
                "deleted_count": deleted_count,
                "unread_count": unread_count,
            },
        )
    except AggregationUnavailable:
        _rollback_savepoint(savepoint)
        return _aggregation_unavailable()
    except Exception:
        _rollback_savepoint(savepoint)
        frappe.log_error(frappe.get_traceback(), "AOS Clear Notifications Failed")
        return fail("Failed to clear notifications.", error="INTERNAL_ERROR")
