"""Provider-neutral geographic search policy; no network or framework dependency."""
from __future__ import annotations

import math
import re
import unicodedata

# Representative discovery queries, not an exhaustive POI inventory.
CATEGORY_QUERIES = {
    "shopping": "supermarket", "food": "restaurant", "healthcare": "hospital",
    "education": "school", "transport": "station", "accommodation": "hotel",
    "park": "park", "landmark": "museum", "fuel": "fuel", "banking": "bank",
}
SEARCH_CATEGORIES = frozenset(CATEGORY_QUERIES) | {
    "address", "street", "administrative_area", "locality", "building",
    "natural_feature", "poi", "other",
}
MIN_RADIUS_METERS = 100
MAX_RADIUS_METERS = 50_000
MAX_VIEWPORT_SPAN = 30
ADDRESS_FIELDS = ("house_number", "street", "locality", "region", "postcode", "country")


def search_tokens(value):
    # Fold Latin diacritics for comparison only; preserve other scripts and original display.
    normalized = unicodedata.normalize("NFKD", value.casefold())
    result = []
    latin = False
    for char in normalized:
        if unicodedata.combining(char):
            if not latin:
                result.append(char)
        else:
            latin = "LATIN" in unicodedata.name(char, "")
            result.append(char)
    return tuple(re.findall(r"[^\W_]+", unicodedata.normalize("NFC", "".join(result))))


def viewport_contains(viewport, point):
    if not viewport["south"] <= point["latitude"] <= viewport["north"]:
        return False
    west, east = viewport["west"], viewport["east"]
    lon = point["longitude"]
    # +180 and -180 are the same meridian.
    candidates = (lon, -lon) if abs(lon) == 180 else (lon,)
    return any(west <= n <= east if west <= east else n >= west or n <= east for n in candidates)


def provider_bounds(request):
    """Non-wrapping box for provider prefilter; final policy always applies locally."""
    viewport = request.get("viewport")
    if viewport is not None:
        return viewport if viewport["west"] < viewport["east"] else None
    radius = request.get("radius_meters")
    if radius is None:
        return None
    lat, lon = request["latitude"], request["longitude"]
    angle = radius / 6_371_000
    delta_lat = math.degrees(angle)
    if abs(lat) + delta_lat >= 90:
        return None
    delta_lon = math.degrees(math.asin(min(1, math.sin(angle) / math.cos(math.radians(lat)))))
    west, east = lon - delta_lon, lon + delta_lon
    if west <= -180 or east >= 180:
        return None
    return {"south": lat - delta_lat, "west": west, "north": lat + delta_lat, "east": east}


def lexical_score(place, query, address_parts=None):
    tokens = search_tokens(query)
    name = search_tokens(place["name"])
    address = place["address"]
    full = search_tokens(address["formatted"] or "")
    if address_parts:
        matched = 0
        for field, wanted in address_parts.items():
            actual = search_tokens(address.get(field) or "")
            expected = search_tokens(wanted)
            if expected and expected == actual:
                matched += 3 if field in ("house_number", "postcode") else 2
        return (matched, 0)
    if not tokens:
        return (0, 0)
    if tokens == name:
        return (5, len(tokens))
    if name[:len(tokens)] == tokens or " ".join(name).startswith(" ".join(tokens)):
        return (4, len(tokens))
    if all(token in name for token in tokens):
        return (3, len(tokens))
    if all(token in full for token in tokens):
        return (2, len(tokens))
    if all(any(word.startswith(token) for word in full) for token in tokens):
        return (1, len(tokens))
    return (0, sum(token in full for token in tokens))
