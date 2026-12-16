"""Bounded Maps telemetry: never emit request payloads or identity labels."""
from __future__ import annotations

import json
import math
import time
from contextvars import ContextVar
from functools import wraps

import frappe

_OPERATIONS = frozenset({"config", "autocomplete", "search", "reverse", "route", "calculate_route",
                         "place search", "reverse geocoding", "route calculation", "status check", "geographic analysis"})
_PROVIDERS = frozenset({"photon", "nominatim", "valhalla"})
_LOG_EVENTS = frozenset({"maps.autocomplete", "maps.search", "maps.reverse", "maps.route",
    "maps.seller_location.read", "maps.seller_location.updated", "maps.seller_location.removed",
    "maps.seller_points.listed", "maps.provider.fallback", "maps.provider.error"})
_LOG_OUTCOMES = frozenset({"success", "rejected", "failure", "cache_hit", "idempotent"})
_API_EVENTS = frozenset("api." + op for op in ("config", "autocomplete", "search", "reverse", "route", "navigation", "analysis"))
_PROVIDER_EVENTS = frozenset("provider." + provider for provider in _PROVIDERS)
_CACHE_EVENTS = frozenset("cache." + op for op in ("autocomplete", "search", "reverse", "route"))
_RATE_EVENTS = frozenset("admission." + op for op in ("config", "autocomplete", "search", "reverse", "calculate_route", "navigation", "navigation_plan", "analysis"))
_EVENT_OUTCOMES = {
    **{event: frozenset({"success", "rejected", "rate_limited", "not_found", "dependency", "failure"}) for event in _API_EVENTS},
    **{event: frozenset({"success", "not_found", "timeout", "deadline", "failure"}) for event in _PROVIDER_EVENTS},
    **{event: frozenset({"hit", "miss", "invalid", "bypass"}) for event in _CACHE_EVENTS},
    **{event: frozenset({"rejected", "unavailable"}) for event in _RATE_EVENTS},
    "cache.transport": frozenset({"miss", "invalid", "unavailable", "decoded"}),
    "cache.write": frozenset({"stored", "skipped", "unavailable"}),
    "provider.photon.retry": frozenset({"started"}),
    "provider.fallback": frozenset({"failure", "empty", "invalid", "used"}),
}
_TIMED_EVENTS = _API_EVENTS | _PROVIDER_EVENTS
_LATENCY_BOUNDS = ((0.01, "le_10ms"), (0.05, "le_50ms"), (0.1, "le_100ms"),
                   (0.25, "le_250ms"), (0.5, "le_500ms"), (1, "le_1s"),
                   (2.5, "le_2_5s"), (5, "le_5s"), (10, "le_10s"), (20, "le_20s"))
_BANDS = frozenset(label for _, label in _LATENCY_BOUNDS) | {"gt_20s"}
_PENDING = ContextVar("maps_telemetry_pending", default=None)
_MAX_PENDING = 32


def _allowed(value, choices):
    return type(value) is str and value in choices


def maps_log(event: str, *, operation=None, provider=None, outcome="success", count=None,
             cached=None, status=None) -> None:
    """Strict allowlists, not truncation of arbitrary sensitive strings."""
    try:
        if not _allowed(event, _LOG_EVENTS):
            return
        payload = {
            "event": event,
            "operation": operation if _allowed(operation, _OPERATIONS) else None,
            "provider": provider if _allowed(provider, _PROVIDERS) else None,
            "outcome": outcome if _allowed(outcome, _LOG_OUTCOMES) else "failure",
            "count": min(5000, max(0, count)) if type(count) is int else 0,
            "cached": cached if type(cached) is bool else None,
            "status": status if _allowed(status, {"pins", "clusters"}) or (type(status) is int and 100 <= status <= 599) else None,
        }
        frappe.logger("aos.maps", allow_site=True, with_more_info=False).info(json.dumps(payload, sort_keys=True, separators=(",", ":")))
    except Exception:
        pass


def valid_metric_field(event, outcome, band):
    return (type(event) is str and event in _EVENT_OUTCOMES
            and _allowed(outcome, _EVENT_OUTCOMES[event])
            and _allowed(band, _BANDS if event in _TIMED_EVENTS else {"none"}))


def record(event: str, outcome: str, *, elapsed=None) -> None:
    """One Redis increment per observation; telemetry failure cannot reject work."""
    try:
        band = "none"
        if elapsed is not None:
            if type(elapsed) not in (int, float) or not math.isfinite(elapsed) or elapsed < 0:
                return
            band = next((label for upper, label in _LATENCY_BOUNDS if elapsed <= upper), "gt_20s")
        if valid_metric_field(event, outcome, band):
            field = f"{event}|{outcome}|{band}"
            pending = _PENDING.get()
            if pending is None:
                _write_metric(field)
            elif len(pending) < _MAX_PENDING:
                pending.append(field)
    except Exception:
        pass


def _write_metric(field):
    try:
        from aos.utils.metrics import _REDIS_KEYS, _redis_increment
        return _redis_increment(_REDIS_KEYS["maps_events"], field)
    except Exception:
        return False


def defer_telemetry(func):
    """Keep metric writes outside provider budgets and nested domain operations."""
    @wraps(func)
    def wrapped(*args, **kwargs):
        if _PENDING.get() is not None:
            return func(*args, **kwargs)
        pending = []
        token = _PENDING.set(pending)
        try:
            return func(*args, **kwargs)
        finally:
            _PENDING.reset(token)
            for field in pending:
                if not _write_metric(field):
                    break  # Do not amplify a failed telemetry dependency.
    return wrapped


def _api_outcome(response):
    if not isinstance(response, dict):
        return "failure"
    if response.get("ok") is True:
        return "success"
    code = response.get("error")
    if code == "RATE_LIMIT":
        return "rate_limited"
    if code in ("MAP_SERVICE_ERROR", "MAP_TRAVEL_MODE_UNAVAILABLE"):
        return "dependency"
    if code in ("MAP_LOCATION_NOT_FOUND", "MAP_ROUTE_NOT_FOUND", "MAP_NAVIGATION_NOT_FOUND"):
        return "not_found"
    if isinstance(code, str):
        from aos.api.shared.responses import http_status_for_code
        if 400 <= http_status_for_code(code) < 500:
            return "rejected"
    return "failure"


def observe_api(operation):
    """Measure implementation boundary including its auth and admission checks."""
    def decorate(func):
        @wraps(func)
        def wrapped(*args, **kwargs):
            start = time.perf_counter()
            outcome = "failure"
            try:
                result = func(*args, **kwargs)
                try:
                    outcome = _api_outcome(result)
                except Exception:
                    pass
                return result
            finally:
                record("api." + operation, outcome, elapsed=time.perf_counter() - start)
        return defer_telemetry(wrapped)
    return decorate
