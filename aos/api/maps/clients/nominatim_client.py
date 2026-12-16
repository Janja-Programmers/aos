"""
Internal Nominatim client.

Nominatim is an internal infrastructure service. Public API endpoints should
use this client instead of exposing Nominatim directly to Flutter clients.
"""

from __future__ import annotations

from typing import Any

import frappe

from aos.services.maps.observability import maps_log
from aos.services.maps.provider_http import ProviderDeadline, ProviderSession, read_json, request_json
from aos.services.maps.internal_url import (
    InvalidInternalMapsURL,
    build_internal_maps_url,
    normalize_internal_maps_url,
)

from ..constants import (
    DEFAULT_NOMINATIM_BASE_URL,
    MAP_SERVICE_CONNECT_TIMEOUT_SECONDS,
    NOMINATIM_BASE_URL_CONFIG_KEY,
    NOMINATIM_REQUEST_TIMEOUT_SECONDS,
    REVERSE_GEOCODE_ADDRESS_DETAILS,
    REVERSE_GEOCODE_DEFAULT_ZOOM,
    SEARCH_ADDRESS_DETAILS,
)


class NominatimClientError(Exception):
    """Raised when the internal Nominatim service cannot satisfy a request."""


class NominatimClient:
    """HTTP client for the internal Nominatim service."""

    def __init__(
        self,
        *,
        base_url: str | None = None,
        deadline: ProviderDeadline | None = None,
    ):
        configured_url = (
            base_url
            or frappe.conf.get(
                NOMINATIM_BASE_URL_CONFIG_KEY
            )
            or DEFAULT_NOMINATIM_BASE_URL
        )

        self.base_url = _normalize_base_url(
            configured_url
        )

        self._deadline = deadline
        self._session = ProviderSession()

        self._session.headers.update(
            {
                "Accept": "application/json",
                "User-Agent": "AOS-Maps/1.0",
            }
        )

    def search_places(
        self,
        *,
        query: str,
        limit: int,
        latitude: float | None = None,
        longitude: float | None = None,
        country_code: str | None = None,
        language: str | None = None,
        bounds: dict | None = None,
        address_parts: dict | None = None,
    ) -> list[dict]:
        """
        Search for places globally, with an optional explicit country filter.

        Returns raw Nominatim result dictionaries. Public response
        normalization is handled by the Maps service.
        """

        params: dict[str, Any] = {
            "q": query,
            "format": "jsonv2",
            "addressdetails": (
                1
                if SEARCH_ADDRESS_DETAILS
                else 0
            ),
            "limit": limit,
        }

        if address_parts:
            params.pop("q")
            street = " ".join(address_parts[k] for k in ("house_number", "street") if k in address_parts)
            if street:
                params["street"] = street
            for source, target in (("locality", "city"), ("region", "state"), ("postcode", "postalcode"), ("country", "country")):
                if source in address_parts:
                    params[target] = address_parts[source]

        # Soft bias; avoid wrapping viewboxes at the antimeridian.
        if bounds is not None:
            params["viewbox"] = ",".join(str(bounds[k]) for k in ("west", "north", "east", "south"))
            params["bounded"] = 1
        elif latitude is not None and longitude is not None:
            west, east = max(-180, longitude - 0.25), min(180, longitude + 0.25)
            south, north = max(-90, latitude - 0.25), min(90, latitude + 0.25)
            params["viewbox"] = f"{west},{north},{east},{south}"

        normalized_country = _normalize_optional_string(country_code)
        if normalized_country:
            params["countrycodes"] = normalized_country.lower()

        normalized_language = _normalize_optional_string(language)
        if normalized_language:
            params["accept-language"] = normalized_language

        response_data = self._get_json(
            endpoint="/search",
            params=params,
            operation="place search",
        )

        if not isinstance(
            response_data,
            list,
        ):
            raise NominatimClientError(
                "Nominatim returned an invalid search response."
            )

        if len(response_data) > 100:
            raise NominatimClientError("Nominatim returned too many results.")
        return response_data

    def reverse_geocode(
        self,
        *,
        latitude: float,
        longitude: float,
        language: str | None = None,
    ) -> dict | None:
        """
        Resolve coordinates into an address.

        Returns the raw Nominatim response dictionary. Public response
        normalization is handled by the Maps service.
        """

        params: dict[str, Any] = {
            "lat": latitude,
            "lon": longitude,
            "format": "jsonv2",
            "addressdetails": (
                1
                if REVERSE_GEOCODE_ADDRESS_DETAILS
                else 0
            ),
            "zoom": REVERSE_GEOCODE_DEFAULT_ZOOM,
        }

        normalized_language = _normalize_optional_string(
            language
        )

        if normalized_language:
            params["accept-language"] = normalized_language

        response_data = self._get_json(
            endpoint="/reverse",
            params=params,
            operation="reverse geocoding",
        )

        if response_data is None:
            return None
        if not isinstance(response_data, dict) or not response_data:
            raise NominatimClientError("Nominatim returned an invalid reverse-geocoding response.")

        error_message = response_data.get(
            "error"
        )

        if error_message:
            raise NominatimClientError(
                "The geocoding service returned an invalid response."
            )

        return response_data

    def status(self) -> dict:
        """Fetch the internal Nominatim status response."""

        response_data = self._get_json(
            endpoint="/status",
            params={
                "format": "json",
            },
            operation="status check",
        )

        if not isinstance(
            response_data,
            dict,
        ):
            raise NominatimClientError(
                "Nominatim returned an invalid status response."
            )

        return response_data

    def close(self):
        """Close the underlying HTTP session."""

        self._session.close()

    def _get_json(
        self,
        *,
        endpoint: str,
        params: dict[str, Any],
        operation: str,
    ) -> Any:
        """Perform a GET request and decode its JSON response."""

        url = _build_url(
            base_url=self.base_url,
            endpoint=endpoint,
        )

        def decode(response, deadline):
            # Nominatim documents 404 for reverse requests without coverage.
            if response.status_code == 404 and endpoint == "/reverse":
                return None
            if response.status_code != 200:
                self._log_service_error(operation=operation, status_code=response.status_code)
                raise NominatimClientError("The geocoding service rejected the request.")
            return read_json(response, NominatimClientError, deadline=deadline)

        return request_json(
            lambda timeout: self._session.get(url, params=params, allow_redirects=False, stream=True, timeout=timeout),
            decode, error_type=NominatimClientError, connect_seconds=MAP_SERVICE_CONNECT_TIMEOUT_SECONDS,
            read_seconds=NOMINATIM_REQUEST_TIMEOUT_SECONDS, parent_deadline=self._deadline, provider="nominatim",
        )

    def _log_service_error(
        self,
        *,
        operation: str,
        status_code: int,
    ):
        """
        Log internal service failures without exposing the service URL
        to public API consumers.
        """

        # Provider payloads may contain addresses/coordinates; never log them.
        maps_log("maps.provider.error", provider="nominatim", operation=operation, outcome="failure", status=status_code)


def get_nominatim_client(*, deadline: ProviderDeadline | None = None) -> NominatimClient:
    """Return a configured Nominatim client instance."""

    return NominatimClient(deadline=deadline)


def _normalize_base_url(value: Any) -> str:
    try:
        return normalize_internal_maps_url(value, service="Nominatim")
    except InvalidInternalMapsURL as exc:
        raise NominatimClientError(str(exc)) from exc


def _build_url(*, base_url: str, endpoint: str) -> str:
    try:
        return build_internal_maps_url(base_url, endpoint)
    except InvalidInternalMapsURL as exc:
        raise NominatimClientError(str(exc)) from exc


def _normalize_optional_string(
    value: Any,
) -> str | None:
    """Trim optional text and normalize empty values to None."""

    if value is None:
        return None

    normalized = str(
        value
    ).strip()

    return normalized or None
