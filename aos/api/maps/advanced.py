"""Authenticated geographic analysis endpoint."""
from aos.api.shared.auth import require_login
from aos.api.shared.responses import ok
from aos.services.maps.advanced import validate_analysis_request
from aos.services.maps.advanced_service import analyze
from aos.services.maps.api import run_maps_api
from aos.services.maps.observability import observe_api
from .constants import GET_ROUTE_LIMIT_PER_MINUTE_PER_USER, GET_ROUTE_LIMIT_PER_MINUTE_PER_IP
from .route import _route_rate_limit


@observe_api("analysis")
def analyze_routes_impl(**kwargs):
    user, error = require_login()
    if error:
        return error

    def operation():
        limited = _route_rate_limit(user=user, operation="analysis", user_limit=6, ip_limit=24,
                                    message="Too many geographic analysis requests. Please try again shortly.")
        if limited:
            return limited
        request = validate_analysis_request(kwargs)
        limited = _route_rate_limit(user=user, operation="calculate_route", user_limit=GET_ROUTE_LIMIT_PER_MINUTE_PER_USER,
                                    ip_limit=GET_ROUTE_LIMIT_PER_MINUTE_PER_IP, message="Too many route requests. Please try again shortly.")
        if limited:
            return limited
        return ok("Geographic analysis fetched successfully.", data=analyze(request))

    return run_maps_api(operation, fallback="Geographic analysis failed.", log_title="AOS Geographic Analysis Failed", transactional=False)
