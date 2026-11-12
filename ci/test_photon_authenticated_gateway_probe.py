"""Offline denial, credential isolation and TLS contract tests for disposable gateway."""

from __future__ import annotations

import base64
import http.client
import json
import ssl
import subprocess
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from photon_authenticated_gateway_probe import (
	MAX_RESPONSE,
	PHOTON_SEARCH_QUERIES,
	SAFE_REJECTION_REASONS,
	accepted_route,
	make_handler,
	sanitized_gateway_event,
)


class TestPhotonAuthenticatedGatewayProbe(unittest.TestCase):
	@classmethod
	def setUpClass(cls) -> None:
		cls.temp = tempfile.TemporaryDirectory(prefix="aos-photon-auth-gateway-")
		cls.ca = Path(cls.temp.name) / "ca.pem"
		key = Path(cls.temp.name) / "ca-key.pem"
		subprocess.run(
			[
				"openssl",
				"req",
				"-x509",
				"-newkey",
				"ec",
				"-pkeyopt",
				"ec_paramgen_curve:P-256",
				"-nodes",
				"-days",
				"2",
				"-subj",
				"/CN=aos-gateway-unit-ca",
				"-keyout",
				str(key),
				"-out",
				str(cls.ca),
			],
			check=True,
			capture_output=True,
			timeout=20,
		)

	@classmethod
	def tearDownClass(cls) -> None:
		cls.temp.cleanup()

	def setUp(self) -> None:
		self.phase = "serve"
		self.fixture_value = "fixture-value"
		self.recorded: list[dict] = []
		self.status = 200
		self.body = b'{"status":"ok"}'
		outer = self

		class Upstream:
			def __init__(self, host: str, port: int, *, timeout: int, context: ssl.SSLContext) -> None:
				outer.recorded.append(
					{
						"host": host,
						"port": port,
						"timeout": timeout,
						"trusted": context.verify_mode == ssl.CERT_REQUIRED,
						"hostname": context.check_hostname,
					}
				)

			def request(
				self, method: str, target: str, *, body: bytes | None, headers: dict[str, str]
			) -> None:
				outer.recorded[-1].update(
					{"method": method, "target": target, "body": body, "headers": headers}
				)

			def getresponse(self) -> Upstream:
				return self

			@property
			def status(self) -> int:
				return outer.status

			def read(self, limit: int) -> bytes:
				return outer.body[:limit]

			def close(self) -> None:
				pass

		self.patch = patch("photon_authenticated_gateway_probe.http.client.HTTPSConnection", Upstream)
		self.patch.start()
		self._start("serve")

	def tearDown(self) -> None:
		self.server.shutdown()
		self.server.server_close()
		self.thread.join(timeout=5)
		self.patch.stop()

	def _start(self, phase: str) -> None:
		self.phase = phase
		name = "aos-probe-reader" if phase == "serve" else "aos-probe-importer"
		handler = make_handler(phase=phase, ca_cert=self.ca, username=name, password=self.fixture_value)
		self.server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
		self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
		self.thread.start()

	def request(
		self,
		method: str,
		target: str,
		*,
		body: bytes | None = None,
		headers: dict[str, str] | None = None,
	) -> tuple[int, bytes]:
		client = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)
		try:
			client.request(method, target, body=body, headers=headers or {})
			response = client.getresponse()
			return response.status, response.read()
		finally:
			client.close()

	def switch_phase(self, phase: str) -> None:
		self.server.shutdown()
		self.server.server_close()
		self.thread.join(timeout=5)
		self._start(phase)

	def test_read_and_real_photon_refresh_use_certificate_verified_upstream(self) -> None:
		for route in ("/photon/_mapping", "/photon/_stats"):
			self.assertEqual(self.request("GET", route)[0], 200)
		self.assertEqual(self.request("POST", "/photon/_refresh")[0], 200)
		for entry in self.recorded:
			self.assertEqual((entry["host"], entry["port"]), ("opensearch", 9200))
			self.assertTrue(entry["trusted"])
			self.assertTrue(entry["hostname"])
			self.assertEqual(
				entry["headers"]["Authorization"],
				"Basic " + base64.b64encode(f"aos-probe-reader:{self.fixture_value}".encode()).decode(),
			)

	def test_exact_status_only_for_reviewed_forwarded_routes(self) -> None:
		for method, route, status in (("HEAD", "/photon", 404), ("GET", "/photon/_mapping", 403)):
			with self.subTest(route=route, status=status):
				event = sanitized_gateway_event("import", method, route, status, True)
				self.assertEqual(event["http_status"], status)
				self.assertEqual(event["status_class"], f"{status // 100}xx")
		for route, forwarded in (("unclassified", True), ("/photon/_mapping", False)):
			event = sanitized_gateway_event("serve", "GET", route, 403, forwarded)
			self.assertNotIn("http_status", event)

	def test_rejection_categories_are_private_and_no_upstream_request_is_sent(self) -> None:
		private_marker = "AOS-PRIVATE-CANARY-472"
		cases = (
			("POST", "/photon/_search?query=" + private_marker, None, None, 403, "unapproved_query"),
			("GET", "/photon/_mapping", None, {"Authorization": private_marker}, 400, "blocked_headers"),
			("POST", "/photon/_search", None, {"Content-Length": "invalid"}, 413, "invalid_framing"),
			(
				"POST",
				"/photon/_search",
				private_marker.encode(),
				{"Content-Type": "text/plain"},
				415,
				"unsupported_content_type",
			),
			("GET", "/other-index/_search", None, None, 403, "unapproved_operation"),
			("GET", "/photon/%5fsearch", None, None, 403, "noncanonical_path"),
		)
		for method, target, body, headers, expected_status, reason in cases:
			with self.subTest(reason=reason):
				self.recorded.clear()
				finished = threading.Event()
				with patch("photon_authenticated_gateway_probe.print", create=True) as output:
					output.side_effect = lambda *args, **kwargs: finished.set()
					status, response = self.request(method, target, body=body, headers=headers)
					self.assertTrue(finished.wait(timeout=3), "sanitized event not emitted")
				self.assertEqual(status, expected_status)
				self.assertEqual(response, b"")
				self.assertEqual(self.recorded, [])
				output.assert_called_once()
				encoded = output.call_args.args[0]
				for private in (private_marker, "Authorization", "text/plain", "Content-Length"):
					self.assertNotIn(private, encoded)
				event = json.loads(encoded)
				self.assertEqual(event["reject_reason"], reason)
				self.assertEqual(event["status_class"], f"{status // 100}xx")
				self.assertFalse(event["forwarded"])
				self.assertNotIn("http_status", event)
				self.assertEqual(
					set(event), {"phase", "method", "route", "status_class", "forwarded", "reject_reason"}
				)

	def test_only_allowlisted_rejection_reason_and_fixed_routes_are_emitted(self) -> None:
		private_marker = "AOS-PRIVATE-CANARY-472"
		for reason in SAFE_REJECTION_REASONS:
			with self.subTest(reason=reason):
				result = sanitized_gateway_event(
					"serve", "POST", "/photon/_search", 403, False, rejection_reason=reason
				)
				self.assertEqual(result["reject_reason"], reason)
		for forwarded in (False, True):
			with self.subTest(forwarded=forwarded):
				result = sanitized_gateway_event(
					"serve",
					"POST",
					"/unreviewed/" + private_marker,
					403,
					forwarded,
					rejection_reason=private_marker,
				)
				self.assertNotIn(private_marker, json.dumps(result))
				self.assertEqual(result["route"], "unclassified")
				self.assertNotIn("http_status", result)
				if forwarded:
					self.assertNotIn("reject_reason", result)
				else:
					self.assertEqual(result["reject_reason"], "unclassified")
		self.assertNotIn(
			"reject_reason", sanitized_gateway_event("serve", "GET", "/photon/_mapping", 200, True)
		)
		self.assertNotIn(
			"reject_reason", sanitized_gateway_event("serve", "GET", "__probe_ready", 204, False)
		)

	def test_pinned_photon_search_query_is_allowed_only_in_serving_phase(self) -> None:
		# Photon 1.2.0 uses QueryThenFetch, and opensearch-java 3.9.0 emits
		# typed_keys=true plus search_type=query_then_fetch on _search.
		# Both literal orders are required because the client uses HashMap.
		self.assertEqual(
			PHOTON_SEARCH_QUERIES,
			{
				"typed_keys=true&search_type=query_then_fetch",
				"search_type=query_then_fetch&typed_keys=true",
			},
		)
		body = b'{"query":{"match_all":{}}}'
		for query in sorted(PHOTON_SEARCH_QUERIES):
			with self.subTest(query=query):
				self.recorded.clear()
				path = "/photon/_search?" + query
				self.assertEqual(accepted_route("serve", "POST", path), (True, "/photon/_search"))
				finished = threading.Event()
				with patch("photon_authenticated_gateway_probe.print", create=True) as log:
					log.side_effect = lambda *args, **kwargs: finished.set()
					status, _ = self.request(
						"POST", path, body=body, headers={"Content-Type": "application/json"}
					)
					self.assertTrue(finished.wait(timeout=3), "gateway event not emitted")
				self.assertEqual(status, 200)
				self.assertEqual(len(self.recorded), 1)
				self.assertEqual(self.recorded[0]["target"], path)
				self.assertEqual(self.recorded[0]["body"], body)
				self.assertTrue(self.recorded[0]["trusted"])
				self.assertTrue(self.recorded[0]["hostname"])
				self.assertNotIn("reject_reason", json.loads(log.call_args.args[0]))
				self.assertNotIn(query, log.call_args.args[0])
				self.assertEqual(json.loads(log.call_args.args[0])["route"], "/photon/_search")
				self.assertEqual(json.loads(log.call_args.args[0])["http_status"], 200)
		self.assertFalse(
			accepted_route("import", "POST", "/photon/_search?" + next(iter(PHOTON_SEARCH_QUERIES)))[0]
		)
		self.assertFalse(
			accepted_route("serve", "GET", "/photon/_search?" + next(iter(PHOTON_SEARCH_QUERIES)))[0]
		)
		self.assertFalse(
			accepted_route("serve", "POST", "/photon/_count?" + next(iter(PHOTON_SEARCH_QUERIES)))[0]
		)

	def test_search_query_exception_fails_closed_for_smuggling_and_other_values(self) -> None:
		valid = "typed_keys=true&search_type=query_then_fetch"
		invalid = (
			"",
			"typed_keys=true",
			"search_type=query_then_fetch",
			"typed_keys=false&search_type=query_then_fetch",
			"typed_keys=True&search_type=query_then_fetch",
			"typed_keys=true&search_type=dfs_query_then_fetch",
			"typed_keys=true&search_type=query_then_fetch&",
			"&typed_keys=true&search_type=query_then_fetch",
			valid + "&q=secret-fixture-value",
			valid + "&typed_keys=true",
			valid + "&search_type=query_then_fetch",
			valid.replace("&", ";"),
			"typed_keys%3dtrue&search_type=query_then_fetch",
			"typed%5Fkeys=true&search_type=query_then_fetch",
			"typed_keys=true%26search_type=query_then_fetch",
			"typed_keys=true&search_type=query_then_fetch%00",
			"typed_keys=true&search_type=query_then_fetch#fragment",
			"typed_keys=true&search_type=query_then_fetch&filter_path=hits",
			"typed_keys=true&search_type=query_then_fetch&wait_for_status=yellow",
			valid + "?q=secret-fixture-value",
		)
		for query in invalid:
			with self.subTest(query=query):
				path = "/photon/_search?" + query
				self.assertEqual(accepted_route("serve", "POST", path)[0], False)
				self.recorded.clear()
				finished = threading.Event()
				with patch("photon_authenticated_gateway_probe.print", create=True) as log:
					log.side_effect = lambda *args, **kwargs: finished.set()
					status, _ = self.request("POST", path)
					self.assertTrue(finished.wait(timeout=3), "gateway rejection event not emitted")
				self.assertEqual(status, 403)
				self.assertFalse(self.recorded)
				if query:
					self.assertNotIn(query, log.call_args.args[0])
				event = json.loads(log.call_args.args[0])
				self.assertFalse(event["forwarded"])
				self.assertIn(event["reject_reason"], {"unapproved_query", "noncanonical_path"})
				self.assertEqual(
					event["route"],
					"unclassified"
					if event["reject_reason"] == "noncanonical_path"
					else "/photon/_search",
				)
				self.assertNotIn("http_status", event)

	def test_authentication_identity_rotates_with_phase_and_never_comes_from_client(self) -> None:
		self.switch_phase("import")
		self.assertEqual(self.request("HEAD", "/photon")[0], 200)
		authorization = self.recorded[-1]["headers"]["Authorization"]
		self.assertEqual(
			authorization,
			"Basic " + base64.b64encode(f"aos-probe-importer:{self.fixture_value}".encode()).decode(),
		)
		self.recorded.clear()
		self.assertEqual(self.request("GET", "/photon/_mapping")[0], 403)
		self.assertEqual(self.recorded, [])

	def test_import_allows_only_observed_inactive_index_mutations(self) -> None:
		self.switch_phase("import")
		for method, route in (
			("PUT", "/photon"),
			("PUT", "/photon/_mapping"),
			("PUT", "/photon/_settings"),
			("POST", "/photon/_refresh"),
			("POST", "/_bulk"),
		):
			with self.subTest(method=method, route=route):
				self.assertEqual(
					self.request(
						method,
						route,
						body=b"{}",
						headers={"Content-Type": "application/json"},
					)[0],
					200,
				)
		self.assertEqual(len(self.recorded), 5)

	def test_no_importer_or_security_actions_reach_upstream_from_reader(self) -> None:
		for method, route in (
			("DELETE", "/photon"),
			("PUT", "/photon"),
			("PUT", "/photon/_mapping"),
			("POST", "/_bulk"),
			("GET", "/_plugins/_security/api/roles"),
			("GET", "/_snapshot"),
			("GET", "/other-index/_search"),
		):
			with self.subTest(method=method, route=route):
				self.assertEqual(self.request(method, route)[0], 403)
		self.assertEqual(self.recorded, [])

	def test_client_supplied_credentials_and_proxy_headers_are_not_forwarded(self) -> None:
		for name in ("Authorization", "Proxy-Authorization", "Cookie", "Expect"):
			with self.subTest(name=name):
				self.assertEqual(
					self.request("GET", "/photon/_mapping", headers={name: "fixture"})[0],
					400,
				)
		self.assertEqual(self.recorded, [])
		self.assertEqual(
			self.request("GET", "/photon/_mapping", headers={"X-Forwarded-User": "untrusted"})[0],
			200,
		)
		self.assertNotIn("X-Forwarded-User", self.recorded[-1]["headers"])

	def test_only_canonical_paths_and_fixed_health_query_are_allowed(self) -> None:
		for route in (
			"//photon/_mapping",
			"/photon/%5fsearch",
			"/photon/../photon/_mapping",
			"/photon/_search?q=secret",
			"/_cluster/health?wait_for_status=red",
			"/photon/_search?filter_path=x",
		):
			self.assertFalse(accepted_route("serve", "POST", route)[0])
		self.assertTrue(accepted_route("serve", "GET", "/_cluster/health?wait_for_status=yellow")[0])
		self.assertFalse(accepted_route("import", "DELETE", "/photon")[0])

	def test_import_index_not_found_status_is_preserved_without_error_body(self) -> None:
		self.switch_phase("import")
		self.status = 404
		self.body = b'{"internal":"never-leak"}'
		status, body = self.request("HEAD", "/photon")
		self.assertEqual(status, 404)
		self.assertEqual(body, b"")
		self.assertEqual(len(self.recorded), 1)

	def test_security_denial_does_not_expose_upstream_response(self) -> None:
		self.status = 403
		self.body = b'{"internal":"never-leak"}'
		status, body = self.request("GET", "/photon/_mapping")
		self.assertEqual(status, 403)
		self.assertEqual(body, b"")
		self.assertEqual(len(self.recorded), 1)

	def test_oversized_upstream_response_is_rejected(self) -> None:
		self.body = b"x" * (MAX_RESPONSE + 5)
		status, body = self.request("GET", "/photon/_mapping")
		self.assertEqual((status, body), (502, b""))

	def test_credentials_ca_and_phase_are_required(self) -> None:
		blank = ""
		with self.assertRaises(ValueError):
			make_handler(
				phase="import", ca_cert=self.ca, username="aos-probe-reader", password=self.fixture_value
			)
		with self.assertRaises(ValueError):
			make_handler(phase="serve", ca_cert=self.ca, username="aos-probe-reader", password=blank)
		with self.assertRaises(ValueError):
			make_handler(
				phase="serve",
				ca_cert=self.ca.with_name("not-there"),
				username="aos-probe-reader",
				password=self.fixture_value,
			)

	def test_unexpected_target_never_exposes_sensitive_content(self) -> None:
		status, body = self.request("GET", "/photon/_mapping?session=fixture")
		self.assertEqual((status, body), (403, b""))
		self.assertEqual(self.recorded, [])


if __name__ == "__main__":
	unittest.main()
