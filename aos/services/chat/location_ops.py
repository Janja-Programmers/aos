"""Chat-owned static/live location sharing with bounded consent, access, and retention.

Maps is intentionally not a persistence or tracking service. One location share is
attached to one durable Chat message. All coordinates are private Chat state.
"""
from __future__ import annotations

from datetime import timedelta
from typing import Any

import frappe
from frappe.utils import get_datetime, now_datetime

from aos.api.shared.auth import require_login
from aos.api.shared.rate_limit import rate_limit, rate_limit_key
from aos.api.shared.responses import fail, ok
from aos.services.chat.errors import ChatError
from aos.services.chat.events import publish_after_commit
from aos.services.chat.location_validation import location_coordinates
from aos.services.chat.lock import authorize_locked_conversation
from aos.services.chat.membership import active_members, require_active_membership
from aos.services.chat.repository import lock_conversations
from aos.services.maps.spatial import route_destination

MAX_UPDATE_REQUESTS_PER_MINUTE = 30
MAX_READ_REQUESTS_PER_MINUTE = 90
POSITION_INTERVAL_SECONDS = 4
LIVE_ROUTE_MAX_AGE_SECONDS = 120


def create_location_share(*, message_id: str, conversation_id: str, owner: str, share: dict[str, Any]) -> None:
    """Called inside the same transaction that creates the canonical Chat message."""
    now = now_datetime()
    duration = share.get("duration_seconds") if share["kind"] == "live" else None
    if duration:
        # send_message_for_user already holds the conversation-row lock; concurrent
        # sends cannot create competing live sessions for the same sender/chat.
        existing = frappe.db.sql(
            """SELECT name FROM `tabAOS Chat Location`
               WHERE conversation=%s AND owner=%s AND kind='live'
                 AND status='active' AND expires_at>%s LIMIT 1""",
            (conversation_id, owner, now), pluck=True,
        )
        if existing:
            raise ChatError("Stop the existing live location before starting another in this chat.",
                            code="CHAT_CONFLICT", http_status=409)
    doc = frappe.new_doc("AOS Chat Location")
    doc.message = message_id
    doc.conversation = conversation_id
    doc.owner = owner
    doc.kind = share["kind"]
    doc.status = "active" if duration else "static"
    doc.latitude = share["latitude"]
    doc.longitude = share["longitude"]
    # Frappe Float columns are NOT NULL; 0.0 is the internal marker for unknown GPS accuracy.
    doc.accuracy_m = share.get("accuracy_m") if share.get("accuracy_m") is not None else 0.0
    doc.label = share.get("label")
    doc.started_at = now
    doc.last_position_at = now
    doc.expires_at = now + timedelta(seconds=duration) if duration else None
    doc.duration_seconds = duration
    doc.position_sequence = 0
    doc.insert(ignore_permissions=True)


def _effective_status(row: Any, *, now, owner_authorized: bool = True) -> str:
    status = str(row.status)
    if status == "active" and not owner_authorized:
        return "revoked"
    if status == "active" and row.expires_at and get_datetime(row.expires_at) <= now:
        return "expired"
    return status


def _public_location(row: Any, *, now, owner_authorized: bool = True) -> dict[str, Any]:
    status = _effective_status(row, now=now, owner_authorized=owner_authorized)
    visible = status in {"active", "static"}
    accuracy = float(row.accuracy_m or 0) if visible else 0.0
    return {
        "kind": str(row.kind),
        "status": status,
        "latitude": float(row.latitude) if visible and row.latitude is not None else None,
        "longitude": float(row.longitude) if visible and row.longitude is not None else None,
        # A value of zero denotes missing accuracy in Frappe's non-null Float column.
        "accuracy_m": accuracy if accuracy > 0 else None,
        "label": row.label if visible else None,
        "duration_seconds": int(row.duration_seconds) if row.duration_seconds else None,
        "started_at": row.started_at,
        "expires_at": row.expires_at,
        "last_updated_at": row.last_position_at if visible else None,
    }


def location_payloads(message_ids: list[str]) -> dict[str, dict[str, Any]]:
    """Projection only. Caller has already authorized each message for this viewer.

    Coordinates never enter a shared provider cache or response for expired sessions.
    Active live locations also require that the original sender is still an active
    member of the group with visibility covering the original message.
    """
    ids = list(dict.fromkeys(str(v) for v in message_ids if v))[:200]
    if not ids:
        return {}
    rows = frappe.db.sql(
        """SELECT l.*, p.status AS owner_member_status, p.visible_from AS owner_visible_from,
                  m.creation AS message_created_at, m.deleted_for_everyone AS is_deleted
           FROM `tabAOS Chat Location` l
           JOIN `tabAOS Message` m ON m.name = l.message
           LEFT JOIN `tabAOS Conversation Participant` p
             ON p.conversation = l.conversation AND p.user = l.owner
           WHERE l.message IN %(ids)s""",
        {"ids": tuple(ids)}, as_dict=True,
    )
    now = now_datetime()
    result = {}
    for row in rows:
        if int(row.is_deleted or 0):
            continue
        owner_ok = (
            row.owner_member_status == "active" and
            row.owner_visible_from is not None and
            get_datetime(row.owner_visible_from) <= get_datetime(row.message_created_at)
        )
        result[str(row.message)] = _public_location(row, now=now, owner_authorized=owner_ok)
    return result


def _visible_message(*, message_id: str, viewer: str, lock_token: str | None):
    """Apply Chat Lock, membership, per-user clear/hide, and join boundaries."""
    from aos.services.chat.message_mutations import _message_for_user
    msg, conversation, membership = _message_for_user(message_id, viewer, lock_token=lock_token)
    if not msg or int(msg.deleted_for_everyone or 0) or msg.message_type != "location":
        raise ChatError("Location message not found.", code="CHAT_NOT_FOUND", http_status=404)
    if msg.creation < membership.visible_from:
        raise ChatError("Location message not found.", code="CHAT_NOT_FOUND", http_status=404)
    from aos.services.chat.message_ops import _ensure_direct_social_policy
    if _ensure_direct_social_policy(conversation, sender=viewer, recipients=[str(msg.sender)] if msg.sender != viewer else [
        str(m.user) for m in active_members(msg.conversation) if str(m.user) != viewer
    ]):
        raise ChatError("Location message unavailable.", code="CHAT_NOT_FOUND", http_status=404)
    return msg


def shared_route_destination(location, *, now):
    """A destination is a snapshot, never a live-tracking authorization token."""
    if location.get("kind") == "live" and location.get("status") == "active":
        try:
            age = (now - get_datetime(location["last_updated_at"])).total_seconds() if location.get("last_updated_at") else None
        except (TypeError, ValueError, OverflowError):
            return None
        if age is None or not 0 <= age <= LIVE_ROUTE_MAX_AGE_SECONDS:
            return None
    elif not (location.get("kind") == "static" and location.get("status") == "static"):
        return None
    return route_destination(location.get("latitude"), location.get("longitude"))


def get_shared_location_impl(**kwargs):
    user, err = require_login()
    if err: return err
    if limited := rate_limit(key=rate_limit_key("chat", "get_shared_location", user), ttl_seconds=60,
                              limit=MAX_READ_REQUESTS_PER_MINUTE, message="Too many location requests."):
        return limited
    message_id = kwargs.get("message_id")
    msg = _visible_message(message_id=message_id, viewer=user, lock_token=kwargs.get("lock_token"))
    location = location_payloads([message_id]).get(message_id)
    if not location:
        raise ChatError("Location message not found.", code="CHAT_NOT_FOUND", http_status=404)
    if msg.sender == user and location["kind"] == "live":
        seq = frappe.db.get_value("AOS Chat Location", {"message":message_id}, "position_sequence")
        location["next_sequence"] = int(seq or 0) + 1
    return ok("Location loaded.", data={"message_id":message_id,"conversation_id":msg.conversation,"location":location,
                                        "route_destination": shared_route_destination(location, now=now_datetime())})


def _lock_location(message_id: str):
    records = frappe.db.sql(
        "SELECT * FROM `tabAOS Chat Location` WHERE message=%s LIMIT 1 FOR UPDATE",
        (message_id,), as_dict=True,
    )
    if not records:
        raise ChatError("Location message not found.", code="CHAT_NOT_FOUND", http_status=404)
    return records[0]


def _notify_location(*, conversation_id: str, message_id: str, message_created_at, owner: str, change: str) -> None:
    # Never broadcast precise coordinates. Clients must fetch with current authorization.
    for member in active_members(conversation_id):
        if member.visible_from and get_datetime(member.visible_from) > get_datetime(message_created_at):
            continue
        if member.user:
            publish_after_commit(
                event="aos_chat_location_updated",
                message={"conversation_id":conversation_id,"message_id":message_id,"change":change},
                user=str(member.user),
            )


def update_live_location_impl(**kwargs):
    user, err = require_login()
    if err: return err
    if limited := rate_limit(key=rate_limit_key("chat", "update_live_location", user), ttl_seconds=60,
                              limit=MAX_UPDATE_REQUESTS_PER_MINUTE, message="Too many live-location updates."):
        return limited
    message_id = kwargs.get("message_id")
    point = location_coordinates({k:kwargs[k] for k in ("latitude", "longitude", "accuracy_m") if k in kwargs})
    seq = kwargs.get("sequence")
    if type(seq) is not int or seq < 1 or seq > 2_147_483_647:
        raise ChatError("sequence must be a positive integer.", code="CHAT_INVALID_REQUEST", http_status=422)
    conv_id = frappe.db.get_value("AOS Message", message_id, "conversation")
    if not conv_id:
        raise ChatError("Location message not found.", code="CHAT_NOT_FOUND", http_status=404)
    lock_conversations([conv_id])
    msg = _visible_message(message_id=message_id, viewer=user, lock_token=kwargs.get("lock_token"))
    if msg.sender != user:
        raise ChatError("Only the location owner may update it.", code="CHAT_ACCESS_DENIED", http_status=403)
    row = _lock_location(message_id)
    if row.kind != "live":
        raise ChatError("Only live locations may be updated.", code="CHAT_INVALID_STATE", http_status=409)
    now = now_datetime()
    if _effective_status(row, now=now) != "active":
        raise ChatError("Live location has ended.", code="CHAT_INVALID_STATE", http_status=409)
    if seq <= int(row.position_sequence or 0):
        return ok("Duplicate location update ignored.", data={"message_id":message_id,"location":_public_location(row,now=now)})
    if row.last_position_at and (now - get_datetime(row.last_position_at)).total_seconds() < POSITION_INTERVAL_SECONDS:
        raise ChatError("Location update too frequent.", code="CHAT_RATE_LIMITED", http_status=429)
    # Optional accuracy must not write NULL into a Frappe Float (NOT NULL) column.
    db_point = {**point, "accuracy_m": point["accuracy_m"] if point["accuracy_m"] is not None else 0.0}
    frappe.db.set_value("AOS Chat Location", row.name, {
        **db_point,"position_sequence":seq,"last_position_at":now,
    }, update_modified=False)
    row.update(point)
    row.position_sequence = seq
    row.last_position_at = now
    _notify_location(conversation_id=conv_id, message_id=message_id, message_created_at=msg.creation, owner=user, change="position")
    return ok("Live location updated.", data={"message_id":message_id,"location":_public_location(row,now=now)})


def stop_live_location_impl(**kwargs):
    """Always allow the original sender to revoke an active live share.

    Revocation is a consent/safety operation, not a read operation. A sender may
    have cleared/hidden the Chat message, lost conversation membership, or lost
    a Chat Lock token; none of those circumstances may prevent stopping GPS
    sharing. Never authorize by a client-provided conversation or owner ID.
    """
    user, err = require_login()
    if err:
        return err
    message_id = kwargs.get("message_id")
    message = frappe.db.get_value(
        "AOS Message", message_id,
        ["conversation", "sender", "message_type", "creation"],
        as_dict=True,
    )
    # Check ownership before reading or locking the private share. Return the
    # same not-found response for nonowners and nonexistent message IDs.
    if not message or message.sender != user or message.message_type != "location":
        raise ChatError("Location message not found.", code="CHAT_NOT_FOUND", http_status=404)
    conversation_id = str(message.conversation)
    lock_conversations([conversation_id])
    row = _lock_location(message_id)
    if row.kind != "live":
        raise ChatError("This is not a live location.", code="CHAT_INVALID_STATE", http_status=409)

    now = now_datetime()
    status = _effective_status(row, now=now)
    if row.status == "active":
        # A scheduled expiry and a manual stop race on the same locked row;
        # exactly one transition wins. Coordinate purging is transactional.
        final_status = "stopped" if status == "active" else "expired"
        terminate_location(message_id, status=final_status, ended_at=now)
        _notify_location(
            conversation_id=conversation_id, message_id=message_id,
            message_created_at=message.creation, owner=user, change="ended",
        )
        status = final_status
    # Idempotent stop: never resurrect coordinates or emit duplicate events.
    row.status = status
    row.latitude = row.longitude = row.accuracy_m = row.last_position_at = None
    row.label = None
    return ok("Location sharing stopped.", data={
        "message_id": message_id, "location": _public_location(row, now=now),
    })


def terminate_location(message_id: str, *, status: str, ended_at=None) -> None:
    """Erase coordinates on termination without violating Frappe Float NOT NULL.

    Once status is terminal, 0.0 values are erasure markers rather than GPS
    coordinates. Location responses expose no position for terminal states.
    """
    frappe.db.sql(
        """UPDATE `tabAOS Chat Location`
           SET status=%s, latitude=0, longitude=0, accuracy_m=0, label=NULL,
               last_position_at=NULL, ended_at=%s
           WHERE message=%s AND kind='live' AND status='active'""",
        (status, ended_at or now_datetime(), message_id),
    )


def revoke_location(message_id: str) -> None:
    """Called when a location message is deleted for everyone."""
    frappe.db.sql(
        """UPDATE `tabAOS Chat Location`
           SET status='revoked', latitude=0, longitude=0, accuracy_m=0, label=NULL,
               last_position_at=NULL, ended_at=%s
           WHERE message=%s AND status IN ('static','active')""",
        (now_datetime(),message_id),
    )


def expire_live_locations() -> None:
    """One-minute scheduler: enforce expiry and destroy latest precise coordinates.

    Read-side projection also enforces expiry immediately, independent of worker health.
    """
    now = now_datetime()
    rows = frappe.db.sql(
        """SELECT l.name, l.message, l.conversation, l.owner, m.creation
           FROM `tabAOS Chat Location` l JOIN `tabAOS Message` m ON m.name=l.message
           WHERE l.kind='live' AND l.status='active' AND l.expires_at<=%s
           ORDER BY l.expires_at, l.name LIMIT 200 FOR UPDATE""",(now,),as_dict=True,
    )
    for row in rows:
        terminate_location(str(row.message),status="expired",ended_at=now)
        _notify_location(conversation_id=row.conversation,message_id=row.message,
                         message_created_at=row.creation,owner=row.owner,change="expired")


def revoke_owner_live_locations(conversation_id: str, owner: str) -> None:
    """Bulk-revoke the owner's active sessions in one conversation.

    Used for membership removal, account disable, and sender-side clear/hide.
    A single coordinate-free refresh hint avoids per-message fanout storms.
    """
    frappe.db.sql(
        """UPDATE `tabAOS Chat Location`
           SET status='revoked', latitude=0, longitude=0, accuracy_m=0, label=NULL,
               last_position_at=NULL, ended_at=%s
           WHERE conversation=%s AND owner=%s AND kind='live' AND status='active'""",
        (now_datetime(), conversation_id, owner),
    )
    for member in active_members(conversation_id):
        publish_after_commit(
            event="aos_chat_location_updated",
            message={"conversation_id":conversation_id,"change":"refresh"},
            user=str(member.user),
        )
