"""Authenticated Maps routing implementations."""

from __future__ import annotations

from aos.api.shared.auth import require_login
from aos.services.maps.rate_limits import ip_rate_limit, user_rate_limit
from aos.api.shared.responses import ok
from aos.services.maps.api import run_maps_api
from aos.services.maps.observability import observe_api
from aos.services.maps.service import MapsService
from aos.services.maps.validation import validate_route_request

from .constants import (
    GET_ROUTE_LIMIT_PER_MINUTE_PER_IP,
    GET_ROUTE_LIMIT_PER_MINUTE_PER_USER,
)


@observe_api("route")
def calculate_route_impl(**kwargs):
    user, error = require_login()
    if error:
        return error

    def operation():
        limited = _route_rate_limit(
            user=user,
            operation="calculate_route",
            user_limit=GET_ROUTE_LIMIT_PER_MINUTE_PER_USER,
            ip_limit=GET_ROUTE_LIMIT_PER_MINUTE_PER_IP,
            message="Too many route requests. Please try again shortly.",
        )
        if limited:
            return limited
        request = validate_route_request(kwargs)
        return ok("Route fetched successfully.", data=MapsService().route(request))

    return run_maps_api(
        operation,
        fallback="Failed to calculate route.",
        log_title="AOS Get Route Failed",
        transactional=False,
    )


def _route_rate_limit(*, user: str, operation: str, user_limit: int, ip_limit: int, message: str):
    limited = user_rate_limit(
        operation, user=user,
        limit=user_limit,
        message=message,
    )
    if limited:
        return limited
    return ip_rate_limit(
        operation,
        limit=ip_limit,
        message=message,
    )
