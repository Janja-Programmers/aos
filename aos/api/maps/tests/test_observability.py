"""Maps telemetry is bounded, best effort and independent of response data."""
import json
import unittest
import uuid
from unittest.mock import MagicMock, Mock, patch

import requests

from aos.api.maps import route, search
from aos.api.maps.clients.photon_client import PhotonClient, PhotonClientError
from aos.api.maps.tests.test_serialization import photon
from aos.services.maps import cache, observability as obs, provider_http, rate_limits, service
from aos.services.maps.errors import MapsDependencyError
from aos.services.maps.geocoding import normalize_place
from aos.services.maps.validation import validate_search_request
from aos.utils import metrics


class TestMapsObservability(unittest.TestCase):
    def test_log_drops_arbitrary_metadata_and_clamps_count(self):
        private = "private address 1.23456 user@example.invalid"
        with patch.object(obs.frappe, "logger") as logger:
            obs.maps_log("maps.search", operation=private, provider=private, outcome=private,
                         status=private, count=10**30, cached=private)
            logger.assert_called_once_with("aos.maps", allow_site=True, with_more_info=False)
            output = logger.return_value.info.call_args.args[0]
            self.assertNotIn(private, output)
            self.assertEqual(json.loads(output), {"event": "maps.search", "operation": None,
                "provider": None, "outcome": "failure", "count": 5000, "cached": None, "status": None})
            obs.maps_log(private)
            logger.return_value.info.assert_called_once()

    def test_known_log_fields_retained_and_logger_failure_ignored(self):
        with patch.object(obs.frappe, "logger") as logger:
            obs.maps_log("maps.provider.error", operation="status check", provider="photon", status=503)
            payload = json.loads(logger.return_value.info.call_args.args[0])
            self.assertEqual((payload["operation"], payload["provider"], payload["status"]), ("status check", "photon", 503))
            logger.side_effect = RuntimeError("secret")
            obs.maps_log("maps.route")

    def test_bounded_fields_and_latency_boundaries(self):
        with patch.object(metrics, "_redis_increment") as increment:
            obs.record("api.search", "success", elapsed=0.01)
            obs.record("api.search", "success", elapsed=0.01001)
            obs.record("provider.valhalla", "deadline", elapsed=21)
            obs.record("cache.route", "hit")
            for event, outcome, duration in (("secret", "success", 1), ("api.route", "secret", 1),
                    ("api.search", "success", float("nan")), ("api.search", "success", -1),
                    ("api.search", "success", None), ("cache.route", "hit", 1)):
                obs.record(event, outcome, elapsed=duration)
        self.assertEqual([c.args[1] for c in increment.call_args_list], ["api.search|success|le_10ms",
            "api.search|success|le_50ms", "provider.valhalla|deadline|gt_20s", "cache.route|hit|none"])

    def test_exporter_revalidates_labels_and_counter_values(self):
        raw = {"api.search|success|le_50ms": 3.0, "cache.route|hit|none": 2.0,
               "api.search|private|le_50ms": 10.0, "secret|success|none": 2.0,
               "cache.reverse|miss|le_50ms": 1.0, "api.route|failure|le_1s": float("nan"),
               "cache.route|miss|none": -1.0, "cache.route|invalid|none": 1.5}
        lines = []
        with patch.object(metrics, "_redis_cache"), patch.object(metrics, "_read_metric_hash", return_value=raw):
            metrics._safe_maps_metrics(lines)
        samples = [line for line in lines if not line.startswith("#")]
        self.assertEqual(samples, ['aos_maps_latency_band_total{band="le_50ms",event="api.search",outcome="success"} 3',
                                   'aos_maps_events_total{event="cache.route",outcome="hit"} 2'])

    def test_unavailable_telemetry_does_not_change_result(self):
        with patch.object(metrics, "_redis_increment", side_effect=RuntimeError("private")):
            @obs.observe_api("search")
            def example(**kwargs):
                return {"ok": True, "data": kwargs}
            self.assertEqual(example(q="private"), {"ok": True, "data": {"q": "private"}})
        lines = []
        with patch.object(metrics, "_redis_cache", side_effect=RuntimeError("private")):
            metrics._safe_maps_metrics(lines)
        self.assertTrue(all(line.startswith("#") for line in lines))

    def test_api_rejection_includes_auth_and_preserves_response(self):
        denied = {"ok": False, "error": "UNAUTHORIZED", "message": "private"}
        with patch.object(route, "require_login", return_value=(None, denied)), patch.object(obs, "record") as record:
            self.assertIs(route.calculate_route_impl(), denied)
        self.assertEqual(record.call_args.args, ("api.route", "rejected"))
        self.assertGreaterEqual(record.call_args.kwargs["elapsed"], 0)

    def test_api_exception_is_observed_without_exception_text(self):
        @obs.observe_api("search")
        def example():
            raise RuntimeError("private")
        with patch.object(obs, "record") as record, self.assertRaises(RuntimeError):
            example()
        self.assertEqual(record.call_args.args, ("api.search", "failure"))

    def test_cache_transport_distinguishes_miss_invalid_decoded_unavailable(self):
        redis = Mock()
        redis.get_value.side_effect = [None, b"broken", "[]", RuntimeError("private")]
        with patch.object(cache.frappe, "cache", return_value=redis), patch.object(cache, "record") as record:
            for expected in (None, None, [], None):
                self.assertEqual(cache.get_cached_json("private-key", expected_type=list), expected)
        self.assertEqual([c.args for c in record.call_args_list], [("cache.transport", x) for x in ("miss", "invalid", "decoded", "unavailable")])

    def test_canonical_cache_admission(self):
        request = validate_search_request({"q": "Tokyo"})
        place = normalize_place(photon(), photon=True)
        with patch.object(service, "geocoder_order", return_value=["photon"]), \
             patch.object(service, "geocoder_revision", return_value="fixture"), \
             patch.object(service, "get_cached_json", side_effect=[[place], [{"bad": True}], None]), \
             patch.object(service.MapsService, "_places_with_fallback", return_value=([], "photon", False)), \
             patch.object(service, "set_cached_json"), patch.object(service, "record") as record:
            for _ in range(3):
                service.MapsService().search(request)
            service.MapsService().search(validate_search_request({"q": "1, 2"}))
        self.assertEqual([c.args for c in record.call_args_list], [("cache.search", x) for x in ("hit", "invalid", "miss", "bypass")])

    def test_provider_retry_and_success_observed_once(self):
        client = PhotonClient(base_url="http://127.0.0.1:2322")
        self.addCleanup(client.close)
        response = MagicMock(status_code=200, headers={})
        response.__enter__.return_value = response
        response.iter_content.return_value = [b'{"features":[]}']
        with patch.object(client._session, "get", side_effect=[requests.ConnectTimeout("private"), response]), \
             patch.object(provider_http.time, "sleep"), patch.object(provider_http, "record") as record:
            self.assertEqual(client.autocomplete_places(query="private", limit=1), [])
        self.assertEqual([c.args for c in record.call_args_list], [("provider.photon", "success"), ("provider.photon.retry", "started")])

    def test_provider_timeout_and_deadline_classification(self):
        def timeout(_):
            raise requests.ReadTimeout("private")
        with patch.object(provider_http, "record") as record:
            with self.assertRaises(PhotonClientError):
                provider_http.request_json(timeout, Mock(), error_type=PhotonClientError,
                    connect_seconds=2, read_seconds=6, provider="photon")
            with self.assertRaises(PhotonClientError):
                provider_http.request_json(timeout, Mock(), error_type=PhotonClientError,
                    connect_seconds=2, read_seconds=6, provider="photon", parent_deadline=provider_http.ProviderDeadline(0))
        self.assertEqual([c.args for c in record.call_args_list], [("provider.photon", "timeout"), ("provider.photon", "deadline")])

    def test_admission_failure_and_rejection_are_bounded(self):
        with patch.object(rate_limits, "client_bucket", return_value="private"), \
             patch.object(rate_limits, "rate_limit", side_effect=[{"ok": False}, RuntimeError("secret")]), \
             patch.object(rate_limits, "record") as record:
            rate_limits.ip_rate_limit("search", limit=90, message="limited")
            with self.assertRaises(MapsDependencyError):
                rate_limits.ip_rate_limit("search", limit=90, message="limited")
        self.assertEqual([c.args for c in record.call_args_list], [("admission.search", "rejected"), ("admission.search", "unavailable")])

    def test_deferred_writes_are_bounded_and_flush_after_operation(self):
        with patch.object(metrics, "_redis_increment") as increment:
            @obs.observe_api("search")
            def example():
                for _ in range(40):
                    obs.record("cache.search", "hit")
                increment.assert_not_called()
                return {"ok": True}
            self.assertEqual(example(), {"ok": True})
            self.assertEqual(increment.call_count, 32)
        self.assertIsNone(obs._PENDING.get())

    def test_nested_buffers_flush_once_and_on_exception(self):
        with patch.object(metrics, "_redis_increment") as increment:
            @obs.defer_telemetry
            def inner():
                obs.record("cache.route", "hit")
                increment.assert_not_called()
                raise RuntimeError("private")
            @obs.defer_telemetry
            def outer():
                inner()
            with self.assertRaises(RuntimeError):
                outer()
            increment.assert_called_once()
        self.assertIsNone(obs._PENDING.get())

    def test_flush_stops_on_first_failed_metric_write(self):
        with patch.object(metrics, "_redis_increment", return_value=False) as increment:
            @obs.observe_api("search")
            def example():
                obs.record("cache.search", "miss")
                obs.record("cache.write", "stored")
                return {"ok": True}
            self.assertEqual(example(), {"ok": True})
            increment.assert_called_once()
        self.assertIsNone(obs._PENDING.get())


class TestMapsRedisTelemetry(unittest.TestCase):
    def test_metric_round_trip_with_actual_redis(self):
        if not getattr(obs.frappe.local, "site", None):
            self.skipTest("Requires an initialized Frappe test site and Redis")
        redis = obs.frappe.cache()
        key = metrics._REDIS_KEYS["maps_events"] + ":test:" + uuid.uuid4().hex
        self.addCleanup(redis.execute_command, "DEL", key)
        with patch.dict(metrics._REDIS_KEYS, {"maps_events": key}):
            obs.record("cache.search", "hit")
            obs.record("cache.search", "hit")
            obs.record("api.search", "success", elapsed=0.05)
            lines = []
            metrics._safe_maps_metrics(lines)
        self.assertIn('aos_maps_events_total{event="cache.search",outcome="hit"} 2', lines)
        self.assertIn('aos_maps_latency_band_total{band="le_50ms",event="api.search",outcome="success"} 1', lines)
