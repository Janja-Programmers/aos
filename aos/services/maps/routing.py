"""Canonical route contract and Valhalla translation; no Frappe dependency."""
from __future__ import annotations

import hashlib
import json
import math
from typing import Any

from aos.api.maps.constants import ROUTE_SHAPE_FORMAT

from .errors import MapsDependencyError, MapsNotFoundError

_COSTING = {"driving": "auto", "walking": "pedestrian", "cycling": "bicycle", "motorcycle": "motorcycle"}
_PREFERENCES = {"avoid_tolls": "use_tolls", "avoid_highways": "use_highways", "avoid_ferries": "use_ferry"}
_MANEUVER_TYPES = (
    "unknown", "depart", "depart_right", "depart_left", "arrive", "arrive_right", "arrive_left",
    "road_change", "continue", "slight_right", "turn_right", "sharp_right", "uturn_right", "uturn_left",
    "sharp_left", "turn_left", "slight_left", "ramp_straight", "ramp_right", "ramp_left", "exit_right",
    "exit_left", "keep_straight", "keep_right", "keep_left", "merge", "roundabout_enter", "roundabout_exit",
    "ferry_enter", "ferry_exit", "transit", "transit_transfer", "transit_remain_on", "transit_connection_start",
    "transit_connection_transfer", "transit_connection_destination", "post_transit_connection_destination",
    "merge_right", "merge_left", "elevator_enter", "steps_enter", "escalator_enter", "building_enter", "building_exit",
)
_MAX_POINTS = 250_000
_MAX_SHAPE_BYTES = 1_500_000
_MAX_MANEUVERS = 10_000


# Retain Valhalla's ranking and access rules. An explicit small candidate
# radius permits adjacent legal roads at grade-separated urban junctions.
_MOTORIZED_CANDIDATE_RADIUS_METERS = 10


def provider_correlation_point(point: dict, travel_mode: str) -> dict:
    result = {"lat": point["latitude"], "lon": point["longitude"]}
    if travel_mode in ("driving", "motorcycle"):
        result["radius"] = _MOTORIZED_CANDIDATE_RADIUS_METERS
    return result


def build_provider_request(request: dict) -> dict:
    costing = _COSTING[request["travel_mode"]]
    options = {provider_key: 0.0 for key, provider_key in _PREFERENCES.items() if request["preferences"][key]}
    return {
        "locations": [{**provider_correlation_point(p, request["travel_mode"]), "type": "break" if p["kind"] == "stop" else "through"} for p in request["locations"]],
        "costing": costing,
        "costing_options": {costing: options},
        "units": "kilometers",
        "language": request["language"],
        "directions_type": "instructions",
        "format": "json",
        "shape_format": ROUTE_SHAPE_FORMAT,
        "alternates": request["alternatives"],
    }


def provider_route_not_found(status: int, payload: Any) -> MapsNotFoundError | None:
    """Only known no-path codes are mapped; never expose provider text."""
    if status == 400 and isinstance(payload, dict) and type(payload.get("error_code")) is int and payload["error_code"] in (171, 441, 442):
        return MapsNotFoundError("No route could be found for the selected locations and travel mode.", code="MAP_ROUTE_NOT_FOUND")
    return None


def _bad() -> MapsDependencyError:
    return MapsDependencyError("The routing service returned an invalid or incomplete route.")


def _object(value: Any) -> dict:
    if not isinstance(value, dict):
        raise _bad()
    return value


def _number(value: Any, scale: float = 1) -> int:
    if type(value) not in (int, float) or not 0 <= value <= 100_000_000 or not math.isfinite(value):
        raise _bad()
    return round(value * scale)


def _summary(value: Any, scale: float) -> dict:
    item = _object(value)
    return {"distance_meters": _number(item.get("length"), scale), "duration_seconds": _number(item.get("time"))}


def _decode_shape(value: Any) -> list[tuple[int, int]]:
    """Validate polyline6 including bounds, termination and bounded varints."""
    if not isinstance(value, str) or not 2 <= len(value) <= _MAX_SHAPE_BYTES:
        raise _bad()
    points = []
    previous = [0, 0]
    index = 0
    while index < len(value):
        for axis in range(2):
            acc = shift = 0
            while True:
                if index >= len(value) or shift > 30:
                    raise _bad()
                chunk = ord(value[index]) - 63
                index += 1
                if not 0 <= chunk <= 63:
                    raise _bad()
                acc |= (chunk & 31) << shift
                if chunk < 32:
                    break
                shift += 5
            previous[axis] += ~(acc >> 1) if acc & 1 else acc >> 1
        if abs(previous[0]) > 90_000_000 or abs(previous[1]) > 180_000_000:
            raise _bad()
        points.append(tuple(previous))
        if len(points) > _MAX_POINTS:
            raise _bad()
    if len(points) < 2:
        raise _bad()
    return points


def _encode_shape(points: list[tuple[int, int]]) -> str:
    previous = (0, 0)
    result = []
    for point in points:
        for a, b in zip(point, previous):
            delta = a - b
            n = ~(delta << 1) if delta < 0 else delta << 1
            while n >= 32:
                result.append(chr((n & 31 | 32) + 63))
                n >>= 5
            result.append(chr(n + 63))
        previous = point
    return "".join(result)


def _text(value: Any, limit: int = 1000) -> str | None:
    return value.strip()[:limit] or None if isinstance(value, str) else None


def _names(value: Any) -> list[str]:
    if not isinstance(value, list):
        return []
    return list(dict.fromkeys(text for item in value[:30] if (text := _text(item, 300))))[:10]


def _sign(value: Any) -> dict | None:
    if not isinstance(value, dict):
        return None
    result = {}
    for key, provider in (("exit_numbers", "exit_number_elements"), ("exit_branches", "exit_branch_elements"), ("exit_toward", "exit_toward_elements"), ("exit_names", "exit_name_elements")):
        entries = value.get(provider)
        result[key] = _names([item.get("text") for item in entries[:30] if isinstance(item, dict)]) if isinstance(entries, list) else []
    return result if any(result.values()) else None


def _flag(value: Any) -> bool | None:
    return value if type(value) is bool else None


def _maneuver(value: Any, scale: float, point_count: int, index: int) -> dict:
    m = _object(value)
    begin, end = m.get("begin_shape_index"), m.get("end_shape_index")
    if type(begin) is not int or type(end) is not int or not 0 <= begin <= end < point_count:
        raise _bad()
    code = m.get("type")
    kind = _MANEUVER_TYPES[code] if type(code) is int and 0 <= code < len(_MANEUVER_TYPES) else "unknown"
    instruction = _text(m.get("instruction"))
    if instruction is None:
        raise _bad()
    exits = m.get("roundabout_exit_count")
    return {
        "index": index, "type": kind, "instruction": instruction,
        **_summary(m, scale), "begin_shape_index": begin, "end_shape_index": end,
        "street_names": _names(m.get("street_names")), "begin_street_names": _names(m.get("begin_street_names")),
        "voice": {"alert": _text(m.get("verbal_transition_alert_instruction")), "before": _text(m.get("verbal_pre_transition_instruction")), "after": _text(m.get("verbal_post_transition_instruction"))},
        "roundabout_exit_count": exits if type(exits) is int and 1 <= exits <= 255 else None,
        "sign": _sign(m.get("sign")),
        "road_features": {key: _flag(m.get(key)) for key in ("toll", "highway", "ferry", "rough")},
    }


def _route(trip: Any, request: dict) -> dict:
    trip = _object(trip)
    if type(trip.get("status")) is not int or trip["status"] != 0 or trip.get("units") not in ("kilometers", "miles"):
        raise _bad()
    scale = 1000 if trip["units"] == "kilometers" else 1609.344
    legs = trip.get("legs")
    stops = sum(p["kind"] == "stop" for p in request["locations"])
    if not isinstance(legs, list) or len(legs) != stops - 1:
        raise _bad()
    result_legs, all_points = [], []
    maneuver_count = 0
    for index, item in enumerate(legs):
        leg = _object(item)
        points = _decode_shape(leg.get("shape"))
        if all_points:
            if all_points[-1] != points[0]:
                raise _bad()  # Never invent a connector between disconnected legs.
            all_points.extend(points[1:])
        else:
            all_points.extend(points)
        if len(all_points) > _MAX_POINTS:
            raise _bad()
        raw = leg.get("maneuvers")
        if not isinstance(raw, list) or not raw:
            raise _bad()
        maneuver_count += len(raw)
        if maneuver_count > _MAX_MANEUVERS:
            raise _bad()
        maneuvers = [_maneuver(m, scale, len(points), i) for i, m in enumerate(raw)]
        if any(a["end_shape_index"] > b["begin_shape_index"] for a, b in zip(maneuvers, maneuvers[1:])):
            raise _bad()
        result_legs.append({"index": index, **_summary(leg.get("summary"), scale), "geometry": {"format": ROUTE_SHAPE_FORMAT, "value": leg["shape"]}, "maneuvers": maneuvers})
    geometry = _encode_shape(all_points)
    summary = _object(trip.get("summary"))
    result = {**_summary(summary, scale), "road_features": {key: _flag(summary.get("has_" + key)) for key in ("toll", "highway", "ferry")}, "geometry": {"format": ROUTE_SHAPE_FORMAT, "value": geometry}, "legs": result_legs, "language": _text(trip.get("language"), 30), "traffic": {"available": False}}
    result["id"] = _route_id(geometry, request["travel_mode"])
    return result


def serialize_routes(raw: dict, request: dict) -> dict:
    """Primary route is mandatory. Invalid optional alternatives fail closed."""
    data = _object(raw)
    primary = _route(data.get("trip"), request)
    routes = [primary]
    alternatives = data.get("alternates", [])
    if not isinstance(alternatives, list) or len(alternatives) > request["alternatives"]:
        raise _bad()
    seen = {primary["id"]}
    for item in alternatives:
        alternative = _route(_object(item).get("trip"), request)
        if alternative["id"] not in seen:
            routes.append(alternative)
            seen.add(alternative["id"])
    return {"travel_mode": request["travel_mode"], "routes": routes, "recommended_route_id": primary["id"], "alternatives_requested": request["alternatives"], "locations": request["locations"], "preferences": request["preferences"], "preference_semantics": "best_effort"}


def _route_id(geometry: str, mode: str) -> str:
    return hashlib.sha256(json.dumps({"geometry": geometry, "mode": mode}, sort_keys=True).encode()).hexdigest()


def _cache_keys(value: Any, fields: set[str]) -> bool:
    return type(value) is dict and value.keys() == fields


def _cache_int(value: Any, maximum: int, minimum: int = 0) -> bool:
    return type(value) is int and minimum <= value <= maximum


def _cache_text(value: Any, limit: int, *, nullable: bool = True) -> bool:
    if value is None:
        return nullable
    return (type(value) is str and 0 < len(value) <= limit and bool(value.strip())
            and not any(0xD800 <= ord(c) <= 0xDFFF for c in value))


def _cache_names(value: Any) -> bool:
    return (type(value) is list and len(value) <= 10
            and all(_cache_text(name, 300, nullable=False) for name in value)
            and len(set(value)) == len(value))


def _cache_flags(value: Any, fields: set[str]) -> bool:
    return _cache_keys(value, fields) and all(v is None or type(v) is bool for v in value.values())


_SUMMARY_FIELDS = {"distance_meters", "duration_seconds"}
_ROUTE_FIELDS = _SUMMARY_FIELDS | {"id", "road_features", "geometry", "legs", "language", "traffic"}
_LEG_FIELDS = _SUMMARY_FIELDS | {"index", "geometry", "maneuvers"}
_MANEUVER_FIELDS = _SUMMARY_FIELDS | {"index", "type", "instruction", "begin_shape_index", "end_shape_index",
    "street_names", "begin_street_names", "voice", "roundabout_exit_count", "sign", "road_features"}
_SIGN_FIELDS = {"exit_numbers", "exit_branches", "exit_toward", "exit_names"}


def _cache_summary(value: dict) -> bool:
    # Match the maximum admitted by the provider serializer, including miles.
    return (_cache_int(value["distance_meters"], 160_934_400_000)
            and _cache_int(value["duration_seconds"], 100_000_000))


def _cache_geometry(value: Any) -> list[tuple[int, int]]:
    if not _cache_keys(value, {"format", "value"}) or value["format"] != ROUTE_SHAPE_FORMAT:
        raise _bad()
    return _decode_shape(value["value"])


def _cache_maneuver(value: Any, index: int, point_count: int, previous_end: int) -> bool:
    if not _cache_keys(value, _MANEUVER_FIELDS):
        return False
    begin, end = value["begin_shape_index"], value["end_shape_index"]
    voice, sign, exits = value["voice"], value["sign"], value["roundabout_exit_count"]
    return (
        _cache_int(value["index"], index, index) and value["type"] in _MANEUVER_TYPES
        and _cache_text(value["instruction"], 1000, nullable=False) and _cache_summary(value)
        and _cache_int(begin, point_count - 1, previous_end) and _cache_int(end, point_count - 1, begin)
        and _cache_names(value["street_names"]) and _cache_names(value["begin_street_names"])
        and _cache_keys(voice, {"alert", "before", "after"}) and all(_cache_text(v, 1000) for v in voice.values())
        and (exits is None or _cache_int(exits, 255, 1))
        and (sign is None or (_cache_keys(sign, _SIGN_FIELDS) and all(_cache_names(v) for v in sign.values()) and any(sign.values())))
        and _cache_flags(value["road_features"], {"toll", "highway", "ferry", "rough"})
    )


def _cache_route(value: Any, request: dict) -> bool:
    if not _cache_keys(value, _ROUTE_FIELDS) or not _cache_summary(value):
        return False
    if (not _cache_text(value["language"], 30) or not _cache_flags(value["road_features"], {"toll", "highway", "ferry"})
            or not _cache_keys(value["traffic"], {"available"}) or value["traffic"]["available"] is not False):
        return False
    legs = value["legs"]
    if type(legs) is not list or len(legs) != sum(p["kind"] == "stop" for p in request["locations"]) - 1:
        return False
    all_points = []
    count = 0
    for index, leg in enumerate(legs):
        if not _cache_keys(leg, _LEG_FIELDS) or not _cache_int(leg["index"], index, index) or not _cache_summary(leg):
            return False
        points = _cache_geometry(leg["geometry"])
        if all_points and all_points[-1] != points[0]:
            return False
        all_points.extend(points[1:] if all_points else points)
        maneuvers = leg["maneuvers"]
        if type(maneuvers) is not list or not maneuvers:
            return False
        count += len(maneuvers)
        if count > _MAX_MANEUVERS or len(all_points) > _MAX_POINTS:
            return False
        previous_end = 0
        for i, maneuver in enumerate(maneuvers):
            if not _cache_maneuver(maneuver, i, len(points), previous_end):
                return False
            previous_end = maneuver["end_shape_index"]
    geometry = value["geometry"]
    # The serializer joins legs and emits canonical polyline6 at route level.
    return (_cache_keys(geometry, {"format", "value"}) and geometry["format"] == ROUTE_SHAPE_FORMAT
            and type(geometry["value"]) is str and len(geometry["value"]) <= _MAX_SHAPE_BYTES
            and geometry["value"] == _encode_shape(all_points)
            and value["id"] == _route_id(geometry["value"], request["travel_mode"]))


def valid_cached_routes(value: Any, request: dict) -> bool:
    """Admit only canonical route results matching the validated request.

    This validates structural correspondence, not whether the provider snapped
    to the correct road or returned optimal routing. Provider-resolved language
    and independently rounded summary totals need not match exactly.
    """
    if not _cache_keys(value, {"travel_mode", "routes", "recommended_route_id", "alternatives_requested",
                                "locations", "preferences", "preference_semantics"}):
        return False
    if (value["travel_mode"] != request["travel_mode"] or value["preference_semantics"] != "best_effort"
            or not _cache_int(value["alternatives_requested"], request["alternatives"], request["alternatives"])):
        return False
    locations, preferences = value["locations"], value["preferences"]
    if type(locations) is not list or len(locations) != len(request["locations"]):
        return False
    for point, expected in zip(locations, request["locations"]):
        if (not _cache_keys(point, {"latitude", "longitude", "kind"})
                or any(type(point[k]) not in (int, float) for k in ("latitude", "longitude")) or point != expected):
            return False
    if (not _cache_keys(preferences, set(_PREFERENCES)) or any(type(v) is not bool for v in preferences.values())
            or preferences != request["preferences"]):
        return False
    routes = value["routes"]
    if type(routes) is not list or not 1 <= len(routes) <= 1 + request["alternatives"]:
        return False
    seen = set()
    try:
        for route in routes:
            if not _cache_route(route, request) or route["id"] in seen:
                return False
            seen.add(route["id"])
    except MapsDependencyError:
        return False
    return value["recommended_route_id"] == routes[0]["id"]
