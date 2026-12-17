"""Authenticated, expiring navigation plans; no GPS history or background tracking."""
from __future__ import annotations

import json
import secrets
import time

from .cache import get_cached_json, maps_cache_key, set_cached_json
from .errors import MapsDependencyError, MapsNotFoundError, MapsValidationError
from .navigation import (MAX_NAVIGATION_BYTES, NAVIGATION_TTL_SECONDS, navigation_progress,
                         recovery_request, validate_plan_size)
from .providers import motorcycle_routing_enabled, routing_enabled, routing_revision
from .routing import valid_cached_routes
from .service import MapsService
from .validation import validate_route_request


def _missing():
    return MapsNotFoundError("Navigation plan expired or unavailable. Start navigation again.",
                             code="MAP_NAVIGATION_NOT_FOUND")


def _key(user):
    return maps_cache_key("navigation-v2", {"owner": user})


def _check_mode(request):
    if not routing_enabled():
        raise MapsDependencyError("The routing service is disabled.")
    if request["travel_mode"] == "motorcycle" and not motorcycle_routing_enabled():
        raise MapsDependencyError("Motorcycle routing is not enabled.", code="MAP_TRAVEL_MODE_UNAVAILABLE")


def _snapshot(user, request, response, route_id, revision):
    payload = {key: value for key, value in response.items() if key != "cached"}
    if not valid_cached_routes(payload, request):
        raise MapsDependencyError("Route is not available for navigation.")
    route = next((item for item in payload["routes"] if item["id"] == route_id), None)
    if route is None:
        raise _missing()
    validate_plan_size(route)
    # Retain the selected route only, not all alternatives.
    chosen = {**payload, "routes": [route], "recommended_route_id": route_id}
    plan = {"id": secrets.token_hex(16), "revision": revision, "request": request,
            "result": chosen, "expires_at": int(time.time()) + NAVIGATION_TTL_SECONDS}
    if len(json.dumps(plan, ensure_ascii=False, allow_nan=False).encode("utf-8")) > MAX_NAVIGATION_BYTES:
        raise MapsValidationError("Route is too large for navigation progress.")
    key = _key(user)
    set_cached_json(key, plan, ttl_seconds=NAVIGATION_TTL_SECONDS)
    if get_cached_json(key, expected_type=dict) != plan:
        raise MapsDependencyError("Navigation plan could not be stored.")
    return {"navigation_id": plan["id"], "expires_at_unix": plan["expires_at"], "route": route,
            "locations": request["locations"], "travel_mode": request["travel_mode"]}


def _load(user, navigation_id):
    plan = get_cached_json(_key(user), expected_type=dict)
    if (not isinstance(plan, dict) or set(plan) != {"id", "revision", "request", "result", "expires_at"}
            or plan["id"] != navigation_id or plan["revision"] != routing_revision()
            or type(plan["expires_at"]) is not int or plan["expires_at"] <= time.time()):
        raise _missing()
    request = plan["request"]
    try:
        if validate_route_request(request) != request or not valid_cached_routes(plan["result"], request) or len(plan["result"]["routes"]) != 1:
            raise _missing()
    except (KeyError, TypeError, ValueError, AttributeError):
        raise _missing() from None
    _check_mode(request)
    return plan


def navigate(user, request):
    action = request["action"]
    if action == "start":
        original = request["route_request"]
        _check_mode(original)
        revision = routing_revision()
        response = MapsService().route(original)
        if revision != routing_revision():
            raise MapsDependencyError("Routing data changed. Calculate the route again.")
        return _snapshot(user, original, response, request["route_id"], revision)
    plan = _load(user, request["navigation_id"])
    route = plan["result"]["routes"][0]
    if action == "progress":
        return navigation_progress(route, request["fix"], request["leg_index"], request["previous_segment_index"])
    recovered = recovery_request(plan["request"], request["fix"], request["leg_index"], request["next_location_index"])
    # Revalidate the constructed route (including consecutive duplicate locations).
    recovered = validate_route_request(recovered)
    revision = routing_revision()
    response = MapsService().route(recovered)
    if revision != routing_revision():
        raise MapsDependencyError("Routing data changed. Calculate the route again.")
    return _snapshot(user, recovered, response, response["recommended_route_id"], revision)
