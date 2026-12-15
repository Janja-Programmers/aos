"""Public Maps configuration discovery."""
from aos.services.maps.rate_limits import ip_rate_limit
from aos.api.shared.responses import ok
from aos.services.maps.api import run_maps_api
from aos.services.maps.observability import observe_api
from aos.services.maps.configuration import map_configuration
from aos.services.maps.errors import MapsValidationError


@observe_api("config")
def get_map_config_impl(**kwargs):
    def operation():
        limited = ip_rate_limit(
            "config", limit=60,
            message="Too many Maps configuration requests.",
        )
        if limited:
            return limited
        if kwargs:
            raise MapsValidationError("Maps configuration does not accept parameters.")
        return ok("Maps configuration fetched successfully.", data=map_configuration())

    return run_maps_api(operation, fallback="Failed to fetch Maps configuration.",
                        log_title="AOS Maps Configuration Failed", transactional=False)
