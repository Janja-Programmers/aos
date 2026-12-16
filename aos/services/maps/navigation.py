"""Bounded geometric navigation progress, independent of Frappe and Valhalla."""
from __future__ import annotations

import math

from .errors import MapsValidationError
from .routing import _decode_shape

NAVIGATION_TTL_SECONDS = 7200
MAX_NAVIGATION_POINTS = 20_000
MAX_NAVIGATION_BYTES = 512_000
MAX_FIX_ACCURACY_METERS = 50
EARTH_RADIUS = 6_371_000
BACK_SEGMENTS = 10
FORWARD_SEGMENTS = 100


def _dot(a, b):
    return sum(x*y for x, y in zip(a, b, strict=True))


def _cross(a, b):
    return (a[1]*b[2]-a[2]*b[1], a[2]*b[0]-a[0]*b[2], a[0]*b[1]-a[1]*b[0])


def _norm(v):
    return math.sqrt(_dot(v, v))


def _angle(a, b):
    return math.atan2(_norm(_cross(a, b)), _dot(a, b))


def _unit(lat, lon):
    lat, lon = math.radians(lat), math.radians(lon)
    return (math.cos(lat)*math.cos(lon), math.cos(lat)*math.sin(lon), math.sin(lat))


def _point(v):
    return {"latitude": round(math.degrees(math.atan2(v[2], math.hypot(v[0], v[1]))), 7),
            "longitude": round(math.degrees(math.atan2(v[1], v[0])), 7)}


def _project(q, a, b):
    """Closest point on the minor great-circle arc, including dateline/poles."""
    angle = _angle(a, b)
    candidates = [(a, 0.0), (b, 1.0)]
    normal = _cross(a, b)
    norm = _norm(normal)
    if norm > 1e-12 and angle < math.pi - 1e-9:
        n = tuple(v/norm for v in normal)
        projected = tuple(v-_dot(q, n)*w for v, w in zip(q, n, strict=True))
        length = _norm(projected)
        if length > 1e-12:
            p = tuple(v/length for v in projected)
            left, right = _angle(a, p), _angle(p, b)
            if abs(left + right - angle) < 1e-9:
                candidates.append((p, min(1.0, left/angle)))
    point, fraction = min(candidates, key=lambda item: _angle(q, item[0]))
    return _angle(q, point)*EARTH_RADIUS, fraction, point


def validate_plan_size(route):
    count = 0
    for leg in route["legs"]:
        points = _decode_shape(leg["geometry"]["value"])
        count += len(points)
        if count > MAX_NAVIGATION_POINTS:
            raise MapsValidationError("Route is too large for navigation progress.")
        if not any(_angle(_unit(a[0]/1e6, a[1]/1e6), _unit(b[0]/1e6, b[1]/1e6))*EARTH_RADIUS > 0.01
                   for a, b in zip(points, points[1:])):
            raise MapsValidationError("Route has no usable navigation geometry.")


def navigation_progress(route, fix, leg_index, previous_segment_index=None):
    if not 0 <= leg_index < len(route["legs"]):
        raise MapsValidationError("Invalid navigation leg index.")
    leg = route["legs"][leg_index]
    points = _decode_shape(leg["geometry"]["value"])
    if len(points) > MAX_NAVIGATION_POINTS:
        raise MapsValidationError("Route is too large for navigation progress.")
    if previous_segment_index is not None and not 0 <= previous_segment_index < len(points)-1:
        raise MapsValidationError("Invalid previous segment index.")
    result = {"route_id": route["id"], "leg_index": leg_index, "status": "uncertain",
              "match": None, "remaining_distance_meters": None, "remaining_duration_seconds": None,
              "current_maneuver": None, "next_maneuver": None, "distance_to_next_maneuver_meters": None,
              "reroute_recommended": False, "estimate_basis": "static_route_geometric_fraction",
              "traffic_available": False}
    accuracy = fix["accuracy_meters"]
    if accuracy > MAX_FIX_ACCURACY_METERS:
        return result
    q = _unit(fix["latitude"], fix["longitude"])
    vertices = [_unit(lat/1e6, lon/1e6) for lat, lon in points]
    cumulative = [0.0]
    for a, b in zip(vertices, vertices[1:]):
        cumulative.append(cumulative[-1] + _angle(a, b)*EARTH_RADIUS)
    total = cumulative[-1]
    if total <= 0.01:
        return result
    threshold = max(40, 2*accuracy)
    candidates = []
    for i, (a, b) in enumerate(zip(vertices, vertices[1:])):
        if cumulative[i+1] - cumulative[i] < 0.001:
            continue
        distance, fraction, point = _project(q, a, b)
        along = cumulative[i] + fraction*(cumulative[i+1]-cumulative[i])
        candidates.append((distance, i, fraction, point, along))
    if not candidates:
        return result
    closest = min(candidates, key=lambda c: (c[0], c[1]))
    if closest[0] > threshold:
        result.update(status="off_route", reroute_recommended=True)
        return result
    if previous_segment_index is not None:
        eligible = [c for c in candidates if previous_segment_index-BACK_SEGMENTS <= c[1] <= previous_segment_index+FORWARD_SEGMENTS]
    else:
        eligible = candidates
    if not eligible:
        return result
    best = min(eligible, key=lambda c: (c[0], abs(c[1]-previous_segment_index) if previous_segment_index is not None else c[1], c[1]))
    if best[0] > threshold or closest[0] + max(5, accuracy) < best[0]:
        return result  # A nearby nonlocal branch is not proof of off-route movement.
    if any(c[0] <= best[0]+max(5, accuracy) and abs(c[4]-best[4]) > 100 for c in eligible):
        return result  # Ambiguous crossing or parallel/looping route.
    distance, segment, fraction, snapped, along = best
    ratio = min(1, max(0, along/total))
    remaining_legs = route["legs"][leg_index+1:]
    at_end = (total-along <= max(15, accuracy) and _angle(q, vertices[-1])*EARTH_RADIUS <= max(15, accuracy)
              and accuracy <= 25)
    if at_end:
        ratio = 1
    position = segment + fraction
    maneuvers = leg["maneuvers"]
    current = next((m for m in reversed(maneuvers) if m["begin_shape_index"] <= position), None)
    following = next((m for m in maneuvers if m["begin_shape_index"] > position), None)
    if at_end:
        current, following = maneuvers[-1], None
    next_distance = None if following is None else round(max(0, cumulative[following["begin_shape_index"]]-along)/total*leg["distance_meters"])
    result.update(
        status=("arrived" if not remaining_legs else "leg_complete") if at_end else "on_route",
        match={"coordinates": _point(snapped), "segment_index": segment, "segment_fraction": round(fraction, 6),
               "distance_from_route_meters": round(distance), "leg_progress_fraction": round(ratio, 6)},
        remaining_distance_meters=round((1-ratio)*leg["distance_meters"])+sum(l["distance_meters"] for l in remaining_legs),
        remaining_duration_seconds=round((1-ratio)*leg["duration_seconds"])+sum(l["duration_seconds"] for l in remaining_legs),
        current_maneuver=current, next_maneuver=following,
        distance_to_next_maneuver_meters=next_distance,
    )
    return result


def recovery_request(original, fix, leg_index, next_location_index):
    """Retain all client-confirmed unvisited stops/vias, including destination."""
    stops = [i for i, point in enumerate(original["locations"]) if point["kind"] == "stop"]
    if not 0 <= leg_index < len(stops)-1:
        raise MapsValidationError("Invalid navigation leg index.")
    if not stops[leg_index] < next_location_index <= stops[leg_index+1]:
        raise MapsValidationError("Next location must belong to the current navigation leg.")
    if fix["accuracy_meters"] > MAX_FIX_ACCURACY_METERS:
        raise MapsValidationError("A more accurate location is required to reroute.")
    origin = {"latitude": fix["latitude"], "longitude": fix["longitude"], "kind": "stop"}
    return {**original, "locations": [origin, *original["locations"][next_location_index:]], "alternatives": 0}
