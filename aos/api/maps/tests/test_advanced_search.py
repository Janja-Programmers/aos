"""Phase 4: canonical advanced geographic search, provider adaptation and cache policy."""
from __future__ import annotations

import unittest
from contextlib import ExitStack
from unittest.mock import Mock, patch

from aos.api.maps.clients.nominatim_client import NominatimClient
from aos.api.maps.clients.photon_client import PhotonClient
from aos.api.maps.tests.test_serialization import photon
from aos.services.maps import service
from aos.services.maps.cache_contracts import valid_cached_places
from aos.services.maps.errors import MapsValidationError
from aos.services.maps.geocoding import normalize_place, ranked_places
from aos.services.maps.search_policy import PHOTON_DISCOVERY, provider_boxes, search_tokens
from aos.services.maps.validation import validate_autocomplete_request, validate_search_request


def cafe(name, osm_id, lat=0, lon=0, **props):
    return photon(name, osm_id=osm_id, lat=lat, lon=lon, osm_key="amenity", osm_value="cafe", **props)


def places(*records):
    return [normalize_place(item, photon=True) for item in records]


class TestAdvancedSearchPolicy(unittest.TestCase):
    def test_valid_discovery_and_address(self):
        req = validate_search_request({"category": "FOOD", "latitude": 0, "longitude": 0, "radius_meters": "5000"})
        self.assertTrue(req["discovery"])
        self.assertEqual(req["category"], "food")
        self.assertEqual(req["radius_meters"], 5000)
        address = validate_autocomplete_request({"address": '{"street":" Main Road ","house_number":"12","locality":"Tokyo"}'})
        self.assertEqual(address["query"], "12 Main Road, Tokyo")
        self.assertEqual(address["address_parts"]["street"], "Main Road")
        self.assertEqual(address["limit"], 5)

    def test_invalid_search_fields(self):
        for payload in (
            {"category": "food"},
            {"category": "address", "latitude": 0, "longitude": 0, "radius_meters": 100},
            {"q": "Tokyo", "radius_meters": 100},
            {"q": "Tokyo", "category": "unknown"},
            {"q": "Tokyo", "latitude": 0, "longitude": 0, "radius_meters": 50001},
            {"q": "Tokyo", "latitude": 0, "longitude": 0, "radius_meters": True},
            {"q": "Tokyo", "viewport": {"west": 0, "south": 0, "east": 31, "north": 2}},
            {"q": "Tokyo", "viewport": '{"west":0,"west":1,"east":2,"south":0,"north":2}'},
            {"q": "Tokyo", "address": {"street": "Main Road"}},
            {"address": {"house_number": "12"}},
            {"address": {"street": True}},
            {"address": {"unknown": "Tokyo"}},
            {"q": "0, 1", "category": "food"},
            {"q": "0, 1", "latitude": 0, "longitude": 1, "radius_meters": 500},
            {"q": "Tokyo", "latitude": 10**400, "longitude": 0},
        ):
            with self.subTest(payload=payload), self.assertRaises(MapsValidationError):
                validate_search_request(payload)

    def test_radius_strict_filter_nearest_and_cache(self):
        req = validate_search_request({"category": "food", "latitude": 0, "longitude": 0, "radius_meters": 1000})
        far, near, wrong, outside = places(cafe("Far", 1, lon=.008), cafe("Near", 2, lon=.001),
                                          photon("Shop", osm_id=3, lat=0, lon=.001, osm_key="shop", osm_value="bakery"),
                                          cafe("Outside", 4, lat=.008, lon=.008))
        actual = ranked_places([far, wrong, outside, near, near], req)
        self.assertEqual([p["id"] for p in actual], ["osm:node:2", "osm:node:1"])
        self.assertTrue(valid_cached_places(actual, limit=10, country_code=None, request=req))
        for wrong_item in (wrong, outside):
            self.assertFalse(valid_cached_places([wrong_item], limit=10, country_code=None, request=req))

    def test_antimeridian_and_pole_bounds(self):
        req = validate_search_request({"category": "food", "viewport": {"west": 179, "south": -1, "east": -179, "north": 1}})
        self.assertEqual(provider_boxes(req), [
            {"west": 179, "south": -1, "east": 180, "north": 1},
            {"west": -180, "south": -1, "east": -179, "north": 1},
        ])
        records = places(cafe("East", 1, lon=179.5), cafe("West", 2, lon=-179.9), cafe("Outside", 3, lon=0))
        self.assertEqual([p["id"] for p in ranked_places(records, req)], ["osm:node:2", "osm:node:1"])
        radius = validate_search_request({"category": "food", "latitude": 0, "longitude": 179.99, "radius_meters": 5000})
        self.assertEqual(len(provider_boxes(radius)), 2)
        pole = validate_search_request({"q": "Station", "latitude": 89.99, "longitude": 5, "radius_meters": 5000})
        self.assertEqual(provider_boxes(pole)[0]["west"], -180)
        self.assertEqual(provider_boxes(pole)[0]["north"], 90)

    def test_accent_and_address_ranking_preserve_display(self):
        records = places(cafe("Other Café", 1, street="Café Central"), cafe("Café Central", 2))
        req = validate_search_request({"q": "Cafe Central"})
        self.assertEqual(ranked_places(records, req)[0]["name"], "Café Central")
        self.assertEqual(search_tokens("Café Central"), ("cafe", "central"))
        self.assertNotEqual(search_tokens("किताब"), search_tokens("कतब"))
        records = places(cafe("First", 1, street="Main Road", housenumber="22"),
                         cafe("Second", 2, street="Main Road", housenumber="12"))
        req = validate_search_request({"address": {"street": "Main Road", "house_number": "12"}})
        self.assertEqual(ranked_places(records, req)[0]["id"], "osm:node:2")


class TestAdvancedProviderAdapters(unittest.TestCase):
    def test_photon_native_discovery_and_structured(self):
        client = PhotonClient(base_url="http://127.0.0.1:2322")
        self.addCleanup(client.close)
        bounds = {"west": 1, "south": 2, "east": 3, "north": 4}
        with patch.object(client, "_get_json", return_value={"features": []}) as get:
            client.autocomplete_places(query=None, limit=20, bounds=bounds, include_categories=PHOTON_DISCOVERY["food"])
            params = get.call_args.kwargs["params"]
            self.assertNotIn("q", params)
            self.assertEqual(params["bbox"], "1,2,3,4")
            self.assertIn("osm.amenity.cafe", params["include"])
            client.autocomplete_places(query="12 Main Road, Tokyo", limit=5,
                                       address_parts={"house_number": "12", "street": "Main Road", "locality": "Tokyo"})
            self.assertEqual(get.call_args.kwargs["endpoint"], "/structured")
            self.assertEqual(get.call_args.kwargs["params"], {"limit": 5, "housenumber": "12", "street": "Main Road", "city": "Tokyo"})

    def test_nominatim_bounded_and_structured(self):
        client = NominatimClient(base_url="http://127.0.0.1:8081")
        self.addCleanup(client.close)
        with patch.object(client, "_get_json", return_value=[]) as get:
            client.search_places(query="12 Main Road, Tokyo", limit=5,
                                 address_parts={"house_number": "12", "street": "Main Road", "locality": "Tokyo"},
                                 bounds={"west": 1, "south": 2, "east": 3, "north": 4})
            params = get.call_args.kwargs["params"]
            self.assertNotIn("q", params)
            self.assertEqual(params["street"], "12 Main Road")
            self.assertEqual(params["city"], "Tokyo")
            self.assertEqual(params["viewbox"], "1,4,3,2")
            self.assertEqual(params["bounded"], 1)


class TestAdvancedSearchService(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.photon = Mock()
        self.nominatim = Mock()
        stack.enter_context(patch.object(service, "geocoder_order", return_value=["photon", "nominatim"]))
        stack.enter_context(patch.object(service, "geocoder_revision", return_value="phase4-fixture"))
        stack.enter_context(patch.object(service, "get_photon_client", return_value=self.photon))
        stack.enter_context(patch.object(service, "get_nominatim_client", return_value=self.nominatim))
        self.get = stack.enter_context(patch.object(service, "get_cached_json", return_value=None))
        self.store = stack.enter_context(patch.object(service, "set_cached_json"))
        stack.enter_context(patch.object(service, "maps_log"))

    def test_wrapped_discovery_merge_deduplication_and_bounds(self):
        east, west = cafe("East", 1, lon=179.9), cafe("West", 2, lon=-179.95)
        self.photon.autocomplete_places.side_effect = [[east, west], [west, cafe("Outside", 3, lon=0)]]
        req = validate_search_request({"category": "food", "viewport": {"west": 179, "south": -1, "east": -179, "north": 1}})
        result = service.MapsService().search(req)
        self.assertEqual([p["id"] for p in result["items"]], ["osm:node:2", "osm:node:1"])
        self.assertEqual(self.photon.autocomplete_places.call_count, 2)
        for call in self.photon.autocomplete_places.call_args_list:
            self.assertIsNone(call.kwargs["query"])
            self.assertEqual(call.kwargs["include_categories"], PHOTON_DISCOVERY["food"])
            self.assertLessEqual(call.kwargs["limit"], 40)
        self.photon.close.assert_called_once()
        self.nominatim.search_places.assert_not_called()
        self.store.assert_called_once()

    def test_invalid_cached_filter_result_refetched_and_cache_identity(self):
        req = validate_search_request({"category": "food", "latitude": 0, "longitude": 0, "radius_meters": 1000})
        self.get.return_value = places(cafe("Outside", 1, lon=2))
        self.photon.autocomplete_places.return_value = [cafe("Inside", 2, lon=.001)]
        actual = service.MapsService().search(req)
        self.assertFalse(actual["cached"])
        self.assertEqual(actual["items"][0]["id"], "osm:node:2")
        original = self.get.call_args.args[0]
        self.get.return_value = None
        service.MapsService().search(validate_search_request({"category": "food", "latitude": 0, "longitude": 0, "radius_meters": 2000}))
        self.assertNotEqual(original, self.get.call_args.args[0])

    def test_discovery_fallback_uses_bounded_representative_query(self):
        self.photon.autocomplete_places.return_value = []
        self.nominatim.search_places.return_value = [{
            "osm_type": "node", "osm_id": 4, "lat": "0", "lon": "0.001",
            "name": "Local Restaurant", "display_name": "Local Restaurant, Japan",
            "category": "amenity", "type": "restaurant", "address": {"country_code": "jp"},
        }]
        req = validate_search_request({"category": "food", "latitude": 0, "longitude": 0, "radius_meters": 1000})
        result = service.MapsService().search(req)
        self.assertEqual(result["count"], 1)
        self.assertEqual(self.nominatim.search_places.call_args.kwargs["query"], "restaurant")
        self.assertIn("bounds", self.nominatim.search_places.call_args.kwargs)
        self.store.assert_not_called()
