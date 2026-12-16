"""Strict, bounded validation for the global Maps domain."""

from __future__ import annotations

import json
import math
import re
import unicodedata
from typing import Any

from aos.api.maps.constants import (
	AUTOCOMPLETE_DEFAULT_LIMIT,
	AUTOCOMPLETE_MAX_LIMIT,
	COORDINATE_PRECISION,
	LATITUDE_MAX,
	LATITUDE_MIN,
	LONGITUDE_MAX,
	LONGITUDE_MIN,
	ROUTE_ALLOWED_MODES,
	ROUTE_MAX_ALTERNATIVES,
	ROUTE_DEFAULT_MODE,
	ROUTE_DEFAULT_LANGUAGE,
	ROUTE_LANGUAGE_MAX_LENGTH,
	ROUTE_MAX_LOCATIONS,
	SEARCH_DEFAULT_LIMIT,
	SEARCH_MAX_LIMIT,
	SEARCH_MAX_QUERY_LENGTH,
	SEARCH_MIN_QUERY_LENGTH,
)
from aos.services.sellers.constants import (
	LOCATION_INSTRUCTIONS_MAX_LENGTH,
	LOCATION_NAME_MAX_LENGTH,
	SELLER_MAP_POINTS_DEFAULT_ZOOM,
	SELLER_MAP_POINTS_MAX_ZOOM,
	SELLER_MAP_POINTS_MIN_ZOOM,
)

from .errors import MapsValidationError
from .geocoding import parse_coordinate_query
from .search_policy import ADDRESS_FIELDS, CATEGORY_QUERIES, SEARCH_CATEGORIES, MIN_RADIUS_METERS, MAX_RADIUS_METERS, MAX_VIEWPORT_SPAN

_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_LANGUAGE_RE = re.compile(r"^[A-Za-z]{2,3}(?:-[A-Za-z0-9]{2,8})*$")
_COUNTRY_CODE_RE = re.compile(r"^[A-Za-z]{2}$")
_SCRIPT_SCHEME_RE = re.compile(r"(?:javascript|data|vbscript)\s*:", re.IGNORECASE)
_MAX_ROUTE_JSON_BYTES = 64 * 1024
_MAX_VIEWPORT_SPAN_DEGREES = 30.0
_HIGH_ZOOM_MAX_SPAN_DEGREES = 2.0

_SEARCH_KEYS = frozenset({"q", "limit", "country_code", "language", "latitude", "longitude", "category", "viewport", "radius_meters", "address"})
_REVERSE_KEYS = frozenset({"latitude", "longitude", "language"})
_ROUTE_KEYS = frozenset({"locations", "travel_mode", "alternatives", "preferences", "language"})
_MAP_POINTS_KEYS = frozenset(
	{"north", "south", "east", "west", "zoom", "seller_type", "business_category", "is_verified"}
)
_GET_LOCATION_KEYS = frozenset({"seller_id"})
_SET_LOCATION_KEYS = frozenset(
	{"latitude", "longitude", "location_name", "location_instructions", "expected_version"}
)
_REMOVE_LOCATION_KEYS = frozenset({"expected_version"})
_LOCATION_POINT_KEYS = frozenset({"latitude", "longitude", "kind"})


def validate_search_request(
	payload: dict[str, Any],
	*,
	default_limit: int = SEARCH_DEFAULT_LIMIT,
	max_limit: int = SEARCH_MAX_LIMIT,
) -> dict[str, Any]:
	request = _mapping(payload)
	_reject_unknown(request, _SEARCH_KEYS)
	category = validate_choice(request.get("category"), label="category", default=None, allowed=SEARCH_CATEGORIES)
	address = _search_address(request.get("address"))
	viewport = _search_viewport(request.get("viewport"))
	latitude = validate_optional_latitude(request.get("latitude"))
	longitude = validate_optional_longitude(request.get("longitude"))
	if (latitude is None) != (longitude is None):
		raise MapsValidationError("Both latitude and longitude are required when using location bias.")
	radius = validate_integer(request.get("radius_meters"), label="radius_meters", default=None,
		minimum=MIN_RADIUS_METERS, maximum=MAX_RADIUS_METERS)
	if radius is not None and latitude is None:
		raise MapsValidationError("A radius requires latitude and longitude.")
	if radius is not None and viewport is not None:
		raise MapsValidationError("Use either viewport or radius, not both.")
	country = validate_country_code(request.get("country_code"))
	raw_query = request.get("q")
	if raw_query is not None and not isinstance(raw_query, str):
		raise MapsValidationError("Search query must be text.", code="INVALID_SEARCH_QUERY")
	query = normalize_optional_text(raw_query, label="Search query", max_length=SEARCH_MAX_QUERY_LENGTH)
	if query and address:
		raise MapsValidationError("Use either q or structured address, not both.")
	discovery = not query and not address
	if discovery:
		if category not in CATEGORY_QUERIES or (radius is None and viewport is None):
			raise MapsValidationError("Category discovery requires a supported category and viewport or radius.", code="INVALID_SEARCH_QUERY")
		query = CATEGORY_QUERIES[category]
	elif address:
		street = " ".join(address[k] for k in ("house_number", "street") if k in address)
		query = ", ".join(v for v in (street, *(address.get(k) for k in ADDRESS_FIELDS[2:])) if v)
		query = normalize_required_text(query, label="Structured address", max_length=SEARCH_MAX_QUERY_LENGTH)
	if len(query) < SEARCH_MIN_QUERY_LENGTH:
		raise MapsValidationError(
			f"Search query must contain at least {SEARCH_MIN_QUERY_LENGTH} characters.", code="INVALID_SEARCH_QUERY")
	point = parse_coordinate_query(query) if not address and not discovery else None
	if point is not None and (country or category or radius is not None or viewport is not None):
		raise MapsValidationError("A coordinate query cannot include geographic or category filters.")
	return {
		"query": query, "coordinate_query": point,
		"limit": validate_limit(request.get("limit"), default=default_limit, maximum=max_limit),
		"country_code": country, "language": validate_language(request.get("language")),
		"latitude": latitude, "longitude": longitude, "category": category,
		"viewport": viewport, "radius_meters": radius, "address_parts": address, "discovery": discovery,
	}


def _search_object(raw, label):
	if raw is None or raw == "":
		return None
	if isinstance(raw, str):
		if len(raw.encode("utf-8")) > 2048:
			raise MapsValidationError(f"{label} payload is too large.")
		try:
			raw = json.loads(raw, object_pairs_hook=_unique_search_fields)
		except (ValueError, RecursionError) as exc:
			raise MapsValidationError(f"{label} must be a JSON object.") from exc
	return _mapping(raw)


def _unique_search_fields(pairs):
	result = {}
	for key, value in pairs:
		if key in result:
			raise ValueError("Duplicate search field")
		result[key] = value
	return result


def _search_address(raw):
	value = _search_object(raw, "address")
	if value is None:
		return None
	_reject_unknown(value, frozenset(ADDRESS_FIELDS), label="address")
	if not value or any(not isinstance(v, str) for v in value.values()):
		raise MapsValidationError("Structured address requires text fields.")
	parts = {k: normalize_required_text(v, label=k, max_length=100) for k, v in value.items()}
	if "house_number" in parts and "street" not in parts:
		raise MapsValidationError("A house number requires a street.")
	return parts


def _search_viewport(raw):
	value = _search_object(raw, "viewport")
	if value is None:
		return None
	_reject_unknown(value, frozenset({"west", "south", "east", "north"}), label="viewport")
	west, east = (validate_longitude(value.get(k)) for k in ("west", "east"))
	south, north = (validate_latitude(value.get(k)) for k in ("south", "north"))
	span = _longitude_span(west=west, east=east)
	if not 0 < span <= MAX_VIEWPORT_SPAN or not 0 < north - south <= MAX_VIEWPORT_SPAN:
		raise MapsValidationError("Viewport must have positive spans of at most 30 degrees.")
	return {"west": west, "south": south, "east": east, "north": north}


def validate_autocomplete_request(payload: dict[str, Any]) -> dict[str, Any]:
	return validate_search_request(payload, default_limit=AUTOCOMPLETE_DEFAULT_LIMIT, max_limit=AUTOCOMPLETE_MAX_LIMIT)


def validate_reverse_geocode_request(payload: dict[str, Any]) -> dict[str, Any]:
	request = _mapping(payload)
	_reject_unknown(request, _REVERSE_KEYS)
	return {
		"latitude": validate_latitude(request.get("latitude")),
		"longitude": validate_longitude(request.get("longitude")),
		"language": validate_language(request.get("language")),
	}


def validate_route_request(payload: dict[str, Any]) -> dict[str, Any]:
	request = _mapping(payload)
	_reject_unknown(request, _ROUTE_KEYS)
	locations = validate_route_locations(request.get("locations"))
	mode = validate_choice(request.get("travel_mode"), label="travel_mode", default=ROUTE_DEFAULT_MODE, allowed=ROUTE_ALLOWED_MODES)
	alternatives = validate_integer(request.get("alternatives"), label="alternatives", default=0, minimum=0, maximum=ROUTE_MAX_ALTERNATIVES)
	if alternatives and len(locations) != 2:
		raise MapsValidationError("Alternative routes require exactly two locations.")
	preferences = request.get("preferences", {})
	if isinstance(preferences, str):
		if len(preferences.encode("utf-8")) > 1024:
			raise MapsValidationError("preferences payload is too large.")
		try:
			preferences = json.loads(preferences)
		except (ValueError, RecursionError) as exc:
			raise MapsValidationError("preferences must be an object.") from exc
	preferences = _mapping(preferences)
	keys = frozenset({"avoid_tolls", "avoid_highways", "avoid_ferries"})
	_reject_unknown(preferences, keys, label="preferences")
	if any(type(value) is not bool for value in preferences.values()):
		raise MapsValidationError("Route preferences must be booleans.")
	preferences = {key: preferences.get(key, False) for key in sorted(keys)}
	if mode in {"walking", "cycling"} and (preferences["avoid_tolls"] or preferences["avoid_highways"]):
		raise MapsValidationError("Toll and highway preferences require a motorized travel mode.")
	return {
		"locations": locations,
		"travel_mode": mode,
		"alternatives": alternatives,
		"preferences": preferences,
		"language": validate_language(request.get("language")) or ROUTE_DEFAULT_LANGUAGE,
	}


def validate_route_locations(locations: Any) -> list[dict[str, Any]]:
	parsed = _parse_locations(locations)
	if not 2 <= len(parsed) <= ROUTE_MAX_LOCATIONS:
		raise MapsValidationError(f"A route requires 2 to {ROUTE_MAX_LOCATIONS} locations.")
	normalized: list[dict[str, Any]] = []
	for index, raw in enumerate(parsed):
		if not isinstance(raw, dict):
			raise MapsValidationError(f"Route location {index + 1} must be an object.")
		_reject_unknown(raw, _LOCATION_POINT_KEYS, label=f"Route location {index + 1}")
		kind = validate_choice(raw.get("kind"), label="kind", default="stop", allowed={"stop", "via"})
		if index in {0, len(parsed) - 1} and kind != "stop":
			raise MapsValidationError("Origin and destination must be stops.")
		point = {"latitude": validate_latitude(raw.get("latitude")), "longitude": validate_longitude(raw.get("longitude")), "kind": kind}
		if normalized and all(normalized[-1][key] == point[key] for key in ("latitude", "longitude")):
			raise MapsValidationError("Consecutive route locations must be different.")
		normalized.append(point)
	return normalized


def validate_map_points_request(payload: dict[str, Any]) -> dict[str, Any]:
	request = _mapping(payload)
	_reject_unknown(request, _MAP_POINTS_KEYS)
	north = validate_coordinate(value=request.get("north"), label="north", minimum=-90, maximum=90)
	south = validate_coordinate(value=request.get("south"), label="south", minimum=-90, maximum=90)
	east = validate_coordinate(value=request.get("east"), label="east", minimum=-180, maximum=180)
	west = validate_coordinate(value=request.get("west"), label="west", minimum=-180, maximum=180)
	if north <= south:
		raise MapsValidationError("north must be greater than south.")
	zoom = validate_integer(
		request.get("zoom"),
		label="zoom",
		default=SELLER_MAP_POINTS_DEFAULT_ZOOM,
		minimum=SELLER_MAP_POINTS_MIN_ZOOM,
		maximum=SELLER_MAP_POINTS_MAX_ZOOM,
	)
	lat_span = north - south
	lon_span = _longitude_span(west=west, east=east)
	if lat_span > _MAX_VIEWPORT_SPAN_DEGREES or lon_span > _MAX_VIEWPORT_SPAN_DEGREES:
		raise MapsValidationError("Viewport is too large.")
	if zoom >= 14 and (lat_span > _HIGH_ZOOM_MAX_SPAN_DEGREES or lon_span > _HIGH_ZOOM_MAX_SPAN_DEGREES):
		raise MapsValidationError("Viewport is too large for this zoom level.")
	seller_type = normalize_optional_text(request.get("seller_type"), label="seller_type", max_length=40)
	if seller_type and seller_type not in {"Individual", "Business"}:
		raise MapsValidationError("seller_type must be Individual or Business.")
	return {
		"north": north,
		"south": south,
		"east": east,
		"west": west,
		"crosses_antimeridian": east < west,
		"zoom": zoom,
		"seller_type": seller_type,
		"business_category": normalize_optional_text(
			request.get("business_category"), label="business_category", max_length=140
		),
		"is_verified": parse_optional_boolean(request.get("is_verified"), field_label="is_verified"),
	}


def validate_get_seller_location_request(payload: dict[str, Any]) -> dict[str, Any]:
	request = _mapping(payload)
	_reject_unknown(request, _GET_LOCATION_KEYS)
	return {
		"seller_reference": normalize_optional_text(request.get("seller_id"), label="seller_id", max_length=160)
	}


def validate_set_seller_location_request(payload: dict[str, Any]) -> dict[str, Any]:
	request = _mapping(payload)
	_reject_unknown(request, _SET_LOCATION_KEYS)
	return {
		"latitude": validate_latitude(request.get("latitude")),
		"longitude": validate_longitude(request.get("longitude")),
		"location_name": normalize_optional_public_text(
			request.get("location_name"), label="Location name", max_length=LOCATION_NAME_MAX_LENGTH
		),
		"location_instructions": normalize_optional_public_text(
			request.get("location_instructions"),
			label="Location instructions",
			max_length=LOCATION_INSTRUCTIONS_MAX_LENGTH,
		),
		"expected_version": validate_optional_version(request.get("expected_version")),
	}


def validate_remove_seller_location_request(payload: dict[str, Any]) -> dict[str, Any]:
	request = _mapping(payload)
	_reject_unknown(request, _REMOVE_LOCATION_KEYS)
	return {"expected_version": validate_optional_version(request.get("expected_version"))}


def validate_optional_version(value: Any) -> int | None:
	if value is None or value == "":
		return None
	return validate_integer(value, label="expected_version", default=0, minimum=0, maximum=2_147_483_647)


def validate_optional_latitude(value: Any) -> float | None:
	return None if value is None or value == "" else validate_latitude(value)


def validate_optional_longitude(value: Any) -> float | None:
	return None if value is None or value == "" else validate_longitude(value)


def validate_latitude(value: Any) -> float:
	return validate_coordinate(value=value, label="Latitude", minimum=LATITUDE_MIN, maximum=LATITUDE_MAX)


def validate_longitude(value: Any) -> float:
	return validate_coordinate(value=value, label="Longitude", minimum=LONGITUDE_MIN, maximum=LONGITUDE_MAX)


def validate_coordinate(*, value: Any, label: str, minimum: float, maximum: float) -> float:
	if value is None or value == "":
		raise MapsValidationError(f"{label} is required.")
	if isinstance(value, bool) or isinstance(value, (dict, list, tuple, set, bytes, bytearray)):
		raise MapsValidationError(f"{label} must be a valid number.")
	try:
		normalized = float(value)
	except (TypeError, ValueError, OverflowError) as exc:
		raise MapsValidationError(f"{label} must be a valid number.") from exc
	if not math.isfinite(normalized):
		raise MapsValidationError(f"{label} must be a finite number.")
	if normalized < minimum or normalized > maximum:
		raise MapsValidationError(f"{label} must be between {minimum:g} and {maximum:g}.")
	return round(normalized, COORDINATE_PRECISION)


def validate_limit(value: Any, *, default: int, maximum: int) -> int:
	return validate_integer(value, label="limit", default=default, minimum=1, maximum=maximum, clamp_maximum=True)


def validate_integer(
	value: Any,
	*,
	label: str,
	default: int,
	minimum: int,
	maximum: int,
	clamp_maximum: bool = False,
) -> int:
	if value is None or value == "":
		return default
	if isinstance(value, bool) or isinstance(value, (dict, list, tuple, set, float)):
		raise MapsValidationError(f"{label} must be an integer.")
	try:
		parsed = int(str(value).strip())
	except (TypeError, ValueError) as exc:
		raise MapsValidationError(f"{label} must be an integer.") from exc
	if parsed < minimum:
		raise MapsValidationError(f"{label} must be at least {minimum}.")
	if parsed > maximum:
		if clamp_maximum:
			return maximum
		raise MapsValidationError(f"{label} must not exceed {maximum}.")
	return parsed


def validate_choice(value: Any, *, label: str, default: str, allowed: set[str]) -> str:
	if value is None or value == "":
		return default
	if isinstance(value, (dict, list, tuple, set, bytes, bytearray)):
		raise MapsValidationError(f"{label} is invalid.")
	normalized = str(value).strip().lower()
	if normalized not in allowed:
		raise MapsValidationError(f"{label} must be one of: {', '.join(sorted(allowed))}.")
	return normalized


def validate_language(value: Any) -> str | None:
	normalized = normalize_optional_text(value, label="language", max_length=ROUTE_LANGUAGE_MAX_LENGTH)
	if not normalized:
		return None
	if not _LANGUAGE_RE.fullmatch(normalized):
		raise MapsValidationError("language must be a valid BCP-47-style language tag.")
	return normalized


def validate_country_code(value: Any) -> str | None:
	normalized = normalize_optional_text(value, label="country_code", max_length=2)
	if not normalized:
		return None
	if not _COUNTRY_CODE_RE.fullmatch(normalized):
		raise MapsValidationError("country_code must be a two-letter ISO country code.")
	return normalized.upper()


def parse_boolean(value: Any, *, default: bool, field_label: str) -> bool:
	if value is None or value == "":
		return default
	parsed = parse_optional_boolean(value, field_label=field_label)
	return default if parsed is None else parsed


def parse_optional_boolean(value: Any, *, field_label: str) -> bool | None:
	if value is None or value == "":
		return None
	if isinstance(value, bool):
		return value
	if isinstance(value, int) and value in {0, 1}:
		return bool(value)
	normalized = str(value).strip().lower()
	if normalized in {"1", "true"}:
		return True
	if normalized in {"0", "false"}:
		return False
	raise MapsValidationError(f"{field_label} must be true or false.")


def normalize_required_text(value: Any, *, label: str, max_length: int) -> str:
	normalized = normalize_optional_text(value, label=label, max_length=max_length)
	if not normalized:
		raise MapsValidationError(f"{label} is required.")
	return normalized


def normalize_optional_text(value: Any, *, label: str, max_length: int) -> str | None:
	if value is None or value == "":
		return None
	if isinstance(value, (dict, list, tuple, set, bytes, bytearray)):
		raise MapsValidationError(f"{label} must be text.")
	normalized = " ".join(unicodedata.normalize("NFKC", str(value)).strip().split())
	if not normalized:
		return None
	if _CONTROL_RE.search(normalized):
		raise MapsValidationError(f"{label} contains unsupported control characters.")
	if len(normalized) > max_length:
		raise MapsValidationError(f"{label} must not exceed {max_length} characters.")
	return normalized


def normalize_optional_public_text(value: Any, *, label: str, max_length: int) -> str | None:
	normalized = normalize_optional_text(value, label=label, max_length=max_length)
	if normalized and _SCRIPT_SCHEME_RE.search(normalized):
		raise MapsValidationError(f"{label} contains an unsupported value.")
	return normalized


def _mapping(value: Any) -> dict[str, Any]:
	if not isinstance(value, dict):
		raise MapsValidationError("Request payload must be an object.")
	return dict(value)


def _reject_unknown(payload: dict[str, Any], allowed: frozenset[str], *, label: str = "Request") -> None:
	unknown = sorted(str(key) for key in payload if key not in allowed)
	if unknown:
		raise MapsValidationError(f"{label} contains unsupported fields: {', '.join(unknown)}.")


def _parse_locations(value: Any) -> list[Any]:
	if value is None or value == "":
		return []
	if isinstance(value, str):
		if len(value.encode("utf-8")) > _MAX_ROUTE_JSON_BYTES:
			raise MapsValidationError("locations payload is too large.")
		try:
			value = json.loads(value)
		except (ValueError, RecursionError) as exc:
			raise MapsValidationError("locations must be a JSON array.") from exc
	if not isinstance(value, list):
		raise MapsValidationError("locations must be an array.")
	return value


def _longitude_span(*, west: float, east: float) -> float:
	return east - west if east >= west else (180.0 - west) + (east + 180.0)
