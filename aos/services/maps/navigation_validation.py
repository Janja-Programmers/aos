"""Strict inputs for authenticated navigation actions."""
from __future__ import annotations

import json
import re

from .errors import MapsValidationError
from .navigation import MAX_NAVIGATION_POINTS
from aos.api.maps.constants import ROUTE_MAX_LOCATIONS
from .validation import validate_route_request, validate_latitude, validate_longitude, validate_coordinate, validate_integer

_FIELDS = {
    "start": {"action", "route_request", "route_id"},
    "progress": {"action", "navigation_id", "fix", "leg_index", "previous_segment_index"},
    "reroute": {"action", "navigation_id", "fix", "leg_index", "next_location_index"},
}


def _unique(pairs):
    result = {}
    for k, v in pairs:
        if k in result:
            raise ValueError("Duplicate field")
        result[k] = v
    return result


def _object(raw, limit):
    if isinstance(raw, str):
        try:
            if len(raw.encode("utf-8")) > limit:
                raise ValueError("Oversized object")
            raw = json.loads(raw, object_pairs_hook=_unique)
        except (ValueError, RecursionError) as exc:
            raise MapsValidationError("Invalid navigation object.") from exc
    if type(raw) is not dict:
        raise MapsValidationError("Navigation object required.")
    return raw


def _identifier(raw, pattern):
    if not isinstance(raw, str) or re.fullmatch(pattern, raw) is None:
        raise MapsValidationError("Invalid navigation identifier.")
    return raw


def _index(raw, name, maximum, *, optional=False):
    if raw is None and optional:
        return None
    if raw is None or raw == "":
        raise MapsValidationError(f"{name} is required.")
    return validate_integer(raw, label=name, default=0, minimum=0, maximum=maximum)


def validate_navigation_request(payload):
    if type(payload) is not dict:
        raise MapsValidationError("Navigation request must be an object.")
    action = payload.get("action")
    if not isinstance(action, str) or action not in _FIELDS or not payload.keys() <= _FIELDS[action]:
        raise MapsValidationError("Invalid navigation action or fields.")
    if action == "start":
        return {"action": action,
                "route_request": validate_route_request(_object(payload.get("route_request"), 65536)),
                "route_id": _identifier(payload.get("route_id"), r"[a-f0-9]{64}")}
    fix = _object(payload.get("fix"), 2048)
    if set(fix) != {"latitude", "longitude", "accuracy_meters"}:
        raise MapsValidationError("A navigation fix requires latitude, longitude and accuracy_meters.")
    result = {"action": action, "navigation_id": _identifier(payload.get("navigation_id"), r"[a-f0-9]{32}"),
              "fix": {"latitude": validate_latitude(fix["latitude"]), "longitude": validate_longitude(fix["longitude"]),
                      "accuracy_meters": validate_coordinate(value=fix["accuracy_meters"], label="accuracy_meters", minimum=0, maximum=10000)},
              "leg_index": _index(payload.get("leg_index"), "leg_index", ROUTE_MAX_LOCATIONS - 2)}
    if action == "progress":
        result["previous_segment_index"] = _index(payload.get("previous_segment_index"), "previous_segment_index", MAX_NAVIGATION_POINTS - 2, optional=True)
    else:
        result["next_location_index"] = _index(payload.get("next_location_index"), "next_location_index", ROUTE_MAX_LOCATIONS - 1)
    return result
