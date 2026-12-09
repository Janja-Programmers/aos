"""Cross-boundary source acceptance regressions (no provider runtime required)."""
import unittest
from unittest.mock import Mock, patch

from aos.api.maps.clients.nominatim_client import NominatimClient
from aos.api.maps.clients.photon_client import PhotonClient
from aos.api.maps.clients.valhalla_client import ValhallaClient
from aos.api.maps.tests.test_routing import request, trip
from aos.services.maps import service
from aos.services.maps.errors import MapsValidationError
from aos.services.maps.internal_url import InvalidInternalMapsURL, normalize_internal_maps_url
from aos.services.maps.public_url import normalize_public_base
from aos.services.maps.validation import validate_route_request


class AcceptanceTests(unittest.TestCase):
    def test_public_url_canonical_and_strict(self):
        self.assertEqual(normalize_public_base('https://MAPS.example:443/basemap/'), 'https://maps.example/basemap')
        for value in ('http://maps.example/basemap', 'https://maps.example:8443/basemap', 'https://maps.example/basemap?',
                      'https://maps.example/basemap#', 'https://maps.example/basemap//', 'https://maps.example\\evil/basemap',
                      'https://maps..example/basemap', 'https://maps.example:/basemap'):
            with self.subTest(value=value), self.assertRaises(ValueError):
                normalize_public_base(value)

    def test_private_provider_rejects_ambiguous_or_link_local_addresses(self):
        for value in ('http://169.254.169.254', 'http://0.0.0.0', 'http://0x7f000001', 'http://2130706433',
                      'http://photon:99999', 'http://photon:abc', 'http://[::1', 'http://photon\\evil', 'http://224.0.0.1'):
            with self.subTest(value=value), self.assertRaises(InvalidInternalMapsURL):
                normalize_internal_maps_url(value, service='Maps')

    def test_private_clients_ignore_environment_proxies(self):
        for cls in (PhotonClient, NominatimClient, ValhallaClient):
            client = cls(base_url='http://127.0.0.1:8000')
            try:
                self.assertFalse(client._session.trust_env)
            finally:
                client.close()

    def test_route_cache_includes_graph_revision(self):
        client = Mock()
        client.get_route.return_value = {'trip': trip()}
        with patch.object(service, 'routing_enabled', return_value=True), \
                patch.object(service, 'routing_revision', side_effect=['graph-1', 'graph-2']), \
                patch.object(service, 'get_cached_json', return_value=None) as cached, \
                patch.object(service, 'set_cached_json') as store, \
                patch.object(service, 'get_valhalla_client', return_value=client), \
                patch.object(service, 'maps_log'):
            self.assertEqual(service.MapsService().route(request())['routes'][0]['distance_meters'], 1250)
            service.MapsService().route(request())
            self.assertNotEqual(cached.call_args_list[0].args[0], cached.call_args_list[1].args[0])
            self.assertEqual(store.call_count, 2)
            self.assertEqual(client.close.call_count, 2)

    def test_nested_json_is_a_validation_failure(self):
        for field in ('locations', 'preferences'):
            payload = {'locations': [{'latitude': 1, 'longitude': 2}, {'latitude': 2, 'longitude': 3}]}
            payload[field] = '[' * 2000 + ']' * 2000
            # Preferences are rejected by their size limit, locations by JSON parsing.
            with self.assertRaises(MapsValidationError):
                validate_route_request(payload)
