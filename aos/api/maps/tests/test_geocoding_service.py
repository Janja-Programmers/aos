from __future__ import annotations

import unittest
from contextlib import ExitStack
from unittest.mock import Mock, patch

from aos.services.maps import service
from aos.services.maps.configuration import map_configuration
from aos.services.maps.errors import MapsDependencyError, MapsNotFoundError, MapsValidationError
from aos.services.maps.provider_http import MAX_GEOCODER_BYTES, read_json
from aos.services.maps.validation import validate_search_request, validate_reverse_geocode_request
from aos.api.maps.clients.photon_client import PhotonClient, PhotonClientError
from aos.api.maps.clients.nominatim_client import NominatimClient
from aos.api.maps.tests.test_serialization import photon, nominatim


class TestGeocodingService(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.photon = Mock()
        self.nominatim = Mock()
        self.photon.autocomplete_places.return_value = [photon()]
        self.photon.reverse_geocode.return_value = [photon()]
        self.nominatim.search_places.return_value = [nominatim()]
        self.nominatim.reverse_geocode.return_value = nominatim()
        self.providers = stack.enter_context(patch.object(service, "geocoder_order", return_value=["photon", "nominatim"]))
        stack.enter_context(patch.object(service, "geocoder_revision", return_value="fixture"))
        stack.enter_context(patch.object(service, "get_photon_client", return_value=self.photon))
        stack.enter_context(patch.object(service, "get_nominatim_client", return_value=self.nominatim))
        self.cache_get = stack.enter_context(patch.object(service, "get_cached_json", return_value=None))
        self.cache_set = stack.enter_context(patch.object(service, "set_cached_json"))
        stack.enter_context(patch.object(service, "maps_log"))

    def search(self, **extra):
        return service.MapsService().search(validate_search_request({"q": "Tokyo", **extra}))

    def test_search_bias_and_limit(self):
        self.assertEqual(self.search(latitude=35, longitude=139, limit=1)["count"], 1)
        self.assertEqual(self.photon.autocomplete_places.call_args.kwargs["latitude"], 35)
        self.assertEqual(self.photon.autocomplete_places.call_args.kwargs["limit"], 2)
        self.cache_set.assert_called_once()
        self.photon.close.assert_called_once()
        self.nominatim.search_places.assert_not_called()

    def test_direct_coordinate_lookup_does_not_need_provider(self):
        result = self.search(q="-1.2921, 36.8219")
        self.assertEqual(result["items"][0]["category"], "coordinates")
        self.photon.autocomplete_places.assert_not_called()
        self.cache_get.assert_not_called()
        self.cache_set.assert_not_called()
        with self.assertRaises(MapsValidationError):
            self.search(q="1, 2", country_code="JP")

    def test_empty_primary_fallback_not_cached(self):
        self.photon.autocomplete_places.return_value = []
        self.assertEqual(self.search()["count"], 1)
        self.nominatim.search_places.assert_called_once()
        self.cache_set.assert_not_called()

    def test_malformed_primary_fallback_not_cached(self):
        self.photon.autocomplete_places.return_value = [None]
        self.assertEqual(self.search()["count"], 1)
        self.cache_set.assert_not_called()

    def test_all_empty_vs_all_invalid(self):
        self.photon.autocomplete_places.return_value = []
        self.nominatim.search_places.return_value = []
        self.assertEqual(self.search()["items"], [])
        self.photon.autocomplete_places.return_value = [None]
        self.nominatim.search_places.return_value = [{}]
        with self.assertRaises(MapsDependencyError):
            self.search()

    def test_reverse_requested_pin_distinct(self):
        request = validate_reverse_geocode_request({"latitude": 35, "longitude": 139})
        result = service.MapsService().reverse(request)
        self.assertEqual(result["coordinates"], {"latitude": 35, "longitude": 139})
        self.assertNotEqual(result["coordinates"], result["place"]["coordinates"])
        self.cache_set.assert_called_once()

    def test_reverse_empty_and_failure(self):
        self.photon.reverse_geocode.return_value = []
        self.nominatim.reverse_geocode.return_value = None
        with self.assertRaises(MapsNotFoundError):
            service.MapsService().resolve_location(latitude=1, longitude=2)
        self.photon.reverse_geocode.side_effect = PhotonClientError("raw secret")
        with self.assertRaises(MapsDependencyError) as error:
            service.MapsService().resolve_location(latitude=1, longitude=2)
        self.assertNotIn("secret", str(error.exception))

    def test_provider_revision_changes_cache_identity(self):
        self.search()
        first = self.cache_get.call_args.args[0]
        with patch.object(service, "geocoder_revision", return_value="changed"):
            self.search()
        self.assertNotEqual(first, self.cache_get.call_args.args[0])


class TestProviderHTTP(unittest.TestCase):
    def test_size_bound_and_invalid_json(self):
        response = Mock()
        for chunks in ([b"x" * (MAX_GEOCODER_BYTES + 1)], [b"{"], [b"[" * 2000]):
            response.iter_content.return_value = iter(chunks)
            with self.assertRaises(PhotonClientError):
                read_json(response, PhotonClientError)
        response.iter_content.return_value = iter([b'{"features":', b'[]}'])
        self.assertEqual(read_json(response, PhotonClientError), {"features": []})

    def test_nominatim_viewbox_is_soft(self):
        client = NominatimClient(base_url="http://127.0.0.1:8081")
        try:
            with patch.object(client, "_get_json", return_value=[]) as get:
                client.search_places(query="Tokyo", limit=3, latitude=0, longitude=179.99, country_code="JP")
                params = get.call_args.kwargs["params"]
                self.assertIn("viewbox", params)
                self.assertNotIn("bounded", params)
                self.assertEqual(params["countrycodes"], "jp")
        finally:
            client.close()

    def test_photon_streaming_closes_response(self):
        client = PhotonClient(base_url="http://127.0.0.1:2322")
        response = Mock(status_code=200)
        response.iter_content.return_value = iter([b'{"features":[]}'])
        # MagicMock provides context-manager methods.
        from unittest.mock import MagicMock
        context = MagicMock()
        context.__enter__.return_value = response
        try:
            with patch.object(client._session, "get", return_value=context) as get:
                self.assertEqual(client._get_json(endpoint="/api", params={}, operation="place search"), {"features": []})
                self.assertTrue(get.call_args.kwargs["stream"])
                self.assertFalse(get.call_args.kwargs["allow_redirects"])
                context.__exit__.assert_called_once()
        finally:
            client.close()


class TestMapConfiguration(unittest.TestCase):
    def test_configuration_is_not_health_claim(self):
        with patch("aos.services.maps.configuration.frappe") as frappe, \
                patch("aos.services.maps.configuration.geocoder_order", return_value=["photon"]), \
                patch("aos.services.maps.configuration.routing_enabled", return_value=True), \
                patch("aos.services.maps.configuration.motorcycle_routing_enabled", return_value=False):
            frappe.conf = {"maps_public_base_url": "https://maps.example.com/basemap"}
            result = map_configuration()
            self.assertEqual(result["asset_release_pointer_url"], "https://maps.example.com/basemap/current.json")
            self.assertEqual(result["availability_basis"], "configuration_not_health")
            self.assertNotIn("motorcycle", result["routing"]["travel_modes"])
            for url in ("http://maps.example.com/basemap", "https://maps.example.com/basemap?token=x", "https://maps.example.com/other"):
                frappe.conf = {"maps_public_base_url": url}
                with self.assertRaises(MapsDependencyError):
                    map_configuration()
