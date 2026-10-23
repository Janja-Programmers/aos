"""Pure, viewer-aware group system-event wording.

Never infer participants by replacing names inside arbitrary message text.
Existing text-only group events and call-owned messages remain unchanged when no structured event is present.
"""
from __future__ import annotations

import json
from typing import Any


KINDS = frozenset({
    "created", "title_changed", "avatar_changed", "avatar_removed",
    "members_added", "member_removed", "made_admin", "removed_admin",
    "owner_transferred", "left",
})


def _names(targets: list[dict[str, str]], viewer: str) -> str:
    names = ["you" if target["user"] == viewer else target["name"] for target in targets]
    if len(names) == 1:
        return names[0]
    if len(names) == 2:
        return f"{names[0]} and {names[1]}"
    return f"{', '.join(names[:-1])}, and {names[-1]}"


def render_system_event(event_data: Any, *, viewer: str, fallback: str | None) -> str | None:
    """Render known group events for one authorized viewer; preserve old content otherwise."""
    if not event_data:
        return fallback
    try:
        data = json.loads(event_data) if isinstance(event_data, str) else event_data
        if not isinstance(data, dict) or data.get("version") != 1 or data.get("kind") not in KINDS:
            return fallback
        actor = data["actor"]
        if not isinstance(actor, dict) or not isinstance(actor.get("user"), str) or not isinstance(actor.get("name"), str):
            return fallback
        targets = data.get("targets", [])
        if not isinstance(targets, list) or any(
            not isinstance(t, dict) or not isinstance(t.get("user"), str) or not isinstance(t.get("name"), str)
            for t in targets
        ):
            return fallback
        kind = data["kind"]
        speaker = "You" if actor["user"] == viewer else actor["name"]
        people = _names(targets, viewer) if targets else ""
        if kind == "created":
            return f"{speaker} created the group."
        if kind == "title_changed":
            title = data.get("title")
            return f"{speaker} changed the group name to “{title}”." if isinstance(title, str) else fallback
        if kind == "avatar_changed":
            return f"{speaker} changed the group photo."
        if kind == "avatar_removed":
            return f"{speaker} removed the group photo."
        if kind == "left":
            return f"{speaker} left the group."
        if not people:
            return fallback
        if kind == "members_added":
            return f"{speaker} added {people}."
        if kind == "member_removed":
            return f"{speaker} removed {people}."
        if kind == "made_admin":
            return f"{speaker} made {people} a group admin."
        if kind == "removed_admin":
            return f"{speaker} removed {people} as a group admin."
        if kind == "owner_transferred":
            return f"{speaker} made {people} the group owner."
    except (ValueError, TypeError, KeyError):
        return fallback
    return fallback
