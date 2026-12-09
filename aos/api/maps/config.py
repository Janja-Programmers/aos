"""Public Maps configuration discovery."""
from aos.api.shared.rate_limit import rate_limit, request_ip
from aos.api.shared.responses import ok
from aos.services.maps.api import run_maps_api
from aos.services.maps.configuration import map_configuration
from aos.services.maps.errors import MapsValidationError


def get_map_config_impl(**kwargs):
    limited = rate_limit(key=f"aos:maps:config:ip:{request_ip()}", ttl_seconds=60, limit=60,
                         message="Too many Maps configuration requests.")
    if limited:
        return limited

    def operation():
        if kwargs:
            raise MapsValidationError("Maps configuration does not accept parameters.")
        return ok("Maps configuration fetched successfully.", data=map_configuration())

    return run_maps_api(operation, fallback="Failed to fetch Maps configuration.",
                        log_title="AOS Maps Configuration Failed", transactional=False)
