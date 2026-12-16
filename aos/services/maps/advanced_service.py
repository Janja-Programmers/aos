"""Stateless authenticated graph-analysis orchestration."""
from .advanced import serialize_analysis
from .errors import MapsDependencyError
from .providers import advanced_mapping_enabled, motorcycle_routing_enabled, routing_revision
from aos.api.maps.clients.valhalla_client import get_valhalla_client


def analyze(request):
    if not advanced_mapping_enabled():
        raise MapsDependencyError("Advanced mapping services are disabled.")
    if request["travel_mode"] == "motorcycle" and not motorcycle_routing_enabled():
        raise MapsDependencyError("Motorcycle routing is not enabled.", code="MAP_TRAVEL_MODE_UNAVAILABLE")
    revision = routing_revision()
    client = get_valhalla_client()
    try:
        raw = client.analyze(request=request)
    finally:
        client.close()
    if revision != routing_revision():
        raise MapsDependencyError("Routing data changed. Try again.")
    return serialize_analysis(raw, request)
