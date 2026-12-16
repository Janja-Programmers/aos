"""
Internal Valhalla client.

Valhalla is an internal routing service. Public API endpoints should use this
client instead of exposing Valhalla directly to Flutter clients.
"""

from __future__ import annotations

from typing import Any

import frappe
import requests

from aos.services.maps.internal_url import (
    InvalidInternalMapsURL,
    build_internal_maps_url,
    normalize_internal_maps_url,
)
from aos.services.maps.observability import maps_log
from aos.services.maps.provider_http import MAX_ROUTING_BYTES, ProviderDeadline, ProviderSession, read_json, request_json
from aos.services.maps.routing import build_provider_request, provider_route_not_found

from ..constants import (
    DEFAULT_VALHALLA_BASE_URL,
    MAP_SERVICE_CONNECT_TIMEOUT_SECONDS,
    VALHALLA_BASE_URL_CONFIG_KEY,
    VALHALLA_REQUEST_TIMEOUT_SECONDS,
)


class ValhallaClientError(Exception):
    """Raised when the internal Valhalla service cannot satisfy a request."""


class ValhallaClient:
    """HTTP client for the internal Valhalla routing service."""

    def __init__(
        self,
        *,
        base_url: str | None = None,
    ):
        configured_url = (
            base_url
            or frappe.conf.get(
                VALHALLA_BASE_URL_CONFIG_KEY
            )
            or DEFAULT_VALHALLA_BASE_URL
        )

        self.base_url = _normalize_base_url(
            configured_url
        )

        self._session = ProviderSession()

        self._session.headers.update(
            {
                "Accept": "application/json",
                "Content-Type": "application/json",
                "User-Agent": "AOS-Maps/1.0",
            }
        )

    def get_route(self, *, request: dict) -> dict:
        """Translate a validated AOS route request to Valhalla."""
        result = self._post_json(endpoint="/route", payload=build_provider_request(request), operation="route calculation")
        if not isinstance(result, dict) or result.get("error") or not isinstance(result.get("trip"), dict):
            raise ValhallaClientError("The routing service returned an invalid route response.")
        return result

    def analyze(self, *, request: dict) -> Any:
        from aos.services.maps.advanced import provider_analysis_request
        endpoint, payload = provider_analysis_request(request)
        return self._post_json(endpoint=endpoint, payload=payload, operation="geographic analysis")

    def status(self) -> dict:
        """Fetch the internal Valhalla status response."""

        response_data = self._get_json(
            endpoint="/status",
            operation="status check",
        )

        if not isinstance(
            response_data,
            dict,
        ):
            raise ValhallaClientError(
                "Valhalla returned an invalid status response."
            )

        return response_data

    def close(self):
        """Close the underlying HTTP session."""

        self._session.close()

    def _post_json(self, *, endpoint: str, payload: dict[str, Any], operation: str) -> Any:
        return self._request_json("POST", endpoint=endpoint, operation=operation, payload=payload)

    def _get_json(self, *, endpoint: str, operation: str) -> Any:
        return self._request_json("GET", endpoint=endpoint, operation=operation)

    def _request_json(self, method: str, *, endpoint: str, operation: str, payload: dict | None = None) -> Any:
        url = _build_url(base_url=self.base_url, endpoint=endpoint)
        return request_json(
            lambda timeout: self._session.request(
                method, url, json=payload, allow_redirects=False, stream=True, timeout=timeout,
            ),
            lambda response, deadline: self._decode_response(response=response, operation=operation, deadline=deadline),
            error_type=ValhallaClientError, connect_seconds=MAP_SERVICE_CONNECT_TIMEOUT_SECONDS,
            read_seconds=VALHALLA_REQUEST_TIMEOUT_SECONDS, provider="valhalla",
        )

    def _decode_response(self, *, response: requests.Response, operation: str, deadline: ProviderDeadline) -> Any:
        if response.status_code != 200:
            self._log_service_error(operation=operation, status_code=response.status_code)
            # Only known no-path errors need a body; never drain redirects or
            # large upstream error pages. Bound even the diagnostic payload.
            if response.status_code == 400 and operation == "route calculation":
                payload = read_json(response, ValhallaClientError, deadline=deadline, max_bytes=64 * 1024)
                missing = provider_route_not_found(response.status_code, payload)
                if missing is not None:
                    raise missing
            raise ValhallaClientError("The routing service rejected the request.")
        return read_json(response, ValhallaClientError, deadline=deadline, max_bytes=2 * 1024 * 1024 if operation == "geographic analysis" else MAX_ROUTING_BYTES)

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
        maps_log("maps.provider.error", provider="valhalla", operation=operation, outcome="failure", status=status_code)


def get_valhalla_client() -> ValhallaClient:
    """Return a configured Valhalla client instance."""

    return ValhallaClient()


def _normalize_base_url(value: Any) -> str:
    try:
        return normalize_internal_maps_url(value, service="Valhalla")
    except InvalidInternalMapsURL as exc:
        raise ValhallaClientError(str(exc)) from exc


def _build_url(*, base_url: str, endpoint: str) -> str:
    try:
        return build_internal_maps_url(base_url, endpoint)
    except InvalidInternalMapsURL as exc:
        raise ValhallaClientError(str(exc)) from exc
