"""Shared provider-neutral WGS84 distance and radius prefilter primitives."""
from __future__ import annotations

import math

EARTH_RADIUS_METERS = 6_371_000
# Enlarge the prefilter by a tiny tolerance, never shrink the exact search.
_BOUND_EPSILON = 1e-9


def distance_meters(a: dict, b: dict) -> float:
    la, lb = map(math.radians, (a["latitude"], b["latitude"]))
    dlat = lb - la
    dlon = math.radians(b["longitude"] - a["longitude"])
    h = math.sin(dlat / 2)**2 + math.cos(la) * math.cos(lb) * math.sin(dlon / 2)**2
    return 2 * EARTH_RADIUS_METERS * math.asin(math.sqrt(min(1, max(0, h))))


def radius_bbox(*, latitude: float, longitude: float, radius_km: float) -> dict:
    """Conservative spherical-cap prefilter, including polar caps and dateline."""
    angle = radius_km * 1000 / EARTH_RADIUS_METERS
    delta_lat = math.degrees(angle) + _BOUND_EPSILON
    south, north = max(-90.0, latitude-delta_lat), min(90.0, latitude+delta_lat)
    if south == -90 or north == 90:
        west, east, wraps = -180.0, 180.0, False
    else:
        delta_lon = math.degrees(math.asin(min(1, math.sin(angle)/math.cos(math.radians(latitude))))) + _BOUND_EPSILON
        west, east = longitude-delta_lon, longitude+delta_lon
        wraps = west < -180 or east > 180
        if west < -180:
            west += 360
        if east > 180:
            east -= 360
    return {"south": south, "north": north, "west": west, "east": east, "crosses_antimeridian": wraps}


def seller_distance_sql(*, latitude_parameter: str, longitude_parameter: str) -> str:
    """Fixed s-table alias; only repository-owned SQL placeholders allowed."""
    if (latitude_parameter, longitude_parameter) not in (
        ("%s", "%s"), ("%(near_lat)s", "%(near_lon)s")
    ):
        raise ValueError("Unsupported geographic SQL placeholders")
    return f"""({EARTH_RADIUS_METERS / 1000:g} * 2 * ASIN(SQRT(LEAST(1.0, GREATEST(0.0,
        POWER(SIN(RADIANS({latitude_parameter} - s.latitude) / 2), 2)
        + COS(RADIANS({latitude_parameter})) * COS(RADIANS(s.latitude))
        * POWER(SIN(RADIANS({longitude_parameter} - s.longitude) / 2), 2)
    )))))"""


def route_destination(latitude, longitude):
    """Construct a coordinate-only stop from an already authorized snapshot."""
    if isinstance(latitude, bool) or isinstance(longitude, bool):
        return None
    try:
        lat, lon = float(latitude), float(longitude)
    except (TypeError, ValueError, OverflowError):
        return None
    if not (-90 <= lat <= 90 and -180 <= lon <= 180):
        return None
    return {"latitude": lat, "longitude": lon, "kind": "stop"}
