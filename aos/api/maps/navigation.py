"""Authenticated navigation request boundary."""
from __future__ import annotations

from aos.api.shared.auth import require_login
from aos.api.shared.responses import ok
from aos.services.maps.api import run_maps_api
from aos.services.maps.navigation_service import navigate
from aos.services.maps.navigation_validation import validate_navigation_request
from aos.services.maps.observability import observe_api
from .route import _route_rate_limit
from .constants import GET_ROUTE_LIMIT_PER_MINUTE_PER_IP, GET_ROUTE_LIMIT_PER_MINUTE_PER_USER


@observe_api("navigation")
def navigate_route_impl(**kwargs):
    user, error = require_login()
    if error:
        return error

    def operation():
        limited = _route_rate_limit(user=user, operation="navigation", user_limit=60, ip_limit=240,
                                    message="Too many navigation requests. Please try again shortly.")
        if limited:
            return limited
        request = validate_navigation_request(kwargs)
        if request["action"] != "progress":
            limited = _route_rate_limit(user=user, operation="navigation_plan", user_limit=6, ip_limit=24,
                                        message="Too many navigation plan requests. Please try again shortly.")
            if limited:
                return limited
            # Share the existing routing budget, not a second provider allowance.
            limited = _route_rate_limit(user=user, operation="calculate_route",
                                        user_limit=GET_ROUTE_LIMIT_PER_MINUTE_PER_USER,
                                        ip_limit=GET_ROUTE_LIMIT_PER_MINUTE_PER_IP,
                                        message="Too many route requests. Please try again shortly.")
            if limited:
                return limited
        return ok("Navigation result fetched successfully.", data=navigate(user, request))

    return run_maps_api(operation, fallback="Navigation request failed.",
                        log_title="AOS Navigation Failed", transactional=False)
