"""Sanitized HTTP request recorder for a DISPOSABLE Photon/OpenSearch Docker network.

Never deploy this module. It does not provide TLS, authentication, RBAC or
production request filtering. Its only purpose is observing real Photon 1.2.0
HTTP operations against a short-lived, security-disabled OpenSearch test node.
"""

from __future__ import annotations

import http.client
import json
import os
import re
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

MAX_REQUEST = 8 * 1024 * 1024
MAX_RESPONSE = 16 * 1024 * 1024
KNOWN_ROUTES = frozenset(
	{
		"/",
		"/_cluster/health",
		"/photon",
		"/photon/_mapping",
		"/photon/_settings",
		"/photon/_refresh",
		"/photon/_search",
		"/photon/_count",
		"/photon/_stats",
		"/photon/_bulk",
		"/_bulk",
	}
)
SERVING_ROUTES = frozenset(
	{
		("GET", "/"),
		("GET", "/_cluster/health"),
		("GET", "/photon/_mapping"),
		("GET", "/photon/_settings"),
		("GET", "/photon/_stats"),
		("GET", "/photon/_count"),
		("POST", "/photon/_count"),
		("GET", "/photon/_search"),
		("POST", "/photon/_search"),
		("POST", "/photon/_refresh"),
	}
)


def safe_route(target: str) -> str:
	"""Return only a fixed path template; never include queries or user identifiers."""
	route = urlsplit(target).path
	if route in KNOWN_ROUTES:
		return route
	if re.fullmatch(r"/photon/_doc/[^/]+", route):
		return "/photon/_doc/{id}"
	return "unclassified"


def allowed(phase: str, method: str, target: str) -> bool:
	"""Keep serving requests separate from import's explicitly disposable writes."""
	if not target.startswith("/") or target.startswith("//"):
		return False
	if any(char in target for char in ("\x00", "#", "\\", "%")):
		return False
	path = urlsplit(target).path
	if any(segment in {".", ".."} for segment in path.split("/")):
		return False
	if path not in {"/", "/_cluster/health", "/_bulk"} and not (
		path == "/photon" or path.startswith("/photon/")
	):
		return False
	if phase == "import":
		return method in {"GET", "POST", "PUT", "DELETE", "HEAD"}
	return phase == "serve" and (method, path) in SERVING_ROUTES


def _read_chunked(stream: object) -> bytes:
	"""Decode a bounded HTTP/1.1 chunked request from Photon."""
	parts: list[bytes] = []
	total = 0
	while True:
		line = stream.readline(80)
		if not line.endswith(b"\r\n"):
			raise ValueError("invalid chunk framing")
		size_text = line.split(b";", 1)[0].strip()
		if not size_text or len(size_text) > 12:
			raise ValueError("invalid chunk size")
		try:
			size = int(size_text, 16)
		except ValueError as exc:
			raise ValueError("invalid chunk size") from exc
		if size < 0 or total + size > MAX_REQUEST:
			raise ValueError("chunked body too large")
		if size == 0:
			if stream.readline(4096) != b"\r\n":
				raise ValueError("request trailers are not allowed")
			return b"".join(parts)
		part = stream.read(size)
		if len(part) != size or stream.read(2) != b"\r\n":
			raise ValueError("invalid chunk body")
		parts.append(part)
		total += size


def make_handler(phase: str) -> type[BaseHTTPRequestHandler]:
	if phase not in {"import", "serve"}:
		raise ValueError("unexpected probe phase")

	class Recorder(BaseHTTPRequestHandler):
		protocol_version = "HTTP/1.1"

		def log_message(self, format: str, *args: object) -> None:
			"""Never log paths, queries, coordinates, headers or request bodies."""

		def _event(self, route: str, status: int, forwarded: bool) -> None:
			print(
				json.dumps(
					{
						"phase": phase,
						"method": self.command
						if self.command in {"GET", "POST", "PUT", "DELETE", "HEAD"}
						else "other",
						"route": route,
						"status_class": f"{status // 100}xx",
						"forwarded": forwarded,
					},
					sort_keys=True,
				),
				flush=True,
			)

		def _respond(self, status: int, body: bytes = b"", *, route: str, forwarded: bool) -> None:
			self.send_response_only(status)
			self.send_header("Content-Type", "application/json")
			self.send_header("Content-Length", str(len(body)))
			self.send_header("Connection", "close")
			self.end_headers()
			if self.command != "HEAD":
				self.wfile.write(body)
			self.close_connection = True
			self._event(route, status, forwarded)

		def _handle(self) -> None:
			# Dedicated readiness path never reaches OpenSearch or trace logs.
			if self.command == "GET" and self.path == "/__probe_ready":
				self.send_response_only(204)
				self.send_header("Content-Length", "0")
				self.send_header("Connection", "close")
				self.end_headers()
				self.close_connection = True
				return
			route = safe_route(self.path)
			if not allowed(phase, self.command, self.path):
				self._respond(403, route=route, forwarded=False)
				return
			lengths = self.headers.get_all("Content-Length", [])
			transfers = self.headers.get_all("Transfer-Encoding", [])
			if len(lengths) > 1 or len(transfers) > 1 or (lengths and transfers):
				self._respond(400, route=route, forwarded=False)
				return
			try:
				if transfers:
					if transfers != ["chunked"]:
						raise ValueError("unsupported transfer encoding")
					body = _read_chunked(self.rfile)
				elif lengths:
					if not lengths[0].isdecimal() or int(lengths[0]) > MAX_REQUEST:
						raise ValueError("invalid body length")
					body = self.rfile.read(int(lengths[0]))
					if len(body) != int(lengths[0]):
						raise ValueError("incomplete body")
				else:
					body = b""
			except ValueError, OSError:
				self._respond(413, route=route, forwarded=False)
				return

			# This transport is intentionally unencrypted and unauthenticated ONLY
			# inside an isolated Docker --internal network with no published ports.
			headers = {"Host": "opensearch:9200", "Connection": "close"}
			for name in ("Content-Type", "Content-Encoding", "Accept"):
				if self.headers.get(name):
					headers[name] = self.headers[name]
			connection = http.client.HTTPConnection("opensearch", 9200, timeout=15)
			try:
				connection.request(self.command, self.path, body=body if body else None, headers=headers)
				response = connection.getresponse()
				payload = response.read(MAX_RESPONSE + 1)
				if len(payload) > MAX_RESPONSE:
					self._respond(502, route=route, forwarded=True)
				else:
					self._respond(response.status, payload, route=route, forwarded=True)
			except OSError, http.client.HTTPException, TimeoutError:
				self._respond(502, route=route, forwarded=True)
			finally:
				connection.close()

		def do_GET(self) -> None:
			self._handle()

		def do_HEAD(self) -> None:
			self._handle()

		def do_POST(self) -> None:
			self._handle()

		def do_PUT(self) -> None:
			self._handle()

		def do_DELETE(self) -> None:
			self._handle()

		def do_PATCH(self) -> None:
			self._respond(403, route=safe_route(self.path), forwarded=False)

	return Recorder


def main() -> None:
	if os.environ.get("AOS_DISPOSABLE_PROBE") != "YES":
		raise SystemExit("refusing to run outside explicit disposable experiment")
	phase = os.environ.get("AOS_PROBE_PHASE", "")
	if phase not in {"import", "serve"}:
		raise SystemExit("AOS_PROBE_PHASE must be import or serve")
	# Binding 0.0.0.0 is safe ONLY inside the isolated, internal Docker network.
	# The runner script never publishes this container's ports.
	server = ThreadingHTTPServer(("0.0.0.0", 9200), make_handler(phase))
	try:
		server.serve_forever(poll_interval=0.2)
	finally:
		server.server_close()


if __name__ == "__main__":
	main()
