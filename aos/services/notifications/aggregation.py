"""Opt-in inbox projection. Stored notification and delivery rows stay authoritative."""
from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from datetime import datetime, timedelta

import frappe
from frappe.utils import now_datetime

from aos.services.notifications.contracts import NOTIFICATION_TYPES
from aos.services.notifications.repository import count_visible_notifications, inbox_row_visible
from aos.services.notifications.serializers import serialize_notifications
from aos.services.shorts.cursor import decode_cursor, encode_cursor
from aos.services.shorts.identity import COMMENT_ID_RE, SHORT_ID_RE

GROUP_TYPES = frozenset({"short_like", "short_comment_like", "short_repost"})
SCAN_LIMIT = 25_000
BATCH_SIZE = 100
CURSOR_TTL = timedelta(minutes=30)


class AggregationUnavailable(RuntimeError):
    """Never return misleading partial groups or counts on a budget breach."""


class InvalidAggregationCursor(ValueError):
    pass


def aggregation_enabled() -> bool:
    return frappe.conf.get("aos_shorts_notification_aggregation") is True


def position(row):
    return datetime.fromisoformat(str(row["creation"])), str(row["name"])


def bucket(row):
    return position(row)[0].replace(minute=0, second=0, microsecond=0)


def group_key(row):
    kind = row.get("type")
    if kind not in GROUP_TYPES or not row.get("actor"):
        return None
    payload = row.get("payload")
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except (ValueError, TypeError):
            return None
    if not isinstance(payload, Mapping):
        return None
    short = str(payload.get("short_id") or "")
    comment = str(payload.get("comment_id") or "")
    if not SHORT_ID_RE.fullmatch(short):
        return None
    if kind == "short_comment_like" and not COMMENT_ID_RE.fullmatch(comment):
        return None
    return bucket(row), kind, short, comment if kind == "short_comment_like" else ""


def iter_rows(user, types, *, snapshot=None, unread_only=False):
    """Bounded keyset scans; no OFFSET or unbounded SQL result."""
    if not types:
        return
    cursor = None
    scanned = 0
    while True:
        clauses = ["`user` = %(user)s", "`type` IN %(types)s"]
        params = {"user": user, "types": tuple(sorted(types)), "limit": BATCH_SIZE}
        if unread_only:
            clauses.append("`is_read` = 0")
        if snapshot is not None:
            clauses.append("`creation` <= %(snapshot)s")
            params["snapshot"] = snapshot
        if cursor:
            clauses.append("(`creation` < %(created)s OR (`creation` = %(created)s AND `name` < %(name)s))")
            params.update(created=cursor[0], name=cursor[1])
        rows = frappe.db.sql(
            f"""SELECT name, type, title, body, actor, payload, is_read, creation
                FROM `tabAOS Notification` WHERE {' AND '.join(clauses)}
                ORDER BY creation DESC, name DESC LIMIT %(limit)s""",
            params, as_dict=True,
        )
        for row in rows:
            scanned += 1
            if scanned > SCAN_LIMIT:
                raise AggregationUnavailable("Grouped inbox scan limit exceeded.")
            if inbox_row_visible(user, row):
                yield row
        if len(rows) < BATCH_SIZE:
            return
        cursor = position(rows[-1])


def project(rows):
    """Input is already authorized and sorted newest first. One fixed hour at a time."""
    current_bucket = None
    ordered = []
    grouped = {}
    for row in rows:
        hour = bucket(row)
        if hour != current_bucket:
            yield from ordered
            ordered, grouped = [], {}
            current_bucket = hour
        key = group_key(row)
        if key is None:
            ordered.append({"head": row, "key": None, "unread": not bool(int(row.get("is_read") or 0))})
            continue
        entry = grouped.get(key)
        if entry is None:
            entry = {"head": row, "key": key, "unread": False, "actors": set(), "samples": []}
            grouped[key] = entry
            ordered.append(entry)
        entry["unread"] = entry["unread"] or not bool(int(row.get("is_read") or 0))
        actor = row["actor"]
        if actor not in entry["actors"]:
            entry["actors"].add(actor)
            if len(entry["samples"]) < 2:
                entry["samples"].append(row)
    yield from ordered


def grouped_count(user, types=None, *, unread_only=False):
    selected = set(NOTIFICATION_TYPES if types is None else types)
    individual = selected - GROUP_TYPES
    count = count_visible_notifications(user, individual, unread_only=unread_only) if individual else 0
    return count + sum(
        not unread_only or entry["unread"]
        for entry in project(iter_rows(user, selected & GROUP_TYPES, unread_only=unread_only))
    )


def serialize_groups(entries):
    # Resolve public identities in one bounded batch for the selected page only.
    unique = {}
    for entry in entries:
        for row in [entry["head"], *entry.get("samples", [])]:
            unique[row["name"]] = row
    serialized = dict(zip(unique, serialize_notifications(list(unique.values())), strict=True))
    items = []
    for entry in entries:
        item = dict(serialized[entry["head"]["name"]])
        item["is_read"] = not entry["unread"]
        if entry["key"] is not None:
            actors = []
            for row in entry["samples"]:
                public = serialized[row["name"]]
                if public.get("actor") and not public.get("actor_is_deleted"):
                    actors.append({"account_id": public["actor"], "display_name": public.get("actor_display_name"),
                                   "avatar": public.get("actor_avatar")})
            count = len(entry["actors"])
            item["aggregation"] = {"actor_count": count, "actors": actors}
            if count > 1:
                phrase = {"short_like": "liked your short", "short_comment_like": "liked your comment or reply",
                          "short_repost": "reposted your short"}[item["type"]]
                names = [actor["display_name"] for actor in actors if actor.get("display_name")]
                others = count - len(names)
                if not names:
                    subject = f"{count} people"
                elif others:
                    subject = f"{', '.join(names)} and {others} {'other' if others == 1 else 'others'}"
                else:
                    subject = " and ".join(names)
                item["body"] = f"{subject} {phrase}."
        items.append(item)
    return items


def _scope(user, category):
    # Do not embed the internal Frappe User identifier in a readable token.
    return hashlib.sha256(encode_cursor({"recipient": user, "category": category}).encode()).hexdigest()


def _decode_page(before, user, category, now):
    try:
        data = decode_cursor(before)
        if (encode_cursor(data) != before or set(data) != {"kind", "scope", "snapshot", "created", "id"}
                or data["kind"] != "notification-groups-v1" or data["scope"] != _scope(user, category)):
            raise ValueError
        snapshot = datetime.fromisoformat(data["snapshot"])
        cursor = datetime.fromisoformat(data["created"]), data["id"]
        if not isinstance(cursor[1], str) or not cursor[1] or not cursor[0] <= snapshot <= now:
            raise ValueError
        if now - snapshot > CURSOR_TTL:
            raise ValueError
        return snapshot, cursor
    except Exception as exc:
        raise InvalidAggregationCursor("Invalid or expired grouped inbox cursor.") from exc


def grouped_page(user, category, types, *, before, limit):
    now = now_datetime()
    snapshot, cursor = _decode_page(before, user, category, now) if before else (now, None)
    page = []
    for entry in project(iter_rows(user, types, snapshot=snapshot)):
        if cursor and position(entry["head"]) >= cursor:
            continue
        page.append(entry)
        if len(page) > limit:
            break
    has_more = len(page) > limit
    page = page[:limit]
    next_cursor = None
    if has_more:
        created, name = position(page[-1]["head"])
        next_cursor = encode_cursor({"kind": "notification-groups-v1", "scope": _scope(user, category),
                                     "snapshot": str(snapshot), "created": str(created), "id": name})
    return serialize_groups(page), next_cursor


def locked_group_members(user, anchor):
    """Only current visible members at or before the displayed representative.

    Caller owns a savepoint. Lock candidate rows in a deterministic order before
    revalidating each member. A new event above the anchor is never consumed.
    """
    key = group_key(anchor)
    if key is None:
        rows = frappe.db.sql(
            """SELECT name, type, actor, payload, is_read, creation FROM `tabAOS Notification`
               WHERE user = %s AND name = %s LIMIT 1 FOR UPDATE""",
            (user, anchor["name"]), as_dict=True,
        )
        return [row for row in rows if group_key(row) is None and inbox_row_visible(user, row)]
    hour, kind, _short, _comment = key
    created, name = position(anchor)
    rows = frappe.db.sql(
        """SELECT name, type, actor, payload, is_read, creation
           FROM `tabAOS Notification`
           WHERE user = %(user)s AND type = %(kind)s AND creation >= %(hour)s
             AND (creation < %(created)s OR (creation = %(created)s AND name <= %(name)s))
           ORDER BY creation ASC, name ASC LIMIT %(limit)s FOR UPDATE""",
        {"user": user, "kind": kind, "hour": hour, "created": created, "name": name,
         "limit": SCAN_LIMIT + 1}, as_dict=True,
    )
    if len(rows) > SCAN_LIMIT:
        raise AggregationUnavailable("Grouped inbox mutation limit exceeded.")
    return [row for row in rows if group_key(row) == key and inbox_row_visible(user, row)]
