"""Canonical Maps domain service."""

from __future__ import annotations

from typing import Any

from aos.api.maps.clients.nominatim_client import NominatimClientError, get_nominatim_client
from aos.api.maps.clients.photon_client import PhotonClientError, get_photon_client
from aos.api.maps.clients.valhalla_client import get_valhalla_client
from aos.api.maps.constants import (
    AUTOCOMPLETE_CACHE_TTL_SECONDS,
    GEOCODER_PRIMARY_PHOTON,
    REVERSE_GEOCODE_CACHE_TTL_SECONDS,
    ROUTE_CACHE_TTL_SECONDS,
    SEARCH_CACHE_TTL_SECONDS,
)
from .cache import get_cached_json, maps_cache_key, set_cached_json
from .cache_contracts import valid_cached_place, valid_cached_places
from .errors import MapsDependencyError, MapsNotFoundError
from .geocoding import coordinate_place, normalize_place, ranked_places
from .observability import defer_telemetry, maps_log, record
from .provider_http import GEOCODING_BUDGET_SECONDS, ProviderDeadline
from .providers import geocoder_order, geocoder_revision, motorcycle_routing_enabled, routing_enabled, routing_revision
from .routing import serialize_routes, valid_cached_routes
from .search_policy import center_for, PHOTON_DISCOVERY, provider_boxes


class MapsService:
    @defer_telemetry
    def autocomplete(self, request: dict[str, Any]) -> dict[str, Any]:
        return self._search(request, autocomplete=True)

    @defer_telemetry
    def search(self, request: dict[str, Any]) -> dict[str, Any]:
        return self._search(request, autocomplete=False)

    def _search(self, request: dict, *, autocomplete: bool) -> dict:
        operation = "autocomplete" if autocomplete else "search"
        if request["coordinate_query"] is not None:
            record(f"cache.{operation}", "bypass")
            return {"items": [coordinate_place(request["coordinate_query"])], "count": 1, "cached": False}
        providers = geocoder_order()
        key = maps_cache_key(operation + "-v2", {"request": request, "providers": providers, "revision": geocoder_revision()})
        cached = get_cached_json(key, expected_type=list)
        if valid_cached_places(cached, limit=request["limit"], country_code=request.get("country_code"), request=request):
            record(f"cache.{operation}", "hit")
            return {"items": cached, "count": len(cached), "cached": True}
        record(f"cache.{operation}", "miss" if cached is None else "invalid")
        items, provider, degraded = self._places_with_fallback(request, providers=providers)
        if not degraded:
            ttl = AUTOCOMPLETE_CACHE_TTL_SECONDS if autocomplete else SEARCH_CACHE_TTL_SECONDS
            set_cached_json(key, items, ttl_seconds=ttl)
        maps_log(f"maps.{operation}", provider=provider, count=len(items), cached=False)
        return {"items": items, "count": len(items), "cached": False}

    @defer_telemetry
    def reverse(self, request: dict[str, Any]) -> dict[str, Any]:
        point = {"latitude": request["latitude"], "longitude": request["longitude"]}
        key = maps_cache_key("reverse", {"request": request, "providers": geocoder_order(), "revision": geocoder_revision()})
        cached = get_cached_json(key, expected_type=dict)
        if valid_cached_place(cached):
            record("cache.reverse", "hit")
            return {"coordinates": point, "place": cached, "cached": True}
        record("cache.reverse", "miss" if cached is None else "invalid")
        place, degraded = self._resolve(**point, language=request.get("language"))
        if not degraded:
            set_cached_json(key, place, ttl_seconds=REVERSE_GEOCODE_CACHE_TTL_SECONDS)
        return {"coordinates": point, "place": place, "cached": False}

    @defer_telemetry
    def resolve_location(self, *, latitude: float, longitude: float, language: str = "en") -> dict[str, Any]:
        place, _ = self._resolve(latitude=latitude, longitude=longitude, language=language)
        return place

    @defer_telemetry
    def _resolve(self, *, latitude: float, longitude: float, language: str | None) -> tuple[dict, bool]:
        providers = geocoder_order()
        failed = False
        deadline = ProviderDeadline(GEOCODING_BUDGET_SECONDS)
        for provider in providers:
            deadline.check(MapsDependencyError)
            if provider != providers[0]:
                record("provider.fallback", "used")
            try:
                photon = provider == GEOCODER_PRIMARY_PHOTON
                client = get_photon_client(deadline=deadline) if photon else get_nominatim_client(deadline=deadline)
                try:
                    raw = client.reverse_geocode(latitude=latitude, longitude=longitude, language=language)
                finally:
                    client.close()
                deadline.check(MapsDependencyError)
                records = raw if photon else ([raw] if raw is not None else [])
                places = [p for record in records if (p := normalize_place(record, photon=photon))]
                if records and not places:
                    record("provider.fallback", "invalid")
                    failed = True
                elif not places:
                    record("provider.fallback", "empty")
                deadline.check(MapsDependencyError)
                if places:
                    return places[0], failed or provider != providers[0]
            except (PhotonClientError, NominatimClientError):
                failed = True
                record("provider.fallback", "failure")
                maps_log("maps.provider.fallback", provider=provider, outcome="failure")
        deadline.check(MapsDependencyError)
        if failed or not providers:
            raise MapsDependencyError("The geocoding service is temporarily unavailable.")
        raise MapsNotFoundError("No usable address was found for this location.")

    @defer_telemetry
    def route(self, request: dict[str, Any]) -> dict[str, Any]:
        if not routing_enabled():
            raise MapsDependencyError("The routing service is disabled.")
        if request["travel_mode"] == "motorcycle" and not motorcycle_routing_enabled():
            raise MapsDependencyError("Motorcycle routing is not enabled.", code="MAP_TRAVEL_MODE_UNAVAILABLE")
        key = maps_cache_key("route-v4", {"request": request, "revision": routing_revision()})
        cached = get_cached_json(key, expected_type=dict)
        if valid_cached_routes(cached, request):
            record("cache.route", "hit")
            maps_log("maps.route", outcome="cache_hit", cached=True)
            return {**cached, "cached": True}
        record("cache.route", "miss" if cached is None else "invalid")
        client = get_valhalla_client()
        try:
            raw = client.get_route(request=request)
        finally:
            client.close()
        result = serialize_routes(raw, request)
        set_cached_json(key, result, ttl_seconds=ROUTE_CACHE_TTL_SECONDS)
        maps_log("maps.route", provider="valhalla", cached=False)
        return {**result, "cached": False}

    @defer_telemetry
    def _places_with_fallback(self, request: dict, *, providers: list[str]) -> tuple[list[dict], str, bool]:
        failed = False
        empty_provider = None
        deadline = ProviderDeadline(GEOCODING_BUDGET_SECONDS)
        for provider in providers:
            deadline.check(MapsDependencyError)
            if provider != providers[0]:
                record("provider.fallback", "used")
            try:
                photon = provider == GEOCODER_PRIMARY_PHOTON
                client = get_photon_client(deadline=deadline) if photon else get_nominatim_client(deadline=deadline)
                try:
                    search = client.autocomplete_places if photon else client.search_places
                    constrained = bool(request.get("category") or request.get("viewport") or request.get("radius_meters"))
                    options = {"query": request["query"], "limit": min(40, max(20, request["limit"] * 3)) if constrained else min(20, request["limit"] * 2),
                               "latitude": request.get("latitude"), "longitude": request.get("longitude"),
                               "country_code": request.get("country_code"), "language": request.get("language")}
                    if request.get("address_parts"):
                        options["address_parts"] = request["address_parts"]
                    if request.get("discovery"):
                        center = center_for(request)
                        options.update(center or {})
                        if photon:
                            options["query"] = None
                            options["include_categories"] = PHOTON_DISCOVERY[request["category"]]
                    raw = []
                    for bounds in provider_boxes(request):
                        deadline.check(MapsDependencyError)
                        candidate_options = dict(options)
                        if bounds is not None:
                            candidate_options["bounds"] = bounds
                        raw.extend(search(**candidate_options))
                finally:
                    client.close()
                deadline.check(MapsDependencyError)
                places = [p for record in raw if (p := normalize_place(record, photon=photon))]
                if raw and not places:
                    record("provider.fallback", "invalid")
                    failed = True
                    continue
                items = ranked_places(places, request)
                deadline.check(MapsDependencyError)
                if items:
                    return items, provider, failed or provider != providers[0]
                record("provider.fallback", "empty")
                empty_provider = provider
            except (PhotonClientError, NominatimClientError):
                failed = True
                record("provider.fallback", "failure")
                maps_log("maps.provider.fallback", provider=provider, outcome="failure")
        deadline.check(MapsDependencyError)
        if empty_provider is not None:
            return [], empty_provider, failed or empty_provider != providers[0]
        raise MapsDependencyError("The geocoding service is temporarily unavailable.")
