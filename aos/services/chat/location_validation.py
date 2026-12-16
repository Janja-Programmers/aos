"""Strict Chat location input validation built on canonical Maps WGS84 rules."""
from __future__ import annotations
import math
from typing import Any
from aos.services.maps.validation import validate_latitude, validate_longitude
from aos.services.maps.errors import MapsError
from aos.services.chat.errors import ChatError
from aos.services.chat.validation import normalize_text

DURATIONS = frozenset({900, 3600, 28800})


def location_coordinates(data: dict[str, Any]) -> dict[str, Any]:
    allowed = {"latitude", "longitude", "accuracy_m"}
    if set(data) - allowed:
        raise ChatError("Unsupported location coordinate field.", code="CHAT_UNKNOWN_FIELD")
    try:
        latitude = round(float(validate_latitude(data.get("latitude"))), 7)
        longitude = round(float(validate_longitude(data.get("longitude"))), 7)
        accuracy = data.get("accuracy_m")
        if accuracy is not None:
            if isinstance(accuracy, bool):
                raise ValueError("Invalid accuracy")
            accuracy = float(accuracy)
            if not math.isfinite(accuracy) or accuracy < 0 or accuracy > 10000:
                raise ValueError("Invalid accuracy")
    except (MapsError, ValueError, TypeError, OverflowError) as exc:
        raise ChatError("Invalid location coordinates.", code="CHAT_INVALID_REQUEST", http_status=422) from exc
    return {"latitude": latitude, "longitude": longitude, "accuracy_m": accuracy}


def validate_location_share(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ChatError("location must be an object.", code="CHAT_INVALID_REQUEST", http_status=422)
    if set(value) - {"kind", "latitude", "longitude", "accuracy_m", "duration_seconds", "label"}:
        raise ChatError("Unsupported location field.", code="CHAT_UNKNOWN_FIELD")
    kind = value.get("kind")
    if not isinstance(kind, str) or kind not in {"static", "live"}:
        raise ChatError("location.kind must be static or live.", code="CHAT_INVALID_REQUEST", http_status=422)
    point = location_coordinates({k: value[k] for k in ("latitude", "longitude", "accuracy_m") if k in value})
    duration = value.get("duration_seconds")
    if kind == "live":
        if type(duration) is not int or duration not in DURATIONS:
            raise ChatError("Live location duration must be 900, 3600, or 28800 seconds.",code="CHAT_INVALID_REQUEST",http_status=422)
    elif duration is not None:
        raise ChatError("Static locations cannot have a duration.",code="CHAT_INVALID_REQUEST",http_status=422)
    label = normalize_text(value.get("label"), field="location.label", max_length=160)
    return {**point, "kind":kind, "duration_seconds": duration if kind=="live" else None, "label":label or None}
