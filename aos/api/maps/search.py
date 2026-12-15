"""Public place-search implementation."""

from __future__ import annotations

from aos.services.maps.rate_limits import ip_rate_limit
from aos.api.shared.responses import ok
from aos.services.maps.api import run_maps_api
from aos.services.maps.observability import observe_api
from aos.services.maps.service import MapsService
from aos.services.maps.validation import validate_search_request

from .constants import SEARCH_PLACES_LIMIT_PER_MINUTE_PER_IP


@observe_api("search")
def search_places_impl(**kwargs):
    def operation():
        limited = ip_rate_limit(
            "search", limit=SEARCH_PLACES_LIMIT_PER_MINUTE_PER_IP,
            message="Too many place-search requests. Please try again shortly.",
        )
        if limited:
            return limited
        request = validate_search_request(kwargs)
        return ok("Places fetched successfully.", data=MapsService().search(request))

    return run_maps_api(
        operation,
        fallback="Failed to fetch places.",
        log_title="AOS Search Places Failed",
        transactional=False,
    )
