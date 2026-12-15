"""Deterministic provider deadline, retry, cleanup and fallback regressions."""
from __future__ import annotations

import unittest
from contextlib import ExitStack
from unittest.mock import MagicMock, Mock, patch

import requests

from aos.api.maps.clients.nominatim_client import NominatimClient, NominatimClientError
from aos.api.maps.clients.photon_client import PhotonClient, PhotonClientError
from aos.api.maps.clients.valhalla_client import ValhallaClient, ValhallaClientError
from aos.api.maps.tests.test_serialization import photon
from aos.services.maps import provider_http, service
from aos.services.maps.errors import MapsDependencyError, MapsNotFoundError
from aos.services.maps.validation import validate_search_request


class TestProviderResilience(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.now = 100.0
        stack.enter_context(patch.object(provider_http.time, "monotonic", side_effect=lambda: self.now))
        self.sleep = stack.enter_context(patch.object(provider_http.time, "sleep", side_effect=self.advance))

    def advance(self, seconds):
        self.now += seconds

    def client(self, cls=PhotonClient, **kwargs):
        client = cls(base_url="http://127.0.0.1:2322", **kwargs)
        self.addCleanup(client.close)
        return client

    def response(self, status=200, chunks=None, headers=None):
        response = MagicMock(status_code=status, headers=headers or {})
        response.__enter__.return_value = response
        response.iter_content.return_value = iter([b'{"features":[]}'] if chunks is None else chunks)
        return response

    def search(self, client):
        return client.autocomplete_places(query="Tokyo", limit=2)

    def test_no_adapter_retries_and_no_environment_proxies(self):
        for cls in (PhotonClient, NominatimClient, ValhallaClient):
            with self.subTest(cls=cls):
                client = self.client(cls)
                self.assertFalse(client._session.trust_env)
                self.assertEqual(client._session.get_adapter("http://127.0.0.1").max_retries.total, 0)
                self.assertEqual(client._session.get_adapter("https://127.0.0.1").max_retries.total, 0)

    def test_status_retry_closes_without_reading_and_reduces_budget(self):
        client = self.client()
        rejected, ok = self.response(503), self.response()
        def send(*args, **kwargs):
            self.advance(1)
            return rejected if get.call_count == 1 else ok
        with patch.object(client._session, "get", side_effect=send) as get:
            self.assertEqual(self.search(client), [])
            first, second = [call.kwargs["timeout"] for call in get.call_args_list]
            self.assertAlmostEqual(first.total, 8)
            self.assertAlmostEqual(second.total, 6.8)
            self.assertLessEqual(second.connect_timeout, 2)
            self.sleep.assert_called_once_with(0.2)
        rejected.iter_content.assert_not_called()
        rejected.__exit__.assert_called_once()
        ok.__exit__.assert_called_once()

    def test_connect_timeout_only_one_retry(self):
        client = self.client()
        with patch.object(client._session, "get", side_effect=requests.ConnectTimeout("private url")) as get:
            with self.assertRaises(PhotonClientError) as caught:
                self.search(client)
        self.assertEqual(get.call_count, 2)
        self.assertNotIn("private url", str(caught.exception))
        self.assertTrue(caught.exception.__suppress_context__)

    def test_pre_response_read_timeout_retries(self):
        client = self.client()
        with patch.object(client._session, "get", side_effect=[requests.ReadTimeout(), self.response()]) as get:
            self.assertEqual(self.search(client), [])
        self.assertEqual(get.call_count, 2)

    def test_no_retry_for_rate_limit_retry_after_or_permanent_status(self):
        client = self.client()
        for status, headers in ((429, {}), (503, {"Retry-After": "3600"}), (400, {}), (301, {}), (500, {})):
            with self.subTest(status=status, headers=headers):
                response = self.response(status, headers=headers)
                with patch.object(client._session, "get", return_value=response) as get:
                    with self.assertRaises(PhotonClientError):
                        self.search(client)
                    get.assert_called_once()
                response.iter_content.assert_not_called()
                response.__exit__.assert_called_once()
        self.sleep.assert_not_called()

    def test_no_retry_for_tls_or_other_request_errors(self):
        client = self.client()
        for error in (requests.exceptions.SSLError(), requests.ConnectionError()):
            with self.subTest(error=error), patch.object(client._session, "get", side_effect=error) as get:
                with self.assertRaises(PhotonClientError):
                    self.search(client)
                get.assert_called_once()

    def test_retry_not_started_when_budget_exhausted(self):
        client = self.client()
        def send(*args, **kwargs):
            self.advance(8)
            raise requests.ConnectTimeout()
        with patch.object(client._session, "get", side_effect=send) as get:
            with self.assertRaises(PhotonClientError):
                self.search(client)
        get.assert_called_once()
        self.sleep.assert_not_called()

    def test_parent_budget_limits_attempt_timeouts(self):
        parent = provider_http.ProviderDeadline(3)
        client = self.client(deadline=parent)
        self.advance(2.5)
        with patch.object(client._session, "get", return_value=self.response()) as get:
            self.assertEqual(self.search(client), [])
            timeout = get.call_args.kwargs["timeout"]
            self.assertAlmostEqual(timeout.total, 0.5)
            self.assertAlmostEqual(timeout.connect_timeout, 0.5)
            self.assertAlmostEqual(timeout.read_timeout, 0.5)

    def test_expired_parent_never_sends(self):
        parent = provider_http.ProviderDeadline(1)
        client = self.client(deadline=parent)
        self.advance(1)
        with patch.object(client._session, "get") as get:
            with self.assertRaises(PhotonClientError):
                self.search(client)
            get.assert_not_called()

    def test_late_response_rejected_before_body(self):
        client = self.client()
        response = self.response()
        def send(*args, **kwargs):
            self.advance(8)
            return response
        with patch.object(client._session, "get", side_effect=send):
            with self.assertRaises(PhotonClientError):
                self.search(client)
        response.iter_content.assert_not_called()
        response.__exit__.assert_called_once()

    def test_stream_budget_and_partial_read_not_retried(self):
        client = self.client()
        def late_chunks():
            yield b'{"features":'
            self.advance(8)
            yield b'[]}'
        def failed_chunks():
            yield b'{"features":'
            raise requests.ReadTimeout("private coordinate")
        for chunks in (late_chunks(), failed_chunks()):
            self.now = 100.0
            response = self.response(chunks=chunks)
            with patch.object(client._session, "get", return_value=response) as get:
                with self.assertRaises(PhotonClientError):
                    self.search(client)
                get.assert_called_once()
            response.__exit__.assert_called_once()

    def test_malformed_and_oversized_body_not_retried(self):
        client = self.client()
        for body in (b"{", b"x" * (provider_http.MAX_GEOCODER_BYTES + 1)):
            response = self.response(chunks=[body])
            with patch.object(client._session, "get", return_value=response) as get:
                with self.assertRaises(PhotonClientError):
                    self.search(client)
                get.assert_called_once()
            response.__exit__.assert_called_once()

    def test_parse_finishing_after_deadline_is_rejected(self):
        client = self.client()
        def parse(body):
            self.advance(8)
            return {"features": []}
        with patch.object(provider_http.json, "loads", side_effect=parse), \
                patch.object(client._session, "get", return_value=self.response()):
            with self.assertRaises(PhotonClientError):
                self.search(client)

    def test_requests_redirect_does_not_prepare_next_or_drain_body(self):
        client = self.client()
        response = requests.Response()
        response.status_code = 302
        response.headers["Location"] = "http://127.0.0.1:9999/redirect"
        response.raw = Mock()
        response.raw._original_response = None
        adapter = client._session.get_adapter(client.base_url)
        with patch.object(adapter, "send", return_value=response) as send:
            with self.assertRaises(PhotonClientError):
                self.search(client)
            send.assert_called_once()
        response.raw.stream.assert_not_called()
        response.raw.read.assert_not_called()
        response.raw.close.assert_called_once()
        self.assertIsNone(response.next)

    def test_nominatim_no_retry_and_reverse_404_semantics(self):
        client = self.client(NominatimClient)
        response = self.response(404)
        with patch.object(client._session, "get", return_value=response) as get:
            self.assertIsNone(client.reverse_geocode(latitude=1, longitude=2))
            get.assert_called_once()
        response.iter_content.assert_not_called()
        response.__exit__.assert_called_once()
        with patch.object(client._session, "get", side_effect=requests.ConnectTimeout()) as get:
            with self.assertRaises(NominatimClientError):
                client.status()
            get.assert_called_once()

    def test_valhalla_post_not_replayed_and_not_found_preserved(self):
        client = self.client(ValhallaClient)
        with patch.object(client._session, "request", side_effect=requests.ReadTimeout()) as send:
            with self.assertRaises(ValhallaClientError):
                client._post_json(endpoint="/route", payload={}, operation="route calculation")
            send.assert_called_once()
            self.assertEqual(send.call_args.args[0], "POST")
        response = self.response(400, [b'{"error_code":171,"error":"private"}'])
        with patch.object(client._session, "request", return_value=response) as send:
            with self.assertRaises(MapsNotFoundError) as caught:
                client._post_json(endpoint="/route", payload={}, operation="route calculation")
            self.assertEqual(caught.exception.code, "MAP_ROUTE_NOT_FOUND")
            self.assertNotIn("private", str(caught.exception))
            send.assert_called_once()
        response.__exit__.assert_called_once()

    def test_valhalla_error_body_policy(self):
        client = self.client(ValhallaClient)
        for status in (302, 429, 503):
            response = self.response(status)
            with patch.object(client._session, "request", return_value=response) as send:
                with self.assertRaises(ValhallaClientError):
                    client._post_json(endpoint="/route", payload={}, operation="route calculation")
                send.assert_called_once()
            response.iter_content.assert_not_called()
            response.__exit__.assert_called_once()
        response = self.response(400, [b"x" * (64 * 1024 + 1)])
        with patch.object(client._session, "request", return_value=response):
            with self.assertRaises(ValhallaClientError):
                client._post_json(endpoint="/route", payload={}, operation="route calculation")
        response.__exit__.assert_called_once()

    def test_fallback_shares_parent_budget(self):
        first, second = Mock(), Mock()
        def primary(**kwargs):
            self.advance(7)
            raise PhotonClientError("unavailable")
        first.autocomplete_places.side_effect = primary
        second.search_places.return_value = []
        request = validate_search_request({"q": "Tokyo"})
        with patch.object(service, "get_photon_client", return_value=first) as factory1, \
                patch.object(service, "get_nominatim_client", return_value=second) as factory2, \
                patch.object(service, "maps_log"):
            result = service.MapsService()._places_with_fallback(request, providers=["photon", "nominatim"])
            self.assertEqual(result, ([], "nominatim", True))
            deadline = factory1.call_args.kwargs["deadline"]
            self.assertIs(deadline, factory2.call_args.kwargs["deadline"])
            self.assertEqual(deadline.remaining(), 13)
        first.close.assert_called_once()
        second.close.assert_called_once()

    def test_exhausted_fallback_budget_prevents_second_provider(self):
        first = Mock()
        def primary(**kwargs):
            self.advance(20)
            raise PhotonClientError("unavailable")
        first.autocomplete_places.side_effect = primary
        first.reverse_geocode.side_effect = primary
        with patch.object(service, "get_photon_client", return_value=first), \
                patch.object(service, "get_nominatim_client") as fallback, \
                patch.object(service, "geocoder_order", return_value=["photon", "nominatim"]), \
                patch.object(service, "maps_log"):
            with self.assertRaises(MapsDependencyError):
                service.MapsService()._places_with_fallback(validate_search_request({"q": "Tokyo"}), providers=["photon", "nominatim"])
            with self.assertRaises(MapsDependencyError):
                service.MapsService().resolve_location(latitude=1, longitude=2)
            fallback.assert_not_called()
        self.assertEqual(first.close.call_count, 2)

    def test_late_success_from_provider_is_not_returned(self):
        first = Mock()
        def primary(**kwargs):
            self.advance(20)
            return [photon()]
        first.autocomplete_places.side_effect = primary
        with patch.object(service, "get_photon_client", return_value=first):
            with self.assertRaises(MapsDependencyError):
                service.MapsService()._places_with_fallback(validate_search_request({"q": "Tokyo"}), providers=["photon"])
        first.close.assert_called_once()
