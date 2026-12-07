"""Small query helpers shared by Notification API and realtime delivery."""
from __future__ import annotations

import frappe

from aos.services.notifications.contracts import NOTIFICATION_TYPES
from aos.services.notifications.policy import persistent_notification_suppression_reason
from aos.services.shorts.notification_policy import SHORT_NOTIFICATION_TYPES


def inbox_row_visible(user: str, row) -> bool:
    """Do not change the historical inbox semantics of other domains."""
    if row.get("type") not in SHORT_NOTIFICATION_TYPES:
        return True
    return not persistent_notification_suppression_reason(
        user=user, notification_type=row.get("type"), actor=row.get("actor"), payload=row.get("payload")
    )


def count_visible_notifications(user: str, notification_types=None, *, unread_only: bool = False) -> int:
    """Count only authorized Shorts events, scanning in bounded keyset batches."""
    types = set(NOTIFICATION_TYPES if notification_types is None else notification_types)
    ordinary = sorted(types - SHORT_NOTIFICATION_TYPES)
    shorts = sorted(types & SHORT_NOTIFICATION_TYPES)
    filters = {"user": user}
    if unread_only:
        filters["is_read"] = 0
    count = int(frappe.db.count("AOS Notification", filters={**filters, "type": ("in", ordinary)}) or 0) if ordinary else 0
    if not shorts:
        return count
    cursor = None
    while True:
        conditions = ["`user` = %(user)s", "`type` IN %(types)s"]
        # Named parameters keep cursor and recipient values separate from SQL.
        params = {"user": user, "types": tuple(shorts)}
        if unread_only:
            conditions.append("`is_read` = 0")
        if cursor:
            conditions.append("(`creation` < %(creation)s OR (`creation` = %(creation)s AND `name` < %(name)s))")
            params.update(creation=cursor["creation"], name=cursor["name"])
        rows = frappe.db.sql(
            f"""SELECT name, creation, type, actor, payload FROM `tabAOS Notification`
                WHERE {' AND '.join(conditions)} ORDER BY creation DESC, name DESC LIMIT 100""",
            params, as_dict=True,
        )
        count += sum(inbox_row_visible(user, row) for row in rows)
        if len(rows) < 100:
            return count
        cursor = rows[-1]


def get_unread_count(user: str) -> int:
    user = str(user or "").strip()
    return count_visible_notifications(user, unread_only=True) if user else 0
