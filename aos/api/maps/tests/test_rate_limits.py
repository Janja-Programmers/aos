"""Maps admission, identity and dependency failure regressions."""
from __future__ import annotations

import hashlib
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

import frappe
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import ResponseError

from aos.api.maps import autocomplete, config, reverse, route, search
from aos.api.shared import rate_limit as shared
from aos.services.maps import rate_limits
from aos.services.maps.errors import MapsDependencyError


class TestMapsRateLimits(unittest.TestCase):
    def setUp(self):
        self.request = SimpleNamespace(remote_addr="198.51.100.10", headers={})
        self.local = SimpleNamespace(request=self.request, request_ip="203.0.113.99", response={})
        self.conf = {}
        for name, value in (("local", self.local), ("conf", self.conf)):
            context = patch.object(frappe, name, value)
            context.start()
            self.addCleanup(context.stop)

    def trust(self, *cidrs):
        self.conf["maps_trusted_proxy_cidrs"] = list(cidrs)

    def test_untrusted_peer_ignores_all_forwarded_identity(self):
        self.request.headers.update({"X-Real-IP": "203.0.113.8", "X-Forwarded-For": "203.0.113.9"})
        self.assertEqual(rate_limits.client_bucket(), "198.51.100.10")
        self.trust("127.0.0.1/32")
        self.assertEqual(rate_limits.client_bucket(), "198.51.100.10")

    def test_trusted_peer_uses_only_overwritten_real_ip(self):
        self.request.remote_addr = "127.0.0.1"
        self.trust("127.0.0.1/32")
        self.request.headers.update({"X-Real-IP": "198.51.100.20", "X-Forwarded-For": "203.0.113.9"})
        self.assertEqual(rate_limits.client_bucket(), "198.51.100.20")

    def test_trusted_peer_missing_or_invalid_header_fails_closed(self):
        self.request.remote_addr = "127.0.0.1"
        self.trust("127.0.0.1/32")
        for value in (None, "198.51.100.20, 203.0.113.9", "example.com", "fe80::1%eth0", "1.2.3.4:80", "x" * 65):
            with self.subTest(value=value):
                self.request.headers.clear()
                if value is not None:
                    self.request.headers["X-Real-IP"] = value
                with self.assertRaises(MapsDependencyError):
                    rate_limits.client_bucket()

    def test_invalid_proxy_configuration_fails_closed(self):
        for value in (None, "127.0.0.1/32", ["0.0.0.0/0"], ["::/0"], ["10.0.0.1/24"], ["127.0.0.1"], [1], ["::ffff:127.0.0.1/128"], ["127.0.0.1/32"] * 33):
            with self.subTest(value=value):
                self.conf["maps_trusted_proxy_cidrs"] = value
                with self.assertRaises(MapsDependencyError):
                    rate_limits.client_bucket()

    def test_ipv4_mapped_and_ipv6_normalization(self):
        for value, expected in (("::ffff:198.51.100.10", "198.51.100.10"), ("2001:db8:1:2::123", "2001:db8:1:2::/64"), ("2001:0db8:0001:0002:ffff::1", "2001:db8:1:2::/64"), ("2001:db8:1:3::1", "2001:db8:1:3::/64")):
            with self.subTest(value=value):
                self.request.remote_addr = value
                self.assertEqual(rate_limits.client_bucket(), expected)

    def test_mapped_proxy_peer_matches_ipv4_allowlist(self):
        self.request.remote_addr = "::ffff:127.0.0.1"
        self.trust("127.0.0.1/32")
        self.request.headers["X-Real-IP"] = "::ffff:198.51.100.30"
        self.assertEqual(rate_limits.client_bucket(), "198.51.100.30")

    def test_invalid_peer_shares_unknown_bucket_and_ignores_headers(self):
        self.request.headers["X-Real-IP"] = "198.51.100.30"
        for value in (None, "", "garbage", "fe80::1%eth0"):
            self.request.remote_addr = value
            self.assertEqual(rate_limits.client_bucket(), "unknown")
        self.local.request = None
        self.assertEqual(rate_limits.client_bucket(), "unknown")

    def test_keys_are_hashed_and_operation_dimension_separated(self):
        with patch.object(rate_limits, "rate_limit", return_value=None) as limiter:
            rate_limits.ip_rate_limit("search", limit=90, message="limited")
            rate_limits.ip_rate_limit("reverse", limit=120, message="limited")
            rate_limits.user_rate_limit("search", user="user@example.invalid", limit=60, message="limited")
        keys = [call.kwargs["key"] for call in limiter.call_args_list]
        self.assertEqual(len(set(keys)), 3)
        self.assertEqual(keys[0], "aos:maps:rl:v2:search:ip:" + hashlib.sha256(b"198.51.100.10").hexdigest())
        self.assertNotIn("user@example.invalid", keys[2])
        self.assertNotIn("198.51.100.10", keys[0])
        self.assertEqual([call.kwargs["ttl_seconds"] for call in limiter.call_args_list], [60, 60, 60])

    def test_shared_counter_uses_site_key_and_exact_limit_boundary(self):
        cache = Mock()
        cache.make_key.return_value = b"site|counter"
        cache.eval.side_effect = [90, 91]
        with patch.object(frappe, "cache", return_value=cache), patch("aos.utils.metrics.record_rate_limit_rejection"):
            self.assertIsNone(rate_limits.ip_rate_limit("search", limit=90, message="limited"))
            response = rate_limits.ip_rate_limit("search", limit=90, message="limited")
        self.assertEqual(response["error"], "RATE_LIMIT")
        self.assertEqual(self.local.response["http_status_code"], 429)
        self.assertEqual(cache.eval.call_args.args, (shared._WINDOW_SCRIPT, 1, b"site|counter", 60))

    def test_redis_failures_become_safe_dependency_errors(self):
        for error in (RedisConnectionError("private endpoint"), ResponseError("private key"), OSError("private host"), RuntimeError("private runtime"), ValueError("private value")):
            with self.subTest(error=type(error)), patch.object(rate_limits, "rate_limit", side_effect=error):
                with self.assertRaises(MapsDependencyError) as caught:
                    rate_limits.ip_rate_limit("search", limit=90, message="limited")
                self.assertTrue(caught.exception.__suppress_context__)
                self.assertNotIn("private", str(caught.exception))

    def test_all_public_endpoints_fail_closed_before_service(self):
        endpoints = ((autocomplete, autocomplete.autocomplete_places_impl, "MapsService"), (search, search.search_places_impl, "MapsService"), (reverse, reverse.reverse_geocode_impl, "MapsService"), (config, config.get_map_config_impl, "map_configuration"))
        for module, endpoint, target in endpoints:
            with self.subTest(module=module.__name__), patch.object(rate_limits, "rate_limit", side_effect=RedisConnectionError("private")), patch.object(module, target) as work:
                response = endpoint()
                self.assertEqual(response["error"], "MAP_SERVICE_ERROR")
                self.assertEqual(self.local.response["http_status_code"], 503)
                work.assert_not_called()

    def test_public_rate_rejection_precedes_validation_and_service(self):
        with patch.object(shared, "cache_incr", return_value=181), patch("aos.utils.metrics.record_rate_limit_rejection"), patch.object(autocomplete, "validate_autocomplete_request") as validate, patch.object(autocomplete, "MapsService") as service:
            response = autocomplete.autocomplete_places_impl()
        self.assertEqual(response["error"], "RATE_LIMIT")
        self.assertEqual(self.local.response["http_status_code"], 429)
        validate.assert_not_called()
        service.assert_not_called()

    def test_authenticated_route_enforces_both_dimensions(self):
        with patch.object(route, "require_login", return_value=("user@example.invalid", None)), patch.object(rate_limits, "rate_limit", side_effect=[None, RedisConnectionError("private")]) as limiter, patch.object(route, "MapsService") as service:
            response = route.calculate_route_impl()
        self.assertEqual(response["error"], "MAP_SERVICE_ERROR")
        self.assertEqual(self.local.response["http_status_code"], 503)
        self.assertEqual([c.kwargs["limit"] for c in limiter.call_args_list], [60, 240])
        service.assert_not_called()

    def test_route_user_rejection_short_circuits_ip_and_provider(self):
        denied = {"ok": False, "error": "RATE_LIMIT"}
        with patch.object(route, "require_login", return_value=("user@example.invalid", None)), patch.object(rate_limits, "rate_limit", return_value=denied) as limiter, patch.object(route, "MapsService") as service:
            self.assertEqual(route.calculate_route_impl(), denied)
        limiter.assert_called_once()
        service.assert_not_called()

    def test_guest_route_does_not_touch_redis(self):
        denied = {"ok": False, "error": "UNAUTHORIZED"}
        with patch.object(route, "require_login", return_value=(None, denied)), patch.object(rate_limits, "rate_limit") as limiter:
            self.assertEqual(route.calculate_route_impl(), denied)
        limiter.assert_not_called()

    def test_route_ip_rejection_short_circuits_provider(self):
        denied = {"ok": False, "error": "RATE_LIMIT"}
        with patch.object(route, "require_login", return_value=("user@example.invalid", None)), patch.object(rate_limits, "rate_limit", side_effect=[None, denied]) as limiter, patch.object(route, "MapsService") as service:
            self.assertEqual(route.calculate_route_impl(), denied)
        self.assertEqual(limiter.call_count, 2)
        service.assert_not_called()

    def test_configuration_admission_preserves_success_contract(self):
        with patch.object(rate_limits, "rate_limit", return_value=None) as limiter, patch.object(config, "map_configuration", return_value={"schema_version": 1}) as work:
            response = config.get_map_config_impl()
        self.assertEqual(response["data"], {"schema_version": 1})
        self.assertTrue(response["ok"])
        self.assertEqual(self.local.response["http_status_code"], 200)
        self.assertEqual(limiter.call_args.kwargs["limit"], 60)
        work.assert_called_once_with()

    def test_search_admission_preserves_validation(self):
        with patch.object(rate_limits, "rate_limit", return_value=None) as limiter, patch.object(search, "MapsService") as service:
            response = search.search_places_impl(q="x")
        self.assertEqual(response["error"], "INVALID_SEARCH_QUERY")
        self.assertEqual(self.local.response["http_status_code"], 422)
        self.assertEqual(limiter.call_args.kwargs["limit"], 90)
        service.assert_not_called()
