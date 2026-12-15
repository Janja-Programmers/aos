"""Versioned, privacy-safe Redis caching for Maps responses."""

from __future__ import annotations

import hashlib
import json
import math
from typing import Any

import frappe

_CACHE_VERSION = "v4"
_MAX_CACHE_VALUE_BYTES = 1_500_000


def maps_cache_key(namespace: str, payload: Any) -> str:
    canonical = json.dumps(
        payload,
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
        default=str,
    )
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    safe_namespace = "".join(
        character if character.isalnum() or character in {"_", "-"} else "_"
        for character in str(namespace or "maps")
    )[:40]
    return f"aos:maps:{_CACHE_VERSION}:{safe_namespace}:{digest}"


def _reject_constant(value: str) -> None:
    raise ValueError("Non-finite JSON constant")


def _finite_float(value: str) -> float:
    result = float(value)
    if not math.isfinite(result):
        raise ValueError("Non-finite JSON number")
    return result


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate JSON key")
        result[key] = value
    return result


def get_cached_json(key: str, *, expected_type: type) -> Any | None:
    """Treat invalid or unavailable cache data as a miss, not a public error."""
    try:
        cached = frappe.cache().get_value(str(key)[:256])
        # The writer stores JSON text only. Native Python containers bypass the
        # encoded-size and JSON validity checks and are not accepted.
        if isinstance(cached, bytes):
            if len(cached) > _MAX_CACHE_VALUE_BYTES:
                return None
            cached = cached.decode("utf-8")
        if not isinstance(cached, str) or len(cached) > _MAX_CACHE_VALUE_BYTES:
            return None
        if len(cached.encode("utf-8")) > _MAX_CACHE_VALUE_BYTES:
            return None
        decoded = json.loads(cached, parse_constant=_reject_constant, parse_float=_finite_float, object_pairs_hook=_unique_object)
    except Exception:
        return None
    return decoded if type(decoded) is expected_type else None


def set_cached_json(key: str, payload: Any, *, ttl_seconds: int) -> None:
    try:
        encoded = json.dumps(
            payload,
            ensure_ascii=False,
            separators=(",", ":"),
            sort_keys=True,
            allow_nan=False,
        )
        if len(encoded.encode("utf-8")) > _MAX_CACHE_VALUE_BYTES:
            return
        frappe.cache().set_value(
            str(key)[:256],
            encoded,
            expires_in_sec=max(1, int(ttl_seconds)),
        )
    except Exception:
        pass
