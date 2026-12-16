"""Canonical, provider-neutral geographic place normalization and ranking."""
from __future__ import annotations

import math
import re
import unicodedata
from typing import Any

from .errors import MapsValidationError
from .search_policy import lexical_score, viewport_contains

_COORDINATES = re.compile(r"^([+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+))\s*,\s*([+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+))$")


def text(value: Any, limit: int = 300) -> str | None:
    if not isinstance(value, str):
        return None
    # Preserve joiners used by some scripts, but remove unsafe controls.
    value = "".join(c for c in value if unicodedata.category(c) not in {"Cc", "Cs"}
                    and (unicodedata.category(c) != "Cf" or c in "\u200c\u200d"))
    value = " ".join(unicodedata.normalize("NFC", value).split())
    return value[:limit] or None


def first(*values: Any, limit: int = 300) -> str | None:
    return next((v for raw in values if (v := text(raw, limit))), None)


def number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return None
    try:
        result = float(value)
    except (ValueError, OverflowError):
        return None
    return result if math.isfinite(result) else None


def coordinates(latitude: Any, longitude: Any) -> dict | None:
    lat, lon = number(latitude), number(longitude)
    if lat is None or lon is None or not -90 <= lat <= 90 or not -180 <= lon <= 180:
        return None
    return {"latitude": round(lat, 7) or 0.0, "longitude": round(lon, 7) or 0.0}


def parse_coordinate_query(query: str) -> dict | None:
    match = _COORDINATES.fullmatch(query)
    if not match:
        return None
    point = coordinates(*match.groups())
    if point is None:
        raise MapsValidationError("Coordinates must be within WGS84 latitude and longitude ranges.")
    return point


def bbox(raw: Any, *, photon: bool) -> dict | None:
    if not isinstance(raw, (tuple, list)) or len(raw) != 4:
        return None
    west, north, east, south = raw if photon else (raw[2], raw[1], raw[3], raw[0])
    sw, ne = coordinates(south, west), coordinates(north, east)
    if sw is None or ne is None or sw["latitude"] > ne["latitude"]:
        return None
    return {"south": sw["latitude"], "west": sw["longitude"], "north": ne["latitude"], "east": ne["longitude"],
            "crosses_antimeridian": sw["longitude"] > ne["longitude"]}


def osm_identity(kind: Any, value: Any) -> str | None:
    kind = (text(kind, 20) or "").lower()
    kind = {"n": "node", "w": "way", "r": "relation"}.get(kind, kind)
    if kind not in {"node", "way", "relation"} or isinstance(value, bool):
        return None
    if not isinstance(value, (int, str)) or not re.fullmatch(r"[0-9]{1,19}", str(value)):
        return None
    identifier = int(value)
    return f"osm:{kind}:{identifier}" if 0 < identifier <= 2**63 - 1 else None


def category(key: str | None, value: str | None, feature: str | None) -> str:
    # Explicit geographic categories, not a commercial business taxonomy.
    if key in {"shop"} or value in {"mall", "supermarket", "marketplace"}:
        return "shopping"
    if value in {"restaurant", "cafe", "fast_food", "bar", "pub", "food_court"}:
        return "food"
    if key == "healthcare" or value in {"hospital", "clinic", "pharmacy", "doctors", "dentist"}:
        return "healthcare"
    if value in {"school", "college", "university", "kindergarten"}:
        return "education"
    if key in {"railway", "aeroway", "public_transport"} or value in {"bus_station", "bus_stop", "ferry_terminal"}:
        return "transport"
    if value in {"hotel", "hostel", "motel", "guest_house"}:
        return "accommodation"
    if value in {"park", "garden", "nature_reserve", "playground"}:
        return "park"
    if key == "historic" or value in {"museum", "attraction", "monument", "viewpoint"}:
        return "landmark"
    if value in {"fuel", "charging_station"}:
        return "fuel"
    if value in {"bank", "atm"}:
        return "banking"
    if feature in {"house", "house_number", "address"} or value in {"house", "address"}:
        return "address"
    if key == "highway" or feature in {"street", "road"}:
        return "street"
    if feature in {"country", "state", "county", "region", "continent"} or key == "boundary":
        return "administrative_area"
    if feature in {"city", "town", "village", "hamlet", "municipality", "district", "suburb", "neighbourhood", "locality", "quarter"} or key == "place":
        return "locality"
    if key == "building" or feature == "building":
        return "building"
    if key in {"natural", "waterway", "landuse"}:
        return "natural_feature"
    if key in {"amenity", "leisure", "tourism", "office", "craft"}:
        return "poi"
    return "other"


def _address(raw: dict) -> dict:
    code = first(raw.get("countrycode"), raw.get("country_code"), limit=10)
    return {
        "street": first(raw.get("street"), raw.get("road"), raw.get("pedestrian"), raw.get("footway")),
        "house_number": first(raw.get("housenumber"), raw.get("house_number"), limit=100),
        "neighborhood": first(raw.get("district"), raw.get("neighbourhood"), raw.get("suburb"), raw.get("quarter"), limit=140),
        "locality": first(raw.get("city"), raw.get("town"), raw.get("village"), raw.get("municipality"), raw.get("hamlet"), raw.get("locality"), raw.get("district"), limit=140),
        "region": first(raw.get("state"), raw.get("region"), raw.get("county"), limit=140),
        "postcode": text(raw.get("postcode"), 40),
        "country": text(raw.get("country"), 120),
        "country_code": code.upper() if code and re.fullmatch(r"[A-Za-z]{2}", code) else None,
    }


def _formatted(name: str | None, address: dict) -> str | None:
    street = " ".join(v for v in (address["house_number"], address["street"]) if v)
    parts = []
    seen = set()
    for value in (name, street or None, address["neighborhood"], address["locality"], address["region"], address["postcode"], address["country"]):
        if value and value.casefold() not in seen:
            parts.append(value)
            seen.add(value.casefold())
    return text(", ".join(parts), 500)


def normalize_place(raw: Any, *, photon: bool) -> dict | None:
    if not isinstance(raw, dict):
        return None
    if photon:
        geom, props = raw.get("geometry"), raw.get("properties")
        if not isinstance(geom, dict) or geom.get("type") != "Point" or not isinstance(props, dict):
            return None
        point = geom.get("coordinates")
        if not isinstance(point, list) or len(point) != 2 or any(type(v) not in (int, float) for v in point):
            return None
        coord = coordinates(point[1], point[0])
        address = _address(props)
        name = first(props.get("name"), address["street"], address["locality"], address["country"])
        key, value, feature = (text(props.get(k), 100) for k in ("osm_key", "osm_value", "type"))
        extent = bbox(props.get("extent"), photon=True)
        formatted = _formatted(name, address)
    else:
        props = raw
        if raw.get("error"):
            return None
        coord = coordinates(raw.get("lat"), raw.get("lon"))
        source = raw.get("address") if isinstance(raw.get("address"), dict) else {}
        address = _address(source)
        formatted = text(raw.get("display_name"), 500)
        name = first(raw.get("name"), source.get("amenity"), source.get("shop"), source.get("tourism"),
                     formatted.split(",", 1)[0] if formatted else None, address["street"], address["locality"], address["country"])
        key, value, feature = first(raw.get("category"), raw.get("class"), limit=100), text(raw.get("type"), 100), text(raw.get("addresstype"), 100)
        extent = bbox(raw.get("boundingbox"), photon=False)
        formatted = formatted or _formatted(name, address)
    if coord is None or not name or not formatted:
        return None
    return {"id": osm_identity(props.get("osm_type"), props.get("osm_id")), "name": name,
            "category": category(key, value, feature), "feature_type": value or feature,
            "coordinates": coord, "address": {"formatted": formatted, **address}, "bounding_box": extent}


def coordinate_place(point: dict) -> dict:
    label = f'{point["latitude"]:.7f}, {point["longitude"]:.7f}'
    return {"id": None, "name": label, "category": "coordinates", "feature_type": None,
            "coordinates": point, "address": {"formatted": None, **_address({})}, "bounding_box": None}


def folded(value: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", value).casefold().split())


def distance_meters(a: dict, b: dict) -> float:
    la, lb = map(math.radians, (a["latitude"], b["latitude"]))
    dlat = lb - la
    dlon = math.radians(b["longitude"] - a["longitude"])
    h = math.sin(dlat / 2)**2 + math.cos(la) * math.cos(lb) * math.sin(dlon / 2)**2
    return 12_742_000 * math.asin(math.sqrt(min(1, max(0, h))))


def place_matches_request(place: dict, request: dict) -> bool:
    country = request.get("country_code")
    if country and place["address"]["country_code"] != country:
        return False
    if request.get("category") and place["category"] != request["category"]:
        return False
    point = place["coordinates"]
    if request.get("viewport") and not viewport_contains(request["viewport"], point):
        return False
    radius = request.get("radius_meters")
    if radius is not None:
        bias = coordinates(request.get("latitude"), request.get("longitude"))
        if bias is None or distance_meters(bias, point) > radius:
            return False
    return True


def ranked_places(places: list[dict], request: dict) -> list[dict]:
    bias = coordinates(request.get("latitude"), request.get("longitude"))
    viewport = request.get("viewport")
    if bias is None and viewport:
        west, east = viewport["west"], viewport["east"]
        center = west + ((east - west) % 360) / 2
        bias = {"latitude": (viewport["south"] + viewport["north"]) / 2,
                "longitude": (center + 180) % 360 - 180}
    seen_ids, seen_points = set(), set()
    ranked = []
    for index, place in enumerate(places):
        if not place_matches_request(place, request):
            continue
        point = place["coordinates"]
        identity = place["id"]
        fallback = (folded(place["name"]), place["category"], point["latitude"], point["longitude"],
                    folded(place["address"]["formatted"]))
        if (identity and identity in seen_ids) or (not identity and fallback in seen_points):
            continue
        if identity:
            seen_ids.add(identity)
        seen_points.add(fallback)
        distance = distance_meters(bias, point) if bias else 0
        if request.get("discovery"):
            score = (distance, index)
        else:
            lexical, matched = lexical_score(place, request["query"], request.get("address_parts"))
            proximity = 2 / (1 + distance / 10_000) if bias else 0
            score = (-lexical, -matched, index - proximity, index)
        ranked.append((score, place))
    return [place for _, place in sorted(ranked, key=lambda item: item[0])[:request["limit"]]]
