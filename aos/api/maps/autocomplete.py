"""Public place autocomplete implementation."""

from __future__ import annotations

from aos.services.maps.rate_limits import ip_rate_limit
from aos.api.shared.responses import ok
from aos.services.maps.api import run_maps_api
from aos.services.maps.observability import observe_api
from aos.services.maps.service import MapsService
from aos.services.maps.validation import validate_autocomplete_request

from .constants import AUTOCOMPLETE_PLACES_LIMIT_PER_MINUTE_PER_IP


@observe_api("autocomplete")
def autocomplete_places_impl(**kwargs):
    def operation():
        limited = ip_rate_limit(
            "autocomplete", limit=AUTOCOMPLETE_PLACES_LIMIT_PER_MINUTE_PER_IP,
            message="Too many autocomplete requests. Please try again shortly.",
        )
        if limited:
            return limited
        request = validate_autocomplete_request(kwargs)
        return ok("Place suggestions fetched successfully.", data=MapsService().autocomplete(request))

    return run_maps_api(
        operation,
        fallback="Failed to fetch place suggestions.",
        log_title="AOS Autocomplete Places Failed",
        transactional=False,
    )
