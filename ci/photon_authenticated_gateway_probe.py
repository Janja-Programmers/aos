"""Disposable, two-network Photon HTTP -> authenticated OpenSearch HTTPS bridge.

NOT a production gateway: the HTTP listener must only run on an isolated
GitHub-hosted Docker --internal front network with Photon as its sole client.
No public listener, no customer traffic, no credentials in evidence.
"""

from __future__ import annotations

import base64
import http.client
import json
import os
import ssl
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from photon_wire_recorder import _read_chunked, safe_route

MAX_REQUEST = 8 * 1024 * 1024
MAX_RESPONSE = 1024 * 1024
SERVING = frozenset(
	{
		("GET", "/_cluster/health"),
		("GET", "/photon/_mapping"),
		("GET", "/photon/_stats"),
		("POST", "/photon/_search"),
		("POST", "/photon/_count"),
		("POST", "/photon/_refresh"),
	}
)
IMPORT = frozenset(
	{
		("GET", "/_cluster/health"),
		("HEAD", "/photon"),
		("PUT", "/photon"),
		("PUT", "/photon/_mapping"),
		("GET", "/photon/_settings"),
		("PUT", "/photon/_settings"),
		("POST", "/_bulk"),
		("POST", "/photon/_refresh"),
	}
)
SENSITIVE_HEADERS = frozenset(
	{"authorization", "proxy-authorization", "cookie", "expect", "upgrade", "trailer", "te"}
)
BODY_TYPES = frozenset({"application/json", "application/x-ndjson"})
SAFE_HTTP_ROUTES = frozenset(route for _, route in SERVING | IMPORT)
# Photon 1.2.0 src/main/.../OpenSearchSearchHandler.java explicitly
# selects SearchType.QueryThenFetch. Its pinned opensearch-java:3.9.0
# SearchRequest._ENDPOINT always sets typed_keys=true and adds search_type
# from that SearchType. Both literal orders are accepted because the Java
# endpoint builds a HashMap, not a stable ordered query serialization.
# Strict full-string comparison also rejects duplicates, escaping,
# unexpected values, parameter smuggling and empty query components.
PHOTON_SEARCH_QUERIES = frozenset(
	{
		"typed_keys=true&search_type=query_then_fetch",
		"search_type=query_then_fetch&typed_keys=true",
	}
)
# Fixed diagnostic labels: no rejected request content is ever copied here.
SAFE_REJECTION_REASONS = frozenset(
	{
		"noncanonical_path",
		"unapproved_operation",
		"unapproved_query",
		"blocked_headers",
		"invalid_framing",
		"unsupported_content_type",
	}
)


def sanitized_gateway_event(
	phase: str,
	method: str,
	route: str,
	status: int,
	forwarded: bool,
	*,
	rejection_reason: str | None = None,
) -> dict[str, str | int | bool]:
	"""Emit only source-controlled labels, never target/query/header/body data."""
	fixed_route = route if route in SAFE_HTTP_ROUTES | {"unclassified", "__probe_ready"} else "unclassified"
	event: dict[str, str | int | bool] = {
		"phase": phase if phase in {"import", "serve"} else "unclassified",
		"method": method if method in {"GET", "POST", "PUT", "DELETE", "HEAD"} else "other",
		"route": fixed_route,
		"status_class": f"{status // 100}xx",
		"forwarded": forwarded,
	}
	if forwarded and fixed_route in SAFE_HTTP_ROUTES and type(status) is int and 100 <= status <= 599:
		event["http_status"] = status
	elif not forwarded and 400 <= status <= 599:
		event["reject_reason"] = (
			rejection_reason if rejection_reason in SAFE_REJECTION_REASONS else "unclassified"
		)
	return event


def _route_decision(phase: str, method: str, target: str) -> tuple[bool, str, str | None]:
	"""Classify request rejection without returning any raw query or path."""
	if phase not in {"import", "serve"} or not target.startswith("/") or target.startswith("//"):
		return False, "unclassified", "noncanonical_path"
	if any(ch in target for ch in ("#", "\x00", "\\", ";")):
		return False, "unclassified", "noncanonical_path"
	path, mark, query = target.partition("?")
	if "%" in path or "//" in path or any(segment in {".", ".."} for segment in path.split("/")):
		return False, "unclassified", "noncanonical_path"
	allowed = IMPORT if phase == "import" else SERVING
	if (method, path) not in allowed:
		return False, safe_route(path), "unapproved_operation"
	# Exactly one pinned upstream Photon/OpenSearch-client search query is
	# additionally authorized in the disposable serving experiment. Neither
	# arbitrary queries nor any index/admin write path inherits this exception.
	if mark and not (
		(path == "/_cluster/health" and query == "wait_for_status=yellow")
		or (
			phase == "serve"
			and method == "POST"
			and path == "/photon/_search"
			and query in PHOTON_SEARCH_QUERIES
		)
	):
		return False, safe_route(path), "unapproved_query"
	return True, safe_route(path), None


def accepted_route(phase: str, method: str, target: str) -> tuple[bool, str]:
	"""Preserve the existing two-value authorization API for other callers."""
	accepted, route, _ = _route_decision(phase, method, target)
	return accepted, route


def make_handler(
	*,
	phase: str,
	ca_cert: Path,
	username: str,
	password: str,
) -> type[BaseHTTPRequestHandler]:
	"""Construct a disposable gateway with immutable phase and upstream identity."""
	if phase not in {"import", "serve"}:
		raise ValueError("unknown gateway phase")
	if username != ("aos-probe-importer" if phase == "import" else "aos-probe-reader"):
		raise ValueError("incorrect phase identity")
	if not password or any(c in password for c in "\r\n"):
		raise ValueError("missing disposable upstream credential")
	if not ca_cert.is_file():
		raise ValueError("disposable CA certificate missing")
	context = ssl.create_default_context(cafile=str(ca_cert))
	context.verify_mode = ssl.CERT_REQUIRED
	context.check_hostname = True
	token = base64.b64encode(f"{username}:{password}".encode()).decode("ascii")

	class Gateway(BaseHTTPRequestHandler):
		protocol_version = "HTTP/1.1"

		def log_message(self, format: str, *args: object) -> None:
			"""Never log client targets, headers or response bodies."""

		def _event(self, route: str, status: int, forwarded: bool, rejection_reason: str | None) -> None:
			print(
				json.dumps(
					sanitized_gateway_event(
						phase,
						self.command,
						route,
						status,
						forwarded,
						rejection_reason=rejection_reason,
					),
					sort_keys=True,
				),
				flush=True,
			)

		def _reply(
			self,
			status: int,
			route: str,
			*,
			forwarded: bool,
			body: bytes = b"",
			rejection_reason: str | None = None,
		) -> None:
			self.send_response_only(status)
			self.send_header("Content-Type", "application/json")
			self.send_header("Content-Length", str(len(body)))
			self.send_header("Connection", "close")
			self.end_headers()
			if self.command != "HEAD" and body:
				self.wfile.write(body)
			self.close_connection = True
			self._event(route, status, forwarded, rejection_reason)

		def _handle(self) -> None:
			if self.command == "GET" and self.path == "/__probe_ready":
				self._reply(204, "__probe_ready", forwarded=False)
				return
			parts = self.raw_requestline.split(b" ", 2)
			if len(parts) < 2 or parts[1].startswith(b"//"):
				self._reply(403, "unclassified", forwarded=False, rejection_reason="noncanonical_path")
				return
			accepted, route, reason = _route_decision(phase, self.command, self.path)
			if not accepted:
				self._reply(403, route, forwarded=False, rejection_reason=reason)
				return
			if (
				any(name.lower() in SENSITIVE_HEADERS for name in self.headers)
				or len(self.headers.get_all("Host", [])) > 1
				or len(self.headers.get_all("Content-Length", [])) > 1
				or len(self.headers.get_all("Transfer-Encoding", [])) > 1
			):
				self._reply(400, route, forwarded=False, rejection_reason="blocked_headers")
				return
			lengths = self.headers.get_all("Content-Length", [])
			transfers = self.headers.get_all("Transfer-Encoding", [])
			if lengths and transfers:
				self._reply(400, route, forwarded=False, rejection_reason="invalid_framing")
				return
			try:
				if transfers:
					if transfers[0].lower() != "chunked":
						raise ValueError("unsupported transfer coding")
					body = _read_chunked(self.rfile)
				elif lengths:
					if not lengths[0].isdecimal() or int(lengths[0]) > MAX_REQUEST:
						raise ValueError("unacceptable length")
					body = self.rfile.read(int(lengths[0]))
					if len(body) != int(lengths[0]):
						raise ValueError("truncated request")
				else:
					body = b""
				if len(body) > MAX_REQUEST:
					raise ValueError("oversized body")
			except ValueError, OSError:
				self._reply(413, route, forwarded=False, rejection_reason="invalid_framing")
				return

			content_type = self.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
			if body and (self.command not in {"POST", "PUT"} or content_type not in BODY_TYPES):
				self._reply(415, route, forwarded=False, rejection_reason="unsupported_content_type")
				return
			# Never forward a supplied Host, Authorization, Cookie, X-Forwarded,
			# request-id or hop-by-hop header. Upstream identity stays gateway-only.
			headers = {"Authorization": f"Basic {token}", "Connection": "close"}
			if body:
				headers["Content-Type"] = content_type
			connection = http.client.HTTPSConnection("opensearch", 9200, timeout=20, context=context)
			try:
				connection.request(self.command, self.path, body=body if body else None, headers=headers)
				response = connection.getresponse()
				payload = response.read(MAX_RESPONSE + 1)
				if len(payload) > MAX_RESPONSE:
					self._reply(502, route, forwarded=True)
				elif 200 <= response.status < 300:
					self._reply(response.status, route, forwarded=True, body=payload)
				elif response.status == 404 and self.command == "HEAD" and phase == "import":
					# A fresh index must report "not found" to Photon before PUT.
					self._reply(404, route, forwarded=True)
				elif response.status in {400, 401, 403, 404}:
					# Return only the status, never the upstream Security error body.
					self._reply(response.status, route, forwarded=True)
				else:
					self._reply(502, route, forwarded=True)
			except OSError, ssl.SSLError, http.client.HTTPException, TimeoutError:
				self._reply(502, route, forwarded=True)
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
			self._handle()

	return Gateway


def main() -> None:
	if os.environ.get("AOS_AUTHENTICATED_GATEWAY_PROBE") != "YES":
		raise SystemExit("disposable Photon gateway not authorized")
	phase = os.environ.get("AOS_GATEWAY_PHASE", "")
	identity = "aos-probe-importer" if phase == "import" else "aos-probe-reader"
	handler = make_handler(
		phase=phase,
		ca_cert=Path("/probe/ca.pem"),
		username=identity,
		password=os.environ["AOS_GATEWAY_PASSWORD"],
	)
	# This listener is for a GitHub-hosted, private Docker --internal
	# front network only. It is never configured on a host port.
	server = ThreadingHTTPServer(("0.0.0.0", 9200), handler)
	try:
		server.serve_forever(poll_interval=0.2)
	finally:
		server.server_close()


if __name__ == "__main__":
	main()
