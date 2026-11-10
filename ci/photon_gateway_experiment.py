"""Disposable Photon HTTP -> OpenSearch HTTPS gateway experiment, NOT a production server.

This module intentionally has no CLI, credentials, deployment manifests, or public listener.
Only the isolated unit suite may instantiate its loopback-only HTTP and TLS endpoints.
The route set is provisional source-derived evidence, not observed Photon wire traffic.
"""

from __future__ import annotations

import http.client
import ssl
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from urllib.parse import urlsplit

REQUEST_LIMIT = 65536
RESPONSE_LIMIT = 524288
CANDIDATE_ROUTES = frozenset(
	{
		("GET", "/_cluster/health"),
		("GET", "/photon/_mapping"),
		("POST", "/photon/_search"),
		("POST", "/photon/_count"),
		("GET", "/photon/_stats"),
	}
)
FORBIDDEN_REQUEST_HEADERS = frozenset(
	{
		"authorization",
		"proxy-authorization",
		"cookie",
		"proxy-connection",
		"transfer-encoding",
		"connection",
		"upgrade",
		"te",
		"trailer",
		"expect",
	}
)


def _path_is_approved(method: str, target: str) -> tuple[bool, str]:
	"""Never normalize ambiguous paths; query parameters remain tightly constrained."""
	if not target.startswith("/") or target.startswith("//"):
		return False, ""
	if "%" in target or "#" in target or ";" in target or "\x00" in target:
		return False, ""
	if target.count("?") > 1:
		return False, ""
	path, separator, query = target.partition("?")
	if (method, path) not in CANDIDATE_ROUTES:
		return False, ""
	if separator and not (method == "GET" and path == "/_cluster/health" and query == "wait_for_status=yellow"):
		return False, ""
	return True, path


def make_experiment_handler(
	*, upstream_url: str, trust_certificate: Path, upstream_authorization: str, observations: list[dict]
) -> type[BaseHTTPRequestHandler]:
	"""Make a synthetic-only loopback gateway; no production entrypoint is provided."""
	url = urlsplit(upstream_url)
	if (
		url.scheme != "https"
		or url.hostname != "127.0.0.1"
		or url.path not in ("", "/")
		or url.username is not None
		or url.password is not None
		or url.query
		or url.fragment
		or not url.port
	):
		raise ValueError("experiment upstream must be https://127.0.0.1:<ephemeral-port>")
	if not isinstance(upstream_authorization, str) or not upstream_authorization.startswith("Basic "):
		raise ValueError("experiment requires a synthetic Basic authorization header")
	if any(ch in upstream_authorization for ch in "\r\n"):
		raise ValueError("invalid authorization header")
	if not trust_certificate.is_file():
		raise ValueError("test TLS trust certificate is missing")
	ssl_context = ssl.create_default_context(cafile=str(trust_certificate))
	ssl_context.check_hostname = True
	ssl_context.verify_mode = ssl.CERT_REQUIRED

	class ExperimentGateway(BaseHTTPRequestHandler):
		protocol_version = "HTTP/1.1"

		def log_message(self, format: str, *args: object) -> None:
			"""Never log user query terms, coordinates, credentials, or full URLs."""

		def _reply(self, status: int, body: bytes = b"") -> None:
			self.send_response_only(status)
			self.send_header("Content-Type", "application/json")
			self.send_header("Content-Length", str(len(body)))
			self.send_header("Connection", "close")
			self.end_headers()
			if self.command != "HEAD":
				self.wfile.write(body)
			self.close_connection = True

		def _handle(self) -> None:
			# BaseHTTPRequestHandler normalizes leading // before dispatch.
			# Inspect the original request-target before applying the allowlist.
			parts = self.raw_requestline.split(b" ", 2)
			if len(parts) < 2 or parts[1].startswith(b"//"):
				self._reply(403)
				return
			allowed, route = _path_is_approved(self.command, self.path)
			if not allowed:
				self._reply(403)
				return
			if any(name.lower() in FORBIDDEN_REQUEST_HEADERS for name in self.headers):
				self._reply(400)
				return
			if len(self.headers.get_all("Content-Length", [])) > 1:
				self._reply(400)
				return
			length_headers = self.headers.get_all("Content-Length", [])
			if self.command == "POST":
				if len(length_headers) != 1 or not length_headers[0].isdecimal():
					self._reply(400)
					return
				length = int(length_headers[0])
				if not (0 < length <= REQUEST_LIMIT):
					self._reply(413)
					return
			else:
				if length_headers:
					self._reply(400)
					return
				length = 0
			# Only an explicit JSON media type is accepted for body-bearing requests.
			if self.command == "POST" and self.headers.get("Content-Type") != "application/json":
				self._reply(415)
				return
			body = self.rfile.read(length) if length else b""
			if len(body) != length:
				self._reply(400)
				return
			# A synthetic identity is added on the TLS-facing side; no inbound
			# Authorization, Host, X-Forwarded-* or client-supplied headers transit.
			headers = {
				"Authorization": upstream_authorization,
				"Accept": "application/json",
				"Connection": "close",
			}
			if self.command == "POST":
				headers["Content-Type"] = "application/json"
			connection = http.client.HTTPSConnection(
				"127.0.0.1", url.port, context=ssl_context, timeout=3
			)
			try:
				connection.request(self.command, self.path, body=body or None, headers=headers)
				response = connection.getresponse()
				payload = response.read(RESPONSE_LIMIT + 1)
				if len(payload) > RESPONSE_LIMIT:
					self._reply(502)
					return
				# Never relay upstream errors/body details that may disclose cluster data.
				if not (200 <= response.status < 300):
					self._reply(502)
					return
				observations.append(
					{"method": self.command, "path_template": route, "status_class": "2xx"}
				)
				self._reply(response.status, payload)
			except (OSError, ssl.SSLError, http.client.HTTPException, TimeoutError):
				self._reply(502)
			finally:
				connection.close()

		def do_GET(self) -> None:
			self._handle()

		def do_POST(self) -> None:
			self._handle()

		def do_PUT(self) -> None:
			self._reply(403)

		def do_DELETE(self) -> None:
			self._reply(403)

		def do_PATCH(self) -> None:
			self._reply(403)

		def do_HEAD(self) -> None:
			self._reply(403)

		def do_OPTIONS(self) -> None:
			self._reply(403)

	return ExperimentGateway
