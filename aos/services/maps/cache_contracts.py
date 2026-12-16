"""Validate canonical geocoding cache results before returning them to clients."""
from __future__ import annotations

import math
import re
from typing import Any

from .geocoding import osm_identity, place_matches_request

_PLACE_FIELDS = {"id", "name", "category", "feature_type", "coordinates", "address", "bounding_box"}
_ADDRESS_LIMITS = {
    "formatted": 500, "street": 300, "house_number": 100, "neighborhood": 140,
    "locality": 140, "region": 140, "postcode": 40, "country": 120,
}
_CATEGORIES = {
    "shopping", "food", "healthcare", "education", "transport", "accommodation", "park",
    "landmark", "fuel", "banking", "address", "street", "administrative_area", "locality",
    "building", "natural_feature", "poi", "other",
}


def _keys(value: Any, fields: set[str]) -> bool:
    return type(value) is dict and value.keys() == fields


def _text(value: Any, limit: int, *, nullable: bool = True) -> bool:
    return (nullable and value is None) or (
        isinstance(value, str) and 0 < len(value) <= limit and bool(value.strip())
        and not any(0xD800 <= ord(c) <= 0xDFFF or ord(c) < 32 or 127 <= ord(c) <= 159 for c in value)
    )


def _number(value: Any, minimum: int, maximum: int) -> bool:
    return type(value) in (int, float) and minimum <= value <= maximum and math.isfinite(value)


def _point(value: Any) -> bool:
    return (_keys(value, {"latitude", "longitude"})
            and _number(value["latitude"], -90, 90) and _number(value["longitude"], -180, 180))


def _bbox(value: Any) -> bool:
    if value is None:
        return True
    if not _keys(value, {"south", "west", "north", "east", "crosses_antimeridian"}):
        return False
    return (
        _number(value["south"], -90, 90) and _number(value["north"], -90, 90)
        and _number(value["west"], -180, 180) and _number(value["east"], -180, 180)
        and value["south"] <= value["north"]
        and type(value["crosses_antimeridian"]) is bool
        and value["crosses_antimeridian"] == (value["west"] > value["east"])
    )


def _identity(value: Any) -> bool:
    if value is None:
        return True
    if not isinstance(value, str) or len(value) > 32:
        return False
    match = re.fullmatch(r"osm:(node|way|relation):([0-9]{1,19})", value)
    return bool(match and osm_identity(*match.groups()) == value)


def valid_cached_place(value: Any) -> bool:
    # Coordinate-only results are generated locally and never cached.
    if not _keys(value, _PLACE_FIELDS):
        return False
    address = value["address"]
    if not _keys(address, set(_ADDRESS_LIMITS) | {"country_code"}):
        return False
    code = address["country_code"]
    return (
        _identity(value["id"]) and _text(value["name"], 300, nullable=False)
        and isinstance(value["category"], str) and value["category"] in _CATEGORIES
        and _text(value["feature_type"], 100) and _point(value["coordinates"])
        and _bbox(value["bounding_box"])
        and all(_text(address[key], limit, nullable=key != "formatted") for key, limit in _ADDRESS_LIMITS.items())
        and (code is None or (isinstance(code, str) and re.fullmatch(r"[A-Z]{2}", code) is not None))
    )


def valid_cached_places(value: Any, *, limit: int, country_code: str | None, request: dict | None = None) -> bool:
    if type(value) is not list or len(value) > limit:
        return False
    seen = set()
    for place in value:
        if not valid_cached_place(place):
            return False
        if country_code and place["address"]["country_code"] != country_code:
            return False
        if request is not None and not place_matches_request(place, request):
            return False
        identity = place["id"]
        if identity is not None:
            if identity in seen:
                return False
            seen.add(identity)
    return True
