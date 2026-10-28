"""Bounded, viewer-scoped Social graph recommendations.

Only canonical Follow edges define friendship. Cached candidate snapshots are never
an authorization boundary: each page is rechecked against current Accounts,
blocks, follows and persisted dismissals before serialization.
"""

from __future__ import annotations

import hashlib
import uuid
from typing import Any

import frappe
from frappe.utils import now_datetime

from aos.api.shared.db import is_duplicate_entry_error
from aos.services.social.errors import SocialCursorError, SocialValidationError
from aos.services.social.observability import observe
from aos.services.social.policy import SocialPolicy
from aos.services.social.repository import SocialRepository
from aos.services.social.serializers import serialize_users
from aos.services.social.validation import encode_cursor, ensure_known_fields, normalize_target, pagination

SUGGESTION_FIELDS = frozenset({"surface", "limit", "cursor"})
DISMISS_FIELDS = frozenset({"account_id"})
SURFACES = frozenset({"home", "followers", "following", "friends"})
SNAPSHOT_TTL = 180
MAX_SEEDS = 20
MAX_PER_SEED = 24
MAX_CANDIDATES = 560
MAX_FALLBACK = 60
MAX_INBOUND = 24
MAX_DISMISSALS = 500
SUGGESTION_LIMIT = 30
DISMISS_DOCTYPE = "AOS Social Suggestion Dismissal"


def _viewer_key(user: str, surface: str) -> str:
    return f"aos:social:suggestions:v1:{hashlib.sha256(user.encode('utf-8')).hexdigest()}:{surface}"


def _surface(raw: Any) -> str:
    if raw in (None, ""):
        return "home"
    if not isinstance(raw, str) or raw not in SURFACES:
        raise SocialValidationError("Invalid suggestion surface.", code="SOCIAL_INVALID_SUGGESTION_SURFACE")
    return raw


def _cache_get(key: str) -> dict[str, Any] | None:
    # Redis is a performance optimization only. On cursor continuation an
    # unavailable snapshot fails closed rather than returning reordered pages.
    try:
        value = frappe.cache().get_value(key)
    except Exception:
        return None
    if not isinstance(value, dict) or value.get("version") != 1 or not isinstance(value.get("ranked"), list):
        return None
    return value


def _cache_set(key: str, snapshot: dict[str, Any]) -> None:
    try:
        frappe.cache().set_value(key, snapshot, expires_in_sec=SNAPSHOT_TTL)
    except Exception:
        # Initial page remains available even if cache is unhealthy; no cursor
        # is offered without the durable (for this TTL) shared cache snapshot.
        return


class SocialRecommendationRepository:
    """Read existing Social tables using explicit, hard-bounded indexed queries."""

    def seeds(self, viewer: str) -> list[dict[str, Any]]:
        return [dict(row) for row in frappe.db.sql(
            """
            SELECT f.following_user AS user,
                   CASE WHEN reciprocal.name IS NOT NULL THEN 1 ELSE 0 END AS is_friend
            FROM `tabAOS Follow` f
            INNER JOIN `tabAOS Profile` p ON p.user = f.following_user AND p.account_status = 'Active'
            INNER JOIN `tabUser` u ON u.name = f.following_user AND u.enabled = 1
            LEFT JOIN `tabAOS Follow` reciprocal
                ON reciprocal.follower_user = f.following_user AND reciprocal.following_user = f.follower_user
            WHERE f.follower_user = %(viewer)s
              AND NOT EXISTS (
                SELECT 1 FROM `tabAOS User Block` b
                WHERE b.status = 'Active' AND
                 ((b.blocker_user = %(viewer)s AND b.blocked_user = f.following_user)
                   OR (b.blocked_user = %(viewer)s AND b.blocker_user = f.following_user))
              )
            ORDER BY f.creation DESC, f.name DESC LIMIT %(limit)s
            """, {"viewer": viewer, "limit": MAX_SEEDS}, as_dict=True)]

    def second_hop(self, *, viewer: str, seed: str) -> list[dict[str, Any]]:
        return [dict(row) for row in frappe.db.sql(
            """
            SELECT f.following_user AS user,
                   CASE WHEN reciprocal.name IS NOT NULL THEN 1 ELSE 0 END AS reciprocal
            FROM `tabAOS Follow` f
            INNER JOIN `tabAOS Profile` p ON p.user = f.following_user AND p.account_status = 'Active'
            INNER JOIN `tabUser` u ON u.name = f.following_user AND u.enabled = 1
            LEFT JOIN `tabAOS Follow` reciprocal
                 ON reciprocal.follower_user = f.following_user AND reciprocal.following_user = f.follower_user
            WHERE f.follower_user = %(seed)s AND f.following_user != %(viewer)s
              AND NOT EXISTS (
                SELECT 1 FROM `tabAOS User Block` b WHERE b.status = 'Active'
                  AND ((b.blocker_user = %(viewer)s AND b.blocked_user = f.following_user)
                    OR (b.blocked_user = %(viewer)s AND b.blocker_user = f.following_user))
              )
              AND NOT EXISTS (
                SELECT 1 FROM `tabAOS User Block` b WHERE b.status = 'Active'
                  AND ((b.blocker_user = %(seed)s AND b.blocked_user = f.following_user)
                    OR (b.blocked_user = %(seed)s AND b.blocker_user = f.following_user))
              )
            ORDER BY f.creation DESC, f.name DESC LIMIT %(limit)s
            """, {"viewer": viewer, "seed": seed, "limit": MAX_PER_SEED}, as_dict=True)]

    def inbound(self, viewer: str) -> list[str]:
        return [str(user) for user in frappe.db.sql(
            """SELECT f.follower_user FROM `tabAOS Follow` f
            WHERE f.following_user = %(viewer)s
            ORDER BY f.creation DESC, f.name DESC LIMIT %(limit)s""",
            {"viewer": viewer, "limit": MAX_INBOUND}, pluck=True)]

    def fallback(self) -> list[str]:
        return [str(user) for user in frappe.db.sql(
            """
            SELECT p.user FROM `tabAOS Profile` p
            INNER JOIN `tabUser` u ON u.name = p.user AND u.enabled = 1
            WHERE p.account_status = 'Active'
            ORDER BY p.total_followers DESC, p.name DESC LIMIT %(limit)s
            """, {"limit": MAX_FALLBACK}, pluck=True)]

    def eligible(self, *, viewer: str, users: list[str]) -> list[dict[str, Any]]:
        if not users:
            return []
        # Revalidate against the authoritative tables, even for cached results.
        return [dict(row) for row in frappe.db.sql(
            """
            SELECT p.user, p.total_followers, p.total_following, p.total_friends,
                   p.is_verified, p.display_name
            FROM `tabAOS Profile` p
            INNER JOIN `tabUser` u ON u.name = p.user
            WHERE p.user IN %(users)s AND p.user != %(viewer)s
              AND p.account_status = 'Active' AND u.enabled = 1
              AND NOT EXISTS (
                SELECT 1 FROM `tabAOS Follow` f
                WHERE f.follower_user = %(viewer)s AND f.following_user = p.user
              )
              AND NOT EXISTS (
                SELECT 1 FROM `tabAOS User Block` b WHERE b.status = 'Active'
                  AND ((b.blocker_user = %(viewer)s AND b.blocked_user = p.user)
                    OR (b.blocked_user = %(viewer)s AND b.blocker_user = p.user))
              )
              AND NOT EXISTS (
                SELECT 1 FROM `tabAOS Social Suggestion Dismissal` d
                WHERE d.viewer_user = %(viewer)s AND d.suggested_user = p.user
              )
            """, {"viewer": viewer, "users": tuple(users)}, as_dict=True)]

    def current_signals(self, *, viewer: str, users: list[str]) -> dict[str, dict[str, bool]]:
        """Reverify anonymous recommendation reasons against the live graph.

        Bounded to one viewer seed page and at most one recommendation page.
        A former or now blocked intermediate is never counted as a mutual.
        """
        if not users:
            return {}
        seeds = [str(row["user"]) for row in self.seeds(viewer)]
        if not seeds:
            return {}
        rows = frappe.db.sql(
            """
            SELECT hop.following_user AS user,
                   MAX(CASE WHEN back_seed.name IS NOT NULL AND back_hop.name IS NOT NULL
                       THEN 1 ELSE 0 END) AS mutual,
                   MAX(1) AS shared
            FROM `tabAOS Follow` direct
            INNER JOIN `tabAOS Follow` hop
                ON hop.follower_user = direct.following_user AND hop.following_user IN %(users)s
            INNER JOIN `tabAOS Profile` seed_profile
                ON seed_profile.user = direct.following_user AND seed_profile.account_status = 'Active'
            INNER JOIN `tabUser` seed_user
                ON seed_user.name = direct.following_user AND seed_user.enabled = 1
            LEFT JOIN `tabAOS Follow` back_seed
                ON back_seed.follower_user = direct.following_user AND back_seed.following_user = %(viewer)s
            LEFT JOIN `tabAOS Follow` back_hop
                ON back_hop.follower_user = hop.following_user AND back_hop.following_user = direct.following_user
            WHERE direct.follower_user = %(viewer)s AND direct.following_user IN %(seeds)s
              AND NOT EXISTS (
                SELECT 1 FROM `tabAOS User Block` b WHERE b.status = 'Active'
                  AND ((b.blocker_user = %(viewer)s AND b.blocked_user = direct.following_user)
                    OR (b.blocked_user = %(viewer)s AND b.blocker_user = direct.following_user))
              )
              AND NOT EXISTS (
                SELECT 1 FROM `tabAOS User Block` b WHERE b.status = 'Active'
                  AND ((b.blocker_user = direct.following_user AND b.blocked_user = hop.following_user)
                    OR (b.blocked_user = hop.following_user AND b.blocker_user = direct.following_user))
              )
            GROUP BY hop.following_user
            """,
            {"viewer": viewer, "seeds": tuple(seeds), "users": tuple(users)}, as_dict=True,
        )
        return {str(row.user): {"mutual": bool(row.mutual), "shared": bool(row.shared)} for row in rows}

    def dismiss(self, *, viewer: str, target: str) -> bool:
        # The unique pair index is the cross-process idempotency boundary.
        if frappe.db.exists(DISMISS_DOCTYPE, {"viewer_user": viewer, "suggested_user": target}):
            return False
        try:
            frappe.get_doc({
                "doctype": DISMISS_DOCTYPE, "viewer_user": viewer,
                "suggested_user": target, "dismissed_at": now_datetime(),
            }).insert(ignore_permissions=True)
        except Exception as exc:
            if not is_duplicate_entry_error(exc) and not isinstance(exc, getattr(frappe, "UniqueValidationError", ())):
                raise
            if not frappe.db.exists(DISMISS_DOCTYPE, {"viewer_user": viewer, "suggested_user": target}):
                raise
            return False
        # Bound storage per viewer; oldest dismissal can eventually recur only
        # after the user has individually dismissed > MAX_DISMISSALS accounts.
        excess = int(frappe.db.count(DISMISS_DOCTYPE, {"viewer_user": viewer})) - MAX_DISMISSALS
        if excess > 0:
            old_names = frappe.db.sql(
                """SELECT name FROM `tabAOS Social Suggestion Dismissal`
                   WHERE viewer_user = %s ORDER BY dismissed_at ASC, name ASC LIMIT %s""",
                (viewer, excess), pluck=True,
            )
            if old_names:
                frappe.db.sql("DELETE FROM `tabAOS Social Suggestion Dismissal` WHERE name IN %s", (tuple(old_names),))
        return True


class SocialRecommendationService:
    def __init__(self, repository: SocialRecommendationRepository | None = None):
        self.repository = repository or SocialRecommendationRepository()
        self.policy = SocialPolicy(SocialRepository())

    def _candidates(self, viewer: str) -> list[dict[str, Any]]:
        scores: dict[str, dict[str, Any]] = {}

        def add(user: str, *, shared: int = 0, mutual: int = 0, incoming: int = 0) -> None:
            if not user or user == viewer:
                return
            row = scores.setdefault(user, {"user": user, "mutual": 0, "shared": 0, "incoming": 0})
            row["shared"] += shared
            row["mutual"] += mutual
            row["incoming"] = max(row["incoming"], incoming)

        for seed in self.repository.seeds(viewer):
            for candidate in self.repository.second_hop(viewer=viewer, seed=str(seed["user"])):
                add(str(candidate["user"]), shared=1, mutual=int(bool(seed["is_friend"]) and bool(candidate["reciprocal"])))
        for target in self.repository.inbound(viewer):
            add(target, incoming=1)
        # Even users with no graph edges get a bounded, deterministic fallback.
        for target in self.repository.fallback():
            add(target)

        def rank(row: dict[str, Any]) -> tuple[int, int, int, str]:
            return (-int(row["mutual"]), -int(row["shared"]), -int(row["incoming"]), str(row["user"]))

        return sorted(scores.values(), key=rank)[:MAX_CANDIDATES]

    def get(self, *, actor: str, payload: dict[str, Any]) -> dict[str, Any]:
        ensure_known_fields(payload, SUGGESTION_FIELDS)
        self.policy.require_actor(actor)
        surface = _surface(payload.get("surface"))
        limit, cursor = pagination(payload, kind="suggested_accounts", maximum=SUGGESTION_LIMIT)
        key = _viewer_key(actor, surface)
        with observe("suggested_accounts") as metric:
            snapshot = _cache_get(key)
            if cursor is not None:
                if (not snapshot or cursor.get("sid") != snapshot.get("sid")
                    or cursor.get("viewer") != hashlib.sha256(actor.encode("utf-8")).hexdigest()[:16]
                    or cursor.get("surface") != surface):
                    raise SocialCursorError("Suggestion page expired. Please refresh suggestions.")
                start = cursor.get("offset")
                if type(start) is not int or start < 0 or start > len(snapshot["ranked"]):
                    raise SocialCursorError("Invalid Social pagination cursor.")
            else:
                start = 0
                if not snapshot:
                    snapshot = {"version": 1, "sid": uuid.uuid4().hex, "ranked": self._candidates(actor)}
                    _cache_set(key, snapshot)
            ranked = snapshot["ranked"]
            # Strict upper bound is an important cache-corruption safety net.
            if len(ranked) > MAX_CANDIDATES or any(not isinstance(row, dict) or not isinstance(row.get("user"), str) for row in ranked):
                raise SocialCursorError("Suggestion page expired. Please refresh suggestions.")
            rows = self.repository.eligible(viewer=actor, users=[str(row["user"]) for row in ranked])
            eligible = {str(row["user"]): row for row in rows}
            selected: list[tuple[dict[str, Any], dict[str, Any]]] = []
            next_offset = len(ranked)
            for index in range(start, len(ranked)):
                candidate = ranked[index]
                row = eligible.get(candidate["user"])
                if row:
                    if len(selected) >= limit:
                        next_offset = index
                        break
                    selected.append((candidate, row))
            # Reconfirm reason signals against live, currently accessible graph
            # intermediates before attaching any public explanation. A stale
            # snapshot is never allowed to assert a dissolved friendship.
            signals = self.repository.current_signals(viewer=actor, users=[str(row["user"]) for _, row in selected])
            for _candidate, row in selected:
                reason = signals.get(str(row["user"])) or {}
                row["suggestion_reason"] = (
                    "mutual_connections" if reason.get("mutual") else
                    "followed_by_people_you_follow" if reason.get("shared") else
                    "suggested_for_you"
                )
            items = serialize_users(repository=SocialRepository(), viewer=actor, rows=[row for _, row in selected])
            # A live incoming follow is viewer-owned relationship information.
            for item in items:
                if item.get("suggestion_reason") == "suggested_for_you" and item.get("is_followed_by"):
                    item["suggestion_reason"] = "follows_you"
            # State may change between SQL eligibility and account serialization.
            # Never return an item that the authoritative relationship projection
            # now considers followed, blocked, unavailable, or non-followable.
            items = [
                item for item in items
                if not item.get("is_following") and not item.get("is_blocked")
                and item.get("can_follow") and item.get("can_view_profile")
            ]
            # Serialization can independently reject an unavailable account; never expose
            # an unverified next page if Redis failed to store the snapshot.
            cached = _cache_get(key)
            has_more = next_offset < len(ranked) and cached is not None and cached.get("sid") == snapshot["sid"]
            next_cursor = encode_cursor(kind="suggested_accounts", values={
                "sid": snapshot["sid"], "surface": surface,
                "viewer": hashlib.sha256(actor.encode("utf-8")).hexdigest()[:16],
                "offset": next_offset,
            }) if has_more else None
            metric["count"] = len(items)
            return {"items": items, "limit": limit, "surface": surface, "has_more": has_more, "next_cursor": next_cursor}

    def dismiss(self, *, actor: str, payload: dict[str, Any]) -> dict[str, Any]:
        ensure_known_fields(payload, DISMISS_FIELDS)
        self.policy.require_actor(actor)
        target = normalize_target(payload)
        if target == actor:
            raise SocialValidationError("Cannot dismiss your own account.", code="SOCIAL_SELF_ACTION")
        with observe("dismiss_suggested_account") as metric:
            changed = self.repository.dismiss(viewer=actor, target=target)
            metric["count"] = int(changed)
            return {"account_id": str(payload["account_id"]).strip().upper(), "dismissed": True, "changed": changed}
