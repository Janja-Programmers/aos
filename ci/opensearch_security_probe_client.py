"""Exercise real OpenSearch Security permissions through CA-verified HTTPS.

Only synthetic, fixed-path requests are allowed in this disposable CI probe.
Never expose response bodies, credentials, or TLS private material in artifacts.
"""

from __future__ import annotations

import base64
import json
import os
import socket
import ssl
import sys
import urllib.error
import urllib.request
from pathlib import Path

HOST = "opensearch"
BASE = f"https://{HOST}:9200"
CA_FILE = Path("/probe/ca.pem")
BULK = (
	b'{"index":{"_index":"photon","_id":"aos-probe-document"}}\n{"name":"Fictional AOS Security Fixture"}\n'
)
STATUS_EVENTS: list[dict] = []
ROUTES = frozenset(
	{
		"/",
		"/_cluster/health",
		"/photon",
		"/photon/_mapping",
		"/photon/_stats",
		"/photon/_refresh",
		"/photon/_search",
		"/photon/_count",
		"/_bulk",
		"/_snapshot",
		"/_plugins/_security/api/roles",
		"/other-index",
		"/other-index/_search",
	}
)


def _request(
	method: str,
	path: str,
	*,
	actor: str,
	password: str | None,
	body: bytes | None = None,
	content_type: str = "application/json",
) -> int:
	if path not in ROUTES:
		raise ValueError("unreviewed path in authorization probe")
	headers: dict[str, str] = {}
	if password is not None:
		user = {
			"reader": "aos-probe-reader",
			"importer": "aos-probe-importer",
		}.get(actor)
		if user is None:
			raise ValueError("unknown probe role")
		credentials = base64.b64encode(f"{user}:{password}".encode()).decode("ascii")
		headers["Authorization"] = f"Basic {credentials}"
	if body is not None:
		headers["Content-Type"] = content_type
	context = ssl.create_default_context(cafile=str(CA_FILE))
	context.verify_mode = ssl.CERT_REQUIRED
	context.check_hostname = True
	request = urllib.request.Request(
		BASE + path,
		data=body,
		method=method,
		headers=headers,
	)
	try:
		with urllib.request.urlopen(request, context=context, timeout=15) as response:
			status = response.status
			if status == 200 and path in {"/_bulk", "/photon/_count"}:
				data = json.loads(response.read(1024 * 1024))
				if path == "/_bulk" and data.get("errors") is not False:
					raise RuntimeError("synthetic bulk indexing had document failures")
				if path == "/photon/_count" and data.get("count", 0) < 1:
					raise RuntimeError("synthetic document was not visible")
	except urllib.error.HTTPError as exc:
		status = exc.code
		exc.close()
	STATUS_EVENTS.append({"actor": actor, "method": method, "route": path, "status": status})
	return status


def _must(actual: int, expected: int, label: str) -> None:
	if actual != expected:
		# A nonmatching status is intentional failure evidence; do not echo
		# response bodies, authorization headers, or original request details.
		raise RuntimeError(f"{label}: expected HTTP {expected}, got {actual}")


def _verified_tls_negative_cases() -> None:
	# Both cases must fail certificate verification before HTTP can occur.
	system_trust = ssl.create_default_context()
	system_trust.check_hostname = True
	try:
		with socket.create_connection((HOST, 9200), timeout=5) as conn:
			with system_trust.wrap_socket(conn, server_hostname=HOST):
				pass
	except ssl.SSLCertVerificationError:
		pass
	else:
		raise RuntimeError("unexpected public CA trust for isolated test certificate")
	trusted = ssl.create_default_context(cafile=str(CA_FILE))
	trusted.check_hostname = True
	try:
		with socket.create_connection((HOST, 9200), timeout=5) as conn:
			with trusted.wrap_socket(conn, server_hostname="wrong-host.invalid"):
				pass
	except ssl.SSLCertVerificationError:
		pass
	else:
		raise RuntimeError("TLS hostname validation was bypassed")


def run(stage: str) -> dict:
	reader_password = os.environ["AOS_PROBE_READER_PASSWORD"]
	importer_password = os.environ["AOS_PROBE_IMPORT_PASSWORD"]
	if stage == "seed":
		_must(
			_request(
				"PUT",
				"/photon",
				actor="importer",
				password=importer_password,
				body=b'{"settings":{"index":{"number_of_shards":1,"number_of_replicas":0}}}',
			),
			200,
			"restricted importer index creation",
		)
		_must(
			_request(
				"POST",
				"/_bulk",
				actor="importer",
				password=importer_password,
				body=BULK,
				content_type="application/x-ndjson",
			),
			200,
			"restricted importer bulk indexing",
		)
		_must(
			_request(
				"POST",
				"/photon/_refresh",
				actor="importer",
				password=importer_password,
				body=b"{}",
			),
			200,
			"restricted importer refresh",
		)
	elif stage == "verify":
		_verified_tls_negative_cases()
		_must(
			_request("GET", "/_cluster/health", actor="anonymous", password=None),
			401,
			"unauthenticated cluster health",
		)
		invalid_credential = f"invalid-{reader_password}"
		_must(
			_request("GET", "/_cluster/health", actor="reader", password=invalid_credential),
			401,
			"invalid reader password",
		)
		for method, route, body in (
			("GET", "/_cluster/health", None),
			("GET", "/photon/_mapping", None),
			("GET", "/photon/_stats", None),
			("POST", "/photon/_search", b'{"query":{"match_all":{}}}'),
			("POST", "/photon/_count", b'{"query":{"match_all":{}}}'),
			("POST", "/photon/_refresh", b"{}"),
		):
			_must(
				_request(method, route, actor="reader", password=reader_password, body=body),
				200,
				"restricted Photon serving operation",
			)
		for method, route, body in (
			("DELETE", "/photon", None),
			("POST", "/_bulk", BULK),
			("GET", "/_snapshot", None),
			("GET", "/_plugins/_security/api/roles", None),
			("PUT", "/other-index", b"{}"),
		):
			_must(
				_request(
					method,
					route,
					actor="reader",
					password=reader_password,
					body=body,
					content_type="application/x-ndjson" if route == "/_bulk" else "application/json",
				),
				403,
				"query identity denied operation",
			)
		for method, route in (
			("POST", "/photon/_search"),
			("DELETE", "/photon"),
			("PUT", "/other-index"),
			("GET", "/_plugins/_security/api/roles"),
		):
			_must(
				_request(
					method,
					route,
					actor="importer",
					password=importer_password,
					body=b'{"query":{"match_all":{}}}'
					if method == "POST"
					else b"{}"
					if method == "PUT"
					else None,
				),
				403,
				"import identity privilege boundary",
			)
	else:
		raise ValueError("unknown probe stage")
	return {
		"stage": stage,
		"security_plugin": "enabled",
		"tls_peer_trust_and_hostname": "verified" if stage == "verify" else "required",
		"role_separation": "verified" if stage == "verify" else "pending",
		"events": STATUS_EVENTS,
	}


def main() -> int:
	if os.environ.get("AOS_SECURITY_PROBE") != "YES":
		print("OpenSearch Security verification BLOCKED", file=sys.stderr)
		return 2
	if len(sys.argv) != 2 or sys.argv[1] not in {"seed", "verify"}:
		print("OpenSearch Security probe requires seed or verify stage", file=sys.stderr)
		return 2
	try:
		result = run(sys.argv[1])
	except (OSError, ValueError, KeyError, RuntimeError, urllib.error.URLError) as exc:
		print(f"OpenSearch Security probe BLOCKED ({type(exc).__name__})", file=sys.stderr)
		# Do not dump service responses or request/identity parameters.
		return 1
	print(json.dumps(result, sort_keys=True))
	return 0


if __name__ == "__main__":
	sys.exit(main())
