"""Transactionally ingested playback events and per-iteration watch checkpoints."""
from __future__ import annotations

import hashlib

import frappe
from frappe.utils import now_datetime

from aos.api.shared.responses import ok

from .analytics import qualifies_view
from .constants import MAX_EVENT_BATCH
from .errors import ShortsError
from .identity import short_view_identity_key
from .policy import distribution_eligible, filter_viewable_rows
from .repository import insert_once as _insert_once
from .repository import insert_short_event_once as _insert_short_event_once
from .validation import parse_json_list


def _playback_checkpoint(short_id: str, actor: str, session: str, playback_id: str, user: str | None):
    """Create/lock exactly one playback row using its UNIQUE key."""
    key = hashlib.sha256(f"{short_id}|{actor}|{session}|{playback_id}".encode()).hexdigest()
    # Most events continue an existing playback. Avoid triggering an expected
    # unique-constraint exception on every watch heartbeat; the unique key
    # still resolves concurrent first-event races in insert_once.
    name = frappe.db.get_value("AOS Short Playback", {"playback_key": key}, "name")
    if not name:
        row, _ = _insert_once(
            "AOS Short Playback",
            {"short": short_id, "user": user, "session_id": session,
             "playback_id": playback_id, "playback_key": key,
             "credited_watch_ms": 0, "qualified": 0},
            {"playback_key": key},
        )
        name = row.name
    frappe.db.sql("SELECT name FROM `tabAOS Short Playback` WHERE name=%s FOR UPDATE", (name,))
    return frappe.get_doc("AOS Short Playback", name)


def ingest_events(*, events, session_id, viewer):
    """Durable telemetry: monotonic watch checkpoints and per-playback views.

    Every playback iteration has a fresh playback_id and events have unique
    event_ids. `watch_total_ms` is total *actively watched* time for the
    iteration (not seek position or a delta). The server credits only the
    increase over its previous locked checkpoint. Milestone events never
    credit watch duration; qualified_view uses the same playback identity.
    """
    user = None if viewer == "Guest" else viewer
    events = parse_json_list(events, field="events", max_items=MAX_EVENT_BATCH)
    session = str(session_id or "").strip()
    if not session or len(session) > 128:
        raise ShortsError("session_id is required for playback events.", code="SHORTS_INVALID_REQUEST")
    actor = user or f"guest:{session}"
    allowed = {"impression", "playback_start", "qualified_view", "watch", "complete", "rewatch", "early_skip", "follow_from_content"}
    prepared = []
    for event in events:
        if not isinstance(event, dict):
            continue
        sid = str(event.get("short_id") or "").strip()
        typ = str(event.get("type") or "").strip().lower()
        playback_id = str(event.get("playback_id") or "").strip()
        event_id = str(event.get("event_id") or "").strip()
        if not sid or typ not in allowed or not playback_id or not event_id or len(playback_id) > 128 or len(event_id) > 128:
            raise ShortsError("Each playback event needs short_id, type, playback_id and event_id.", code="SHORTS_INVALID_REQUEST")
        try:
            watch_total = int(event.get("watch_total_ms") or 0)
            progress_ms = int(event.get("progress_ms") or 0)
        except (TypeError, ValueError) as exc:
            raise ShortsError("Invalid playback event duration.", code="SHORTS_INVALID_REQUEST") from exc
        if watch_total < 0 or progress_ms < 0 or watch_total > 600000 or progress_ms > 600000:
            raise ShortsError("Invalid playback event duration.", code="SHORTS_INVALID_REQUEST")
        if typ in {"watch", "qualified_view"} and "watch_total_ms" not in event:
            raise ShortsError("watch_total_ms is required for watch and qualified_view.", code="SHORTS_INVALID_REQUEST")
        prepared.append((sid, typ, playback_id, event_id, watch_total, progress_ms, event))
    if not prepared:
        return ok("Events accepted.", {"accepted": 0})
    ids = sorted({item[0] for item in prepared})
    rows = frappe.get_all(
        "AOS Short", filters={"name": ["in", ids]},
        fields=["name", "owner", "lifecycle_status", "processing_status", "moderation_status", "audience", "duration_seconds"],
        limit=len(ids),
    )
    # Private owner previews are viewable, but never count as distributed content.
    eligible = [dict(row) for row in rows if distribution_eligible(row)]
    visible = {str(row["name"]): dict(row) for row in filter_viewable_rows(eligible, viewer=user)}
    accepted = 0
    for sid, typ, playback_id, event_id, watch_total, progress_ms, event in prepared:
        short = visible.get(sid)
        if not short:
            continue
        # Only qualified views and watch checkpoints require locked playback
        # state. Other events are independently idempotent durable milestones.
        playback = _playback_checkpoint(sid, actor, session, playback_id, user) if typ in {"qualified_view", "watch"} else None
        if typ == "qualified_view":
            if not qualifies_view(watch_total, duration_seconds=short.get("duration_seconds")):
                continue
            if int(playback.qualified or 0):
                continue
        key_material = f"{sid}|{actor}|{session}|{playback_id}|{typ}"
        if typ != "qualified_view":
            key_material += f"|{event_id}"
        key = hashlib.sha256(key_material.encode()).hexdigest()
        watch_delta = max(0, watch_total - int(playback.credited_watch_ms or 0)) if typ == "watch" else 0
        if typ == "watch" and watch_delta == 0:
            continue
        created = _insert_short_event_once(
            {"short": sid, "user": user, "session_id": session,
             "playback_id": playback_id, "event_type": typ,
             "watch_ms": watch_delta, "progress_ms": progress_ms,
             "source": str(event.get("source") or "")[:120],
             "metadata": event.get("metadata") if isinstance(event.get("metadata"), dict) else None},
            key,
        )
        if not created:
            continue
        if typ == "watch":
            playback.credited_watch_ms = watch_total
            playback.last_seen_at = now_datetime()
            playback.save(ignore_permissions=True)
        elif typ == "qualified_view":
            playback.qualified = 1
            playback.last_seen_at = now_datetime()
            playback.save(ignore_permissions=True)
            identity = short_view_identity_key(short_id=sid, user=user, session_id=session if not user else None)
            _insert_once(
                "AOS Short View",
                {"short": sid, "user": user, "session_id": session if not user else None,
                 "view_date": now_datetime().date(), "qualified": 1,
                 "watch_ms": watch_total, "last_seen_at": now_datetime(), "identity_key": identity},
                {"short": sid, "identity_key": identity},
            )
        accepted += 1
    return ok("Events accepted.", {"accepted": accepted})

