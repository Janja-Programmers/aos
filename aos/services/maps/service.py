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
from .observability import maps_log
from .provider_http import GEOCODING_BUDGET_SECONDS, ProviderDeadline
from .providers import geocoder_order, geocoder_revision, motorcycle_routing_enabled, routing_enabled, routing_revision
from .routing import serialize_routes, valid_cached_routes


class MapsService:
    def autocomplete(self, request: dict[str, Any]) -> dict[str, Any]:
        return self._search(request, autocomplete=True)

    def search(self, request: dict[str, Any]) -> dict[str, Any]:
        return self._search(request, autocomplete=False)

    def _search(self, request: dict, *, autocomplete: bool) -> dict:
        if request["coordinate_query"] is not None:
            return {"items": [coordinate_place(request["coordinate_query"])], "count": 1, "cached": False}
        operation = "autocomplete" if autocomplete else "search"
        providers = geocoder_order()
        key = maps_cache_key(operation, {"request": request, "providers": providers, "revision": geocoder_revision()})
        cached = get_cached_json(key, expected_type=list)
        if valid_cached_places(cached, limit=request["limit"], country_code=request.get("country_code")):
            return {"items": cached, "count": len(cached), "cached": True}
        items, provider, degraded = self._places_with_fallback(request, providers=providers)
        if not degraded:
            ttl = AUTOCOMPLETE_CACHE_TTL_SECONDS if autocomplete else SEARCH_CACHE_TTL_SECONDS
            set_cached_json(key, items, ttl_seconds=ttl)
        maps_log(f"maps.{operation}", provider=provider, count=len(items), cached=False)
        return {"items": items, "count": len(items), "cached": False}

    def reverse(self, request: dict[str, Any]) -> dict[str, Any]:
        point = {"latitude": request["latitude"], "longitude": request["longitude"]}
        key = maps_cache_key("reverse", {"request": request, "providers": geocoder_order(), "revision": geocoder_revision()})
        cached = get_cached_json(key, expected_type=dict)
        if valid_cached_place(cached):
            return {"coordinates": point, "place": cached, "cached": True}
        place, degraded = self._resolve(**point, language=request.get("language"))
        if not degraded:
            set_cached_json(key, place, ttl_seconds=REVERSE_GEOCODE_CACHE_TTL_SECONDS)
        return {"coordinates": point, "place": place, "cached": False}

    def resolve_location(self, *, latitude: float, longitude: float, language: str = "en") -> dict[str, Any]:
        place, _ = self._resolve(latitude=latitude, longitude=longitude, language=language)
        return place

    def _resolve(self, *, latitude: float, longitude: float, language: str | None) -> tuple[dict, bool]:
        providers = geocoder_order()
        failed = False
        deadline = ProviderDeadline(GEOCODING_BUDGET_SECONDS)
        for provider in providers:
            deadline.check(MapsDependencyError)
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
                    failed = True
                deadline.check(MapsDependencyError)
                if places:
                    return places[0], failed or provider != providers[0]
            except (PhotonClientError, NominatimClientError):
                failed = True
                maps_log("maps.provider.fallback", provider=provider, outcome="failure")
        deadline.check(MapsDependencyError)
        if failed or not providers:
            raise MapsDependencyError("The geocoding service is temporarily unavailable.")
        raise MapsNotFoundError("No usable address was found for this location.")

    def route(self, request: dict[str, Any]) -> dict[str, Any]:
        if not routing_enabled():
            raise MapsDependencyError("The routing service is disabled.")
        if request["travel_mode"] == "motorcycle" and not motorcycle_routing_enabled():
            raise MapsDependencyError("Motorcycle routing is not enabled.", code="MAP_TRAVEL_MODE_UNAVAILABLE")
        key = maps_cache_key("route-v3", {"request": request, "revision": routing_revision()})
        cached = get_cached_json(key, expected_type=dict)
        if valid_cached_routes(cached, request):
            maps_log("maps.route", outcome="cache_hit", cached=True)
            return {**cached, "cached": True}
        client = get_valhalla_client()
        try:
            raw = client.get_route(request=request)
        finally:
            client.close()
        result = serialize_routes(raw, request)
        set_cached_json(key, result, ttl_seconds=ROUTE_CACHE_TTL_SECONDS)
        maps_log("maps.route", provider="valhalla", cached=False)
        return {**result, "cached": False}

    def _places_with_fallback(self, request: dict, *, providers: list[str]) -> tuple[list[dict], str, bool]:
        failed = False
        empty_provider = None
        deadline = ProviderDeadline(GEOCODING_BUDGET_SECONDS)
        for provider in providers:
            deadline.check(MapsDependencyError)
            try:
                photon = provider == GEOCODER_PRIMARY_PHOTON
                client = get_photon_client(deadline=deadline) if photon else get_nominatim_client(deadline=deadline)
                try:
                    search = client.autocomplete_places if photon else client.search_places
                    raw = search(query=request["query"], limit=min(20, request["limit"] * 2),
                                 latitude=request.get("latitude"), longitude=request.get("longitude"),
                                 country_code=request.get("country_code"), language=request.get("language"))
                finally:
                    client.close()
                deadline.check(MapsDependencyError)
                places = [p for record in raw if (p := normalize_place(record, photon=photon))]
                if raw and not places:
                    failed = True
                    continue
                items = ranked_places(places, request)
                deadline.check(MapsDependencyError)
                if items:
                    return items, provider, failed or provider != providers[0]
                empty_provider = provider
            except (PhotonClientError, NominatimClientError):
                failed = True
                maps_log("maps.provider.fallback", provider=provider, outcome="failure")
        deadline.check(MapsDependencyError)
        if empty_provider is not None:
            return [], empty_provider, failed or empty_provider != providers[0]
        raise MapsDependencyError("The geocoding service is temporarily unavailable.")
