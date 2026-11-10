"""Disposable loopback TLS-upstream tests; no Photon or OpenSearch production services."""

from __future__ import annotations

import base64
import http.client
import ssl
import subprocess
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from photon_gateway_experiment import make_experiment_handler

SYNTHETIC_AUTH = "Basic " + base64.b64encode(b"synthetic:synthetic").decode("ascii")


class SyntheticTLSOpenSearch(BaseHTTPRequestHandler):
	protocol_version = "HTTP/1.1"

	def log_message(self, format: str, *args: object) -> None:
		"""Suppress all request content in the disposable fixture."""

	def _respond(self) -> None:
		length = int(self.headers.get("Content-Length", "0"))
		if length > 65536:
			self.send_error(413)
			return
		body = self.rfile.read(length)
		self.server.observed.append(
			{
				"authorization": self.headers.get("Authorization"),
				"host": self.headers.get("Host"),
				"client_header": self.headers.get("X-Client-Secret"),
				"path": self.path,
				"body_length": len(body),
			}
		)
		status = self.server.status_for.get(self.path, 200)
		payload = b'{"fixture":true}' * 40000 if self.server.oversized else b'{"fixture":true}'
		self.send_response_only(status)
		self.send_header("Content-Type", "application/json")
		self.send_header("Content-Length", str(len(payload)))
		self.send_header("Connection", "close")
		self.end_headers()
		if status not in (302, 401, 403, 500):
			self.wfile.write(payload)
		self.close_connection = True

	def do_GET(self) -> None:
		self._respond()

	def do_POST(self) -> None:
		self._respond()


class TestPhotonGatewayExperiment(unittest.TestCase):
	@classmethod
	def setUpClass(cls) -> None:
		cls.temp = tempfile.TemporaryDirectory(prefix="aos-photon-loopback-tls-")
		cls.root = Path(cls.temp.name)
		cls.cert = cls.root / "synthetic-server.pem"
		cls.key = cls.root / "synthetic-server-key.pem"
		cls.untrusted = cls.root / "untrusted.pem"
		cls.untrusted_key = cls.root / "untrusted-key.pem"
		for cert, key in ((cls.cert, cls.key), (cls.untrusted, cls.untrusted_key)):
			result = subprocess.run(
				[
					"openssl",
					"req",
					"-x509",
					"-newkey",
					"ec",
					"-pkeyopt",
					"ec_paramgen_curve:P-256",
					"-nodes",
					"-keyout",
					str(key),
					"-out",
					str(cert),
					"-days",
					"2",
					"-subj",
					"/CN=synthetic-test",
					"-addext",
					"subjectAltName=IP:127.0.0.1",
				],
				check=False,
				capture_output=True,
				text=True,
				timeout=20,
			)
			if result.returncode:
				cls.temp.cleanup()
				raise RuntimeError("OpenSSL fixture certificate creation failed")
			key.chmod(0o600)
		cls.upstream = ThreadingHTTPServer(("127.0.0.1", 0), SyntheticTLSOpenSearch)
		cls.upstream.observed = []
		cls.upstream.status_for = {}
		cls.upstream.oversized = False
		server_context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
		server_context.load_cert_chain(str(cls.cert), str(cls.key))
		cls.upstream.socket = server_context.wrap_socket(cls.upstream.socket, server_side=True)
		cls.upstream_thread = threading.Thread(target=cls.upstream.serve_forever, daemon=True)
		cls.upstream_thread.start()
		cls.events = []
		cls.gateway = cls._start_gateway(cls.cert, cls.events)
		cls.gateway_thread = threading.Thread(target=cls.gateway.serve_forever, daemon=True)
		cls.gateway_thread.start()

	@classmethod
	def _start_gateway(cls, ca: Path, events: list[dict]) -> ThreadingHTTPServer:
		handler = make_experiment_handler(
			upstream_url=f"https://127.0.0.1:{cls.upstream.server_port}",
			trust_certificate=ca,
			upstream_authorization=SYNTHETIC_AUTH,
			observations=events,
		)
		return ThreadingHTTPServer(("127.0.0.1", 0), handler)

	@classmethod
	def tearDownClass(cls) -> None:
		cls.gateway.shutdown()
		cls.gateway.server_close()
		cls.upstream.shutdown()
		cls.upstream.server_close()
		cls.gateway_thread.join(timeout=5)
		cls.upstream_thread.join(timeout=5)
		cls.temp.cleanup()

	def setUp(self) -> None:
		self.upstream.observed.clear()
		self.upstream.status_for.clear()
		self.upstream.oversized = False
		self.events.clear()

	def request(
		self, method: str, path: str, body: bytes | None = None, headers: dict[str, str] | None = None
	) -> tuple[int, bytes]:
		connection = http.client.HTTPConnection("127.0.0.1", self.gateway.server_port, timeout=5)
		try:
			connection.request(method, path, body=body, headers=headers or {})
			response = connection.getresponse()
			return response.status, response.read()
		finally:
			connection.close()

	def test_allowed_read_uses_verified_tls_and_injected_identity(self) -> None:
		status, body = self.request("GET", "/photon/_mapping", headers={"X-Client-Secret": "untrusted"})
		self.assertEqual(status, 200)
		self.assertIn(b"fixture", body)
		self.assertEqual(len(self.upstream.observed), 1)
		self.assertEqual(self.upstream.observed[0]["authorization"], SYNTHETIC_AUTH)
		self.assertIsNone(self.upstream.observed[0]["client_header"])
		self.assertEqual(
			self.events, [{"method": "GET", "path_template": "/photon/_mapping", "status_class": "2xx"}]
		)

	def test_post_search_only_with_bounded_json_body(self) -> None:
		body = b'{"query":{"match_all":{}}}'
		status, _ = self.request(
			"POST", "/photon/_search", body=body, headers={"Content-Type": "application/json"}
		)
		self.assertEqual(status, 200)
		self.assertEqual(self.upstream.observed[0]["body_length"], len(body))

	def test_health_parameter_is_explicitly_limited_and_redacted(self) -> None:
		self.assertEqual(self.request("GET", "/_cluster/health?wait_for_status=yellow")[0], 200)
		self.assertEqual(self.events[0]["path_template"], "/_cluster/health")
		self.assertEqual(self.request("GET", "/_cluster/health?timeout=30s")[0], 403)
		self.assertEqual(len(self.upstream.observed), 1)

	def test_unapproved_refresh_is_denied_not_emulated(self) -> None:
		self.assertEqual(
			self.request(
				"POST", "/photon/_refresh", body=b"{}", headers={"Content-Type": "application/json"}
			)[0],
			403,
		)
		self.assertEqual(self.upstream.observed, [])

	def test_write_delete_admin_and_other_indices_are_denied(self) -> None:
		for method, path in (
			("DELETE", "/photon"),
			("PUT", "/photon"),
			("POST", "/_bulk"),
			("POST", "/photon/_bulk"),
			("GET", "/_plugins/_security/api/roles"),
			("GET", "/_snapshot"),
			("GET", "/other/_mapping"),
			("GET", "/"),
		):
			with self.subTest(method=method, path=path):
				self.assertEqual(self.request(method, path)[0], 403)
		self.assertEqual(self.upstream.observed, [])

	def test_client_authorization_and_hop_by_hop_headers_are_rejected(self) -> None:
		for name in ("Authorization", "Proxy-Authorization", "Cookie", "Connection", "Transfer-Encoding"):
			with self.subTest(header=name):
				self.assertEqual(self.request("GET", "/photon/_mapping", headers={name: "bad"})[0], 400)
		self.assertEqual(self.upstream.observed, [])

	def test_encoded_query_and_path_confusion_are_rejected(self) -> None:
		for path in (
			"/photon/%5fsearch",
			"/photon/../photon/_mapping",
			"//photon/_mapping",
			"/photon/_mapping?token=test",
			"/_cluster/health?wait_for_status=red",
		):
			with self.subTest(path=path):
				self.assertIn(self.request("GET", path)[0], (400, 403))
		self.assertEqual(self.upstream.observed, [])

	def test_rejects_untrusted_or_nonloopback_upstream(self) -> None:
		for url in (
			"http://127.0.0.1:9200",
			"https://example.com:9200",
			"https://0.0.0.0:9200",
			"https://127.0.0.1:9200/other",
		):
			with self.subTest(url=url):
				with self.assertRaises(ValueError):
					make_experiment_handler(
						upstream_url=url,
						trust_certificate=self.cert,
						upstream_authorization=SYNTHETIC_AUTH,
						observations=[],
					)

	def test_untrusted_tls_certificate_is_rejected(self) -> None:
		events: list[dict] = []
		bad_gateway = self._start_gateway(self.untrusted, events)
		thread = threading.Thread(target=bad_gateway.serve_forever, daemon=True)
		thread.start()
		try:
			conn = http.client.HTTPConnection("127.0.0.1", bad_gateway.server_port, timeout=5)
			try:
				conn.request("GET", "/photon/_mapping")
				response = conn.getresponse()
				self.assertEqual(response.status, 502)
				response.read()
			finally:
				conn.close()
			self.assertEqual(events, [])
		finally:
			bad_gateway.shutdown()
			bad_gateway.server_close()
			thread.join(timeout=5)

	def test_upstream_redirect_is_not_followed(self) -> None:
		self.upstream.status_for["/photon/_mapping"] = 302
		self.assertEqual(self.request("GET", "/photon/_mapping")[0], 502)
		self.assertEqual(self.events, [])

	def test_upstream_oversized_response_is_rejected(self) -> None:
		self.upstream.oversized = True
		self.assertEqual(self.request("GET", "/photon/_mapping")[0], 502)
		self.assertEqual(self.events, [])

	def test_oversized_request_and_bad_content_type_fail_before_upstream(self) -> None:
		self.assertEqual(
			self.request(
				"POST",
				"/photon/_search",
				headers={"Content-Type": "application/json", "Content-Length": "70000"},
			)[0],
			413,
		)
		self.assertEqual(self.request("POST", "/photon/_search", body=b"abc")[0], 415)
		self.assertEqual(self.upstream.observed, [])


if __name__ == "__main__":
	unittest.main()
