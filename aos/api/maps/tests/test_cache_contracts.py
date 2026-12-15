"""Regression tests for bounded cache transport and canonical place admission."""
from __future__ import annotations

import copy
import unittest
from unittest.mock import Mock, patch

from aos.api.maps.tests.test_serialization import photon
from aos.services.maps import cache, service
from aos.services.maps.cache_contracts import valid_cached_place, valid_cached_places
from aos.services.maps.geocoding import normalize_place
from aos.services.maps.validation import validate_reverse_geocode_request, validate_search_request


class CacheTransportTests(unittest.TestCase):
    def setUp(self):
        self.redis = Mock()
        patcher = patch.object(cache.frappe, "cache", return_value=self.redis)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_json_round_trip(self):
        for raw in ('{"a":1}', b'{"a":1}'):
            self.redis.get_value.return_value = raw
            self.assertEqual(cache.get_cached_json("k", expected_type=dict), {"a": 1})
        self.redis.get_value.return_value = '[]'
        self.assertEqual(cache.get_cached_json("k", expected_type=list), [])

    def test_rejects_invalid_transport(self):
        for raw in ({"a": 1}, [], b'\xff', '{"a":NaN}', '{"a":Infinity}', '{"a":1e999}',
                    '{"a":1,"a":2}', '{"a":{"x":0,"x":1}}', '[' * 2000 + ']' * 2000,
                    '"' + 'x' * cache._MAX_CACHE_VALUE_BYTES + '"', '{"x":"' + 'é' * cache._MAX_CACHE_VALUE_BYTES + '"}',
                    '{"a":', '[]', '\ud800'):
            with self.subTest(kind=type(raw).__name__, size=len(raw)):
                self.redis.get_value.return_value = raw
                self.assertIsNone(cache.get_cached_json("k", expected_type=dict))

    def test_dependency_errors_are_misses(self):
        self.redis.get_value.side_effect = RuntimeError("unavailable")
        self.assertIsNone(cache.get_cached_json("k", expected_type=dict))
        self.redis.set_value.side_effect = RuntimeError("unavailable")
        cache.set_cached_json("k", {"a": 1}, ttl_seconds=60)

    def test_writer_refuses_non_json_and_non_finite_values(self):
        for payload in ({"a": object()}, {"a": float('inf')}, {"a": 'é' * cache._MAX_CACHE_VALUE_BYTES}):
            cache.set_cached_json("k", payload, ttl_seconds=60)
        self.redis.set_value.assert_not_called()
        cache.set_cached_json("k", {"a": 1}, ttl_seconds=60)
        self.redis.set_value.assert_called_once_with("k", '{"a":1}', expires_in_sec=60)

    def test_namespace_and_key_privacy(self):
        key = cache.maps_cache_key("search", {"query": "private place", "latitude": 1.234567})
        self.assertTrue(key.startswith("aos:maps:v4:search:"))
        self.assertNotIn("private place", key)
        self.assertNotIn("1.234567", key)


class PlaceCacheTests(unittest.TestCase):
    def setUp(self):
        self.place = normalize_place(photon(extent=[170, 10, -170, -10]), photon=True)

    def test_accepts_normalized_place_and_empty_results(self):
        self.assertTrue(valid_cached_place(self.place))
        self.assertTrue(valid_cached_places([self.place], limit=1, country_code="JP"))
        self.assertTrue(valid_cached_places([], limit=1, country_code="JP"))

    def test_rejects_invalid_nested_fields(self):
        for field, value in (("id", "osm:node:0"), ("category", []), ("name", ""),
                             ("coordinates", {"latitude": True, "longitude": 1}),
                             ("coordinates", {"latitude": 91, "longitude": 1}),
                             ("coordinates", {"latitude": float('nan'), "longitude": 1}),
                             ("address", {"formatted": "Tokyo"}),
                             ("bounding_box", {**self.place["bounding_box"], "crosses_antimeridian": False})):
            with self.subTest(field=field, value=value):
                self.assertFalse(valid_cached_place({**self.place, field: value}))
        self.assertFalse(valid_cached_place({**self.place, "private": "unexpected"}))
        bad = copy.deepcopy(self.place)
        bad["address"]["country_code"] = "jp"
        self.assertFalse(valid_cached_place(bad))

    def test_request_bounds_and_duplicate_ids(self):
        self.assertFalse(valid_cached_places([self.place], limit=1, country_code="KE"))
        self.assertFalse(valid_cached_places([self.place, self.place], limit=2, country_code="JP"))
        self.assertFalse(valid_cached_places([self.place, self.place], limit=1, country_code=None))

    def test_search_invalid_cache_recovers_through_provider(self):
        request = validate_search_request({"q": "Tokyo", "country_code": "JP"})
        with patch.object(service, "geocoder_order", return_value=["photon"]), \
                patch.object(service, "geocoder_revision", return_value="fixture"), \
                patch.object(service, "get_cached_json", return_value=[{"name": "broken"}]), \
                patch.object(service, "set_cached_json") as store, \
                patch.object(service.MapsService, "_places_with_fallback", return_value=([self.place], "photon", False)) as provider, \
                patch.object(service, "maps_log"):
            result = service.MapsService().search(request)
            self.assertEqual(result, {"items": [self.place], "count": 1, "cached": False})
            provider.assert_called_once()
            store.assert_called_once()

    def test_reverse_invalid_cache_recovers_through_provider(self):
        request = validate_reverse_geocode_request({"latitude": 1, "longitude": 2})
        with patch.object(service, "geocoder_order", return_value=["photon"]), \
                patch.object(service, "geocoder_revision", return_value="fixture"), \
                patch.object(service, "get_cached_json", return_value={"name": "broken"}), \
                patch.object(service, "set_cached_json"), \
                patch.object(service.MapsService, "_resolve", return_value=(self.place, False)) as provider:
            result = service.MapsService().reverse(request)
            self.assertFalse(result["cached"])
            self.assertEqual(result["place"], self.place)
            self.assertEqual(result["coordinates"], {"latitude": 1, "longitude": 2})
            provider.assert_called_once()

    def test_valid_hits_do_not_call_provider(self):
        with patch.object(service, "geocoder_order", return_value=["photon"]), \
                patch.object(service, "geocoder_revision", return_value="fixture"), \
                patch.object(service, "get_cached_json", side_effect=[[self.place], self.place]), \
                patch.object(service.MapsService, "_places_with_fallback") as search, \
                patch.object(service.MapsService, "_resolve") as reverse:
            self.assertTrue(service.MapsService().search(validate_search_request({"q": "Tokyo"}))["cached"])
            self.assertTrue(service.MapsService().reverse(validate_reverse_geocode_request({"latitude": 1, "longitude": 2}))["cached"])
            search.assert_not_called()
            reverse.assert_not_called()
