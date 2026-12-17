"""Bounded provider-neutral graph analysis contracts."""
from __future__ import annotations

import math

from aos.api.maps.constants import ROUTE_ALLOWED_MODES
from .errors import MapsDependencyError, MapsValidationError
from .geocoding import distance_meters
from .navigation_validation import _object as _json_object
from .routing import _COSTING, _decode_shape, provider_correlation_point
from .validation import validate_choice, validate_latitude, validate_longitude

MAX_MATRIX_POINTS = 10
MAX_MATRIX_CELLS = 100
MAX_MATRIX_DISTANCE_METERS = 500_000
MAX_TRACE_POINTS = 100
MAX_TRACE_DISTANCE_METERS = 50_000
MAX_TRACE_GAP_METERS = 2_000
MAX_CONTOUR_MINUTES = 60
MAX_CONTOURS = 4
MAX_COVERAGE_POINTS = 10
MAX_COVERAGE_SNAP_METERS = 250
MAX_GEOMETRY_POINTS = 20_000

_FIELDS = {
    "matrix": {"sources", "targets"},
    "isochrone": {"origin", "minutes"},
    "trace_match": {"points"},
    "coverage": {"points"},
}
ENDPOINTS = {"matrix": "/sources_to_targets", "isochrone": "/isochrone",
             "trace_match": "/trace_attributes", "coverage": "/locate"}


def _bad():
    return MapsDependencyError("The geographic analysis service returned invalid or incomplete data.")


def _point(value):
    if type(value) is not dict or set(value) != {"latitude", "longitude"}:
        raise MapsValidationError("Coordinates require latitude and longitude only.")
    return {"latitude": validate_latitude(value["latitude"]), "longitude": validate_longitude(value["longitude"])}


def _points(value, maximum, minimum=1):
    if type(value) is not list or not minimum <= len(value) <= maximum:
        raise MapsValidationError("Invalid geographic analysis point count.")
    return [_point(p) for p in value]


def validate_analysis_request(payload):
    if type(payload) is not dict:
        raise MapsValidationError("Geographic analysis request must be an object.")
    action = payload.get("action")
    if not isinstance(action, str) or action not in _FIELDS or set(payload) != {"action", "parameters", "travel_mode"}:
        raise MapsValidationError("Invalid geographic analysis action or fields.")
    mode = validate_choice(payload["travel_mode"], label="travel_mode", default=None, allowed=ROUTE_ALLOWED_MODES)
    if mode is None:
        raise MapsValidationError("travel_mode is required.")
    args = _json_object(payload["parameters"], 32768)
    if set(args) != _FIELDS[action]:
        raise MapsValidationError("Invalid geographic analysis parameters.")
    result = {"action": action, "travel_mode": mode}
    if action == "matrix":
        sources = _points(args["sources"], MAX_MATRIX_POINTS)
        targets = _points(args["targets"], MAX_MATRIX_POINTS)
        if len(sources)*len(targets) > MAX_MATRIX_CELLS or any(
            distance_meters(s, t) > MAX_MATRIX_DISTANCE_METERS for s in sources for t in targets
        ):
            raise MapsValidationError("Matrix exceeds the allowed cell count or geographic span.")
        result.update(sources=sources, targets=targets)
    elif action == "isochrone":
        minutes = args["minutes"]
        if (type(minutes) is not list or not 1 <= len(minutes) <= MAX_CONTOURS
                or any(type(v) is not int or not 1 <= v <= MAX_CONTOUR_MINUTES for v in minutes)
                or minutes != sorted(set(minutes))):
            raise MapsValidationError("Provide one to four distinct ascending contour minutes (1–60).")
        result.update(origin=_point(args["origin"]), minutes=minutes)
    elif action == "trace_match":
        points = _points(args["points"], MAX_TRACE_POINTS, 2)
        gaps = [distance_meters(a, b) for a, b in zip(points, points[1:])]
        if any(g > MAX_TRACE_GAP_METERS for g in gaps) or not 0 < sum(gaps) <= MAX_TRACE_DISTANCE_METERS:
            raise MapsValidationError("Trace exceeds the allowed length or gap.")
        result["points"] = points
    else:
        result["points"] = _points(args["points"], MAX_COVERAGE_POINTS)
    return result


def _provider_point(p):
    return {"lat": p["latitude"], "lon": p["longitude"]}


def provider_analysis_request(request):
    action = request["action"]
    payload = {"costing": _COSTING[request["travel_mode"]], "units": "kilometers"}
    if action == "matrix":
        payload.update(sources=[provider_correlation_point(p, request["travel_mode"]) for p in request["sources"]],
                       targets=[provider_correlation_point(p, request["travel_mode"]) for p in request["targets"]], verbose=True)
    elif action == "isochrone":
        payload.update(locations=[provider_correlation_point(request["origin"], request["travel_mode"])],
                       contours=[{"time": m} for m in request["minutes"]], polygons=True, show_locations=False)
    elif action == "trace_match":
        payload.update(shape=[_provider_point(p) for p in request["points"]], shape_match="map_snap", shape_format="polyline6")
    else:
        payload.update(locations=[provider_correlation_point(p, request["travel_mode"]) for p in request["points"]], verbose=False)
    return ENDPOINTS[action], payload


def _numeric(value, minimum, maximum):
    if type(value) not in (int, float) or not minimum <= value <= maximum or not math.isfinite(value):
        raise _bad()
    return value


def _coords(lat, lon):
    return {"latitude": _numeric(lat, -90, 90), "longitude": _numeric(lon, -180, 180)}


def _matrix(raw, request):
    if type(raw) is not dict or raw.get("units") != "kilometers":
        raise _bad()
    rows = raw.get("sources_to_targets")
    ns, nt = len(request["sources"]), len(request["targets"])
    if type(rows) is not list:
        raise _bad()
    # Valhalla's verbose representation is row ordered; support explicit flat
    # records as well, but never infer missing indices or fill missing cells.
    if rows and all(type(r) is list for r in rows):
        if len(rows) != ns or any(len(r) != nt for r in rows):
            raise _bad()
        cells = [c for row in rows for c in row]
    else:
        cells = rows
    if len(cells) != ns*nt:
        raise _bad()
    output = {}
    for cell in cells:
        if type(cell) is not dict or not {"from_index", "to_index", "distance", "time"} <= cell.keys():
            raise _bad()
        i, j = cell["from_index"], cell["to_index"]
        if type(i) is not int or type(j) is not int or not 0 <= i < ns or not 0 <= j < nt or (i, j) in output:
            raise _bad()
        d, t = cell["distance"], cell["time"]
        if (d is None) != (t is None):
            raise _bad()
        output[i, j] = {"source_index": i, "target_index": j, "reachable": d is not None,
                        "distance_meters": None if d is None else round(_numeric(d, 0, 100_000)*1000),
                        "duration_seconds": None if t is None else round(_numeric(t, 0, 100_000_000))}
    return {"source_count": ns, "target_count": nt,
            "rows": [[output[i, j] for j in range(nt)] for i in range(ns)]}


def _isochrone(raw, request):
    if type(raw) is not dict or raw.get("type") != "FeatureCollection" or type(raw.get("features")) is not list:
        raise _bad()
    features = raw["features"]
    if not features or len(features) > 64:
        raise _bad()
    seen, normalized, count = set(), [], 0

    def polygon(value):
        nonlocal count
        if type(value) is not list or not value:
            raise _bad()
        result = []
        for ring in value:
            if type(ring) is not list or len(ring) < 4 or ring[0] != ring[-1]:
                raise _bad()
            count += len(ring)
            if count > MAX_GEOMETRY_POINTS:
                raise _bad()
            clean = []
            for xy in ring:
                if type(xy) is not list or len(xy) != 2:
                    raise _bad()
                point = _coords(xy[1], xy[0])
                clean.append([point["longitude"], point["latitude"]])
            if len({tuple(p) for p in clean[:-1]}) < 3:
                raise _bad()
            result.append(clean)
        return result

    for f in features:
        if type(f) is not dict or f.get("type") != "Feature":
            raise _bad()
        props, geo = f.get("properties"), f.get("geometry")
        if type(props) is not dict or type(geo) is not dict or props.get("metric") != "time":
            raise _bad()
        minute = _numeric(props.get("contour"), 1, MAX_CONTOUR_MINUTES)
        if minute not in request["minutes"]:
            raise _bad()
        kind, coords = geo.get("type"), geo.get("coordinates")
        if kind == "Polygon":
            clean = polygon(coords)
        elif kind == "MultiPolygon" and type(coords) is list and coords:
            clean = [polygon(p) for p in coords]
        else:
            raise _bad()
        seen.add(minute)
        normalized.append({"type": "Feature", "properties": {"minutes": int(minute)},
                           "geometry": {"type": kind, "coordinates": clean}})
    if seen != set(request["minutes"]):
        raise _bad()
    return {"contours": {"type": "FeatureCollection", "features": normalized}}


def _trace(raw, request):
    if type(raw) is not dict or type(raw.get("matched_points")) is not list:
        raise _bad()
    records = raw["matched_points"]
    if len(records) != len(request["points"]):
        raise _bad()
    output, continuous = [], True
    for i, (item, original) in enumerate(zip(records, request["points"], strict=True)):
        if type(item) is not dict or item.get("type") not in ("matched", "interpolated", "unmatched"):
            raise _bad()
        kind = item["type"]
        flags = [item.get(k, False) for k in ("begin_route_discontinuity", "end_route_discontinuity")]
        if any(type(v) is not bool for v in flags):
            raise _bad()
        if kind == "unmatched":
            point, distance = None, None
            continuous = False
        else:
            point = _coords(item.get("lat"), item.get("lon"))
            distance = round(distance_meters(original, point))
            if distance > MAX_COVERAGE_SNAP_METERS:
                raise _bad()
        continuous = continuous and not any(flags)
        output.append({"index": i, "status": kind, "coordinates": point, "distance_meters": distance,
                       "discontinuity": any(flags)})
    matched = sum(p["status"] != "unmatched" for p in output)
    if matched < 2:
        continuous = False
    geometry = None
    if continuous:
        shape = raw.get("shape")
        points = _decode_shape(shape)
        if len(points) > MAX_GEOMETRY_POINTS:
            raise _bad()
        first = {"latitude": points[0][0]/1e6, "longitude": points[0][1]/1e6}
        last = {"latitude": points[-1][0]/1e6, "longitude": points[-1][1]/1e6}
        if (distance_meters(first, output[0]["coordinates"]) > 10
                or distance_meters(last, output[-1]["coordinates"]) > 10):
            raise _bad()
        geometry = {"format": "polyline6", "value": shape}
    return {"points": output, "matched_count": matched, "continuous": continuous, "geometry": geometry}


def _coverage(raw, request):
    if type(raw) is not list or len(raw) != len(request["points"]):
        raise _bad()
    output = []
    for i, (item, original) in enumerate(zip(raw, request["points"], strict=True)):
        if type(item) is not dict:
            raise _bad()
        echoed = _coords(item.get("input_lat"), item.get("input_lon"))
        if distance_meters(echoed, original) > 2:
            raise _bad()
        if "edges" not in item:
            raise _bad()
        edges = item["edges"]
        if edges is None:
            edges = []  # Valhalla emits null for points with no correlation.
        if type(edges) is not list or len(edges) > 1000:
            raise _bad()
        distances = []
        for edge in edges:
            if type(edge) is not dict:
                raise _bad()
            point = _coords(edge.get("correlated_lat"), edge.get("correlated_lon"))
            distances.append(distance_meters(original, point))
        closest = min(distances, default=None)
        output.append({"index": i, "nearby_graph_edge": closest is not None and closest <= MAX_COVERAGE_SNAP_METERS,
                       "nearest_edge_distance_meters": None if closest is None else round(closest)})
    return {"points": output, "coverage_basis": "point_correlation_not_route_connectivity"}


def serialize_analysis(raw, request):
    action = request["action"]
    if isinstance(raw, dict) and raw.get("error"):
        raise _bad()
    result = {"matrix": _matrix, "isochrone": _isochrone, "trace_match": _trace, "coverage": _coverage}[action](raw, request)
    return {"action": action, "travel_mode": request["travel_mode"], "traffic_available": False, **result}
