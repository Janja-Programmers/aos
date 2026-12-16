"""Provider-neutral geographic search policy; no network or framework dependency."""
from __future__ import annotations

import math
import unicodedata

# Representative discovery queries, not an exhaustive POI inventory.
CATEGORY_QUERIES = {
    "shopping": "supermarket", "food": "restaurant", "healthcare": "hospital",
    "education": "school", "transport": "station", "accommodation": "hotel",
    "park": "park", "landmark": "museum", "fuel": "fuel", "banking": "bank",
}
# Photon 1.x native principal OSM category paths. All results are also checked
# against the canonical AOS classifier (index contents may vary by import).
PHOTON_DISCOVERY = {
    "shopping": ("osm.shop", "osm.amenity.marketplace"),
    "food": tuple("osm.amenity." + v for v in ("restaurant", "cafe", "fast_food", "bar", "pub", "food_court")),
    "healthcare": ("osm.healthcare", *( "osm.amenity." + v for v in ("hospital", "clinic", "pharmacy", "doctors", "dentist"))),
    "education": tuple("osm.amenity." + v for v in ("school", "college", "university", "kindergarten")),
    "transport": ("osm.railway", "osm.aeroway", "osm.public_transport", "osm.amenity.bus_station", "osm.highway.bus_stop", "osm.amenity.ferry_terminal"),
    "accommodation": tuple("osm.tourism." + v for v in ("hotel", "hostel", "motel", "guest_house")),
    "park": ("osm.leisure.park", "osm.leisure.garden", "osm.leisure.nature_reserve", "osm.leisure.playground"),
    "landmark": ("osm.historic", "osm.tourism.museum", "osm.tourism.attraction", "osm.tourism.viewpoint"),
    "fuel": ("osm.amenity.fuel", "osm.amenity.charging_station"),
    "banking": ("osm.amenity.bank", "osm.amenity.atm"),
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
    # Unicode marks belong to their base characters (e.g. Indic scripts).
    tokens, current = [], []
    for char in unicodedata.normalize("NFC", "".join(result)):
        if unicodedata.category(char)[0] in ("L", "N", "M"):
            current.append(char)
        elif current:
            tokens.append("".join(current))
            current = []
    if current:
        tokens.append("".join(current))
    return tuple(tokens)


def viewport_contains(viewport, point):
    if not viewport["south"] <= point["latitude"] <= viewport["north"]:
        return False
    west, east = viewport["west"], viewport["east"]
    lon = point["longitude"]
    # +180 and -180 are the same meridian.
    candidates = (lon, -lon) if abs(lon) == 180 else (lon,)
    return any(west <= n <= east if west <= east else n >= west or n <= east for n in candidates)


def center_for(request):
    if request.get("latitude") is not None and request.get("longitude") is not None:
        return {"latitude": request["latitude"], "longitude": request["longitude"]}
    viewport = request.get("viewport")
    if viewport:
        west, east = viewport["west"], viewport["east"]
        center = west + ((east - west) % 360) / 2
        return {"latitude": (viewport["south"] + viewport["north"]) / 2,
                "longitude": (center + 180) % 360 - 180}
    return None


def provider_boxes(request):
    """At most two non-wrapping boxes. Strict radius is checked locally."""
    viewport = request.get("viewport")
    if viewport is not None:
        west, south, east, north = (viewport[k] for k in ("west", "south", "east", "north"))
    elif request.get("radius_meters") is not None:
        lat, lon = request["latitude"], request["longitude"]
        angle = request["radius_meters"] / 6_371_000
        delta_lat = math.degrees(angle)
        south, north = max(-90, lat - delta_lat), min(90, lat + delta_lat)
        if abs(lat) + delta_lat >= 90:
            west, east = -180, 180
        else:
            delta_lon = math.degrees(math.asin(min(1, math.sin(angle) / math.cos(math.radians(lat)))))
            west, east = lon - delta_lon, lon + delta_lon
            if west < -180:
                west += 360
            if east > 180:
                east -= 360
    else:
        return [None]
    ranges = [(west, east)] if west < east else [(west, 180), (-180, east)]
    return [{"west": lo, "south": south, "east": hi, "north": north}
            for lo, hi in ranges if lo < hi]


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
