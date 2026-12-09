"""
Internal Valhalla client.

Valhalla is an internal routing service. Public API endpoints should use this
client instead of exposing Valhalla directly to Flutter clients.
"""

from __future__ import annotations

import json
from typing import Any

import frappe
import requests

from aos.services.maps.internal_url import (
    InvalidInternalMapsURL,
    build_internal_maps_url,
    normalize_internal_maps_url,
)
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

        self._session = requests.Session()
        # Geographic requests must not leave the private network via environment proxies.
        self._session.trust_env = False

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
        try:
            with self._session.request(
                method, url, json=payload, allow_redirects=False, stream=True,
                timeout=(MAP_SERVICE_CONNECT_TIMEOUT_SECONDS, VALHALLA_REQUEST_TIMEOUT_SECONDS),
            ) as response:
                return self._decode_response(response=response, operation=operation)
        except requests.ConnectTimeout as ex:
            raise ValhallaClientError("The routing service could not be reached.") from ex
        except requests.ReadTimeout as ex:
            raise ValhallaClientError("The routing service took too long to respond.") from ex
        except requests.RequestException as ex:
            raise ValhallaClientError("The routing service is unavailable.") from ex

    def _decode_response(self, *, response: requests.Response, operation: str) -> Any:
        # Bound decoded HTTP bytes, including compressed responses. Alternative
        # routes can be large, but must not exhaust an application worker.
        body = bytearray()
        for chunk in response.iter_content(chunk_size=64 * 1024):
            if len(body) + len(chunk) > 16 * 1024 * 1024:
                raise ValhallaClientError("The routing service response exceeded its size limit.")
            body.extend(chunk)
        try:
            payload = json.loads(body)
        except (ValueError, UnicodeError, RecursionError) as ex:
            self._log_service_error(operation=operation, status_code=response.status_code)
            raise ValhallaClientError("The routing service returned an invalid response.") from ex
        if response.status_code != 200:
            self._log_service_error(operation=operation, status_code=response.status_code)
            if operation == "route calculation":
                missing = provider_route_not_found(response.status_code, payload)
                if missing is not None:
                    raise missing
            raise ValhallaClientError("The routing service rejected the request.")
        return payload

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
        frappe.log_error(
            message=(
                f"Operation: {operation}\n"
                f"Status code: {status_code}"
            ),
            title="AOS Valhalla Service Error",
        )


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
