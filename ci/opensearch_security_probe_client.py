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
# Only fixed booleans leave the OpenSearch authinfo response; never expose user
# attributes, peer addresses, all role names, or upstream response bodies.
ROLE_AUDIT: dict[str, bool] = {}
AUTHINFO_ROUTE = "/_plugins/_security/authinfo"
AUTHINFO_LIMIT = 16 * 1024
# These are fixed source-controlled check labels. Never print server exceptions,
# request payloads, raw response bodies, URLs or credential-bearing headers.
SAFE_CHECK_LABELS = {
	"restricted importer index creation": "import_index_create",
	"restricted importer bulk indexing": "import_bulk_index",
	"restricted importer refresh": "import_refresh",
	"unauthenticated cluster health": "unauthenticated_health",
	"invalid reader credential": "invalid_reader_authentication",
	"restricted Photon serving operation": "serving_operation",
	"query identity denied operation": "query_forbidden_operation",
	"import identity privilege boundary": "importer_forbidden_operation",
	"synthetic bulk indexing had document failures": "bulk_document_errors",
	"synthetic document was not visible": "count_not_visible",
	"invalid synthetic OpenSearch response JSON": "malformed_synthetic_response",
	"invalid importer authinfo": "invalid_importer_authinfo",
	"importer authinfo request": "importer_authinfo_http",
	"importer role mapping": "importer_role_mapping",
	"pre-create index existence response": "precreate_exists_http",
	"post-create index existence response": "postcreate_exists_http",
}
SAFE_ACTORS = frozenset({"reader", "importer", "anonymous"})
SAFE_METHODS = frozenset({"GET", "HEAD", "POST", "PUT", "DELETE"})


class ProbeCheckFailure(RuntimeError):
	"""Typed failure with no untrusted exception or server text."""

	def __init__(self, check: str, expected: int | None = None, actual: int | None = None) -> None:
		super().__init__("disposable OpenSearch check failed")
		self.check = SAFE_CHECK_LABELS.get(check, "unclassified")
		self.expected = expected if isinstance(expected, int) and 100 <= expected <= 599 else None
		self.actual = actual if isinstance(actual, int) and 100 <= actual <= 599 else None


def safe_failure_report(stage: str, failure: ProbeCheckFailure) -> str:
	"""Emit fixed operation metadata and HTTP status only, even on failure."""
	last = STATUS_EVENTS[-1] if STATUS_EVENTS else {}
	route = last.get("route")
	actor = last.get("actor")
	method = last.get("method")
	report = {
		"stage": stage if stage in {"seed", "verify"} else "unclassified",
		"check": failure.check,
		"actor": actor if actor in SAFE_ACTORS else "unclassified",
		"method": method if method in SAFE_METHODS else "unclassified",
		"route": route if route in ROUTES else "unclassified",
	}
	if failure.expected is not None:
		report["expected_http"] = failure.expected
	if failure.actual is not None:
		report["actual_http"] = failure.actual
	return json.dumps(report, sort_keys=True)


ROUTES = frozenset(
	{
		"/",
		"/_cluster/health",
		"/photon",
		"/_plugins/_security/authinfo",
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


def _summarize_importer_roles(payload: bytes) -> dict[str, bool]:
	"""Validate the fixed identity/role contract without copying untrusted names."""
	try:
		if len(payload) > AUTHINFO_LIMIT:
			raise ValueError("oversized authinfo")
		document = json.loads(payload)
		if not isinstance(document, dict):
			raise ValueError("invalid authinfo object")
		roles = document.get("roles")
		if not isinstance(roles, list) or len(roles) > 64 or any(not isinstance(role, str) for role in roles):
			raise ValueError("invalid roles")
	except (ValueError, UnicodeError) as exc:
		raise ProbeCheckFailure("invalid importer authinfo") from exc
	return {
		"correct_importer_identity": document.get("user_name") == "aos-probe-importer",
		"importer_role_present": "aos_probe_import" in roles,
		"query_role_absent": "aos_probe_query" not in roles,
		"admin_roles_absent": not bool({"all_access", "security_rest_api_access"} & set(roles)),
	}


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
	if path == AUTHINFO_ROUTE and (
		method != "GET" or actor != "importer" or password is None or body is not None
	):
		raise ValueError("invalid importer authentication diagnostic request")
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
			STATUS_EVENTS.append({"actor": actor, "method": method, "route": path, "status": status})
			if status == 200 and path == AUTHINFO_ROUTE:
				ROLE_AUDIT.clear()
				ROLE_AUDIT.update(_summarize_importer_roles(response.read(AUTHINFO_LIMIT + 1)))
			if status == 200 and path in {"/_bulk", "/photon/_count"}:
				try:
					data = json.loads(response.read(1024 * 1024))
				except (json.JSONDecodeError, UnicodeDecodeError) as exc:
					raise ProbeCheckFailure("invalid synthetic OpenSearch response JSON") from exc
				if not isinstance(data, dict):
					raise ProbeCheckFailure("invalid synthetic OpenSearch response JSON")
				if path == "/_bulk" and data.get("errors") is not False:
					raise ProbeCheckFailure("synthetic bulk indexing had document failures")
				if path == "/photon/_count" and data.get("count", 0) < 1:
					raise ProbeCheckFailure("synthetic document was not visible")
	except urllib.error.HTTPError as exc:
		status = exc.code
		exc.close()
		STATUS_EVENTS.append({"actor": actor, "method": method, "route": path, "status": status})
	return status


def _must(actual: int, expected: int, label: str) -> None:
	if actual != expected:
		# Exact fixed label plus numeric status is sufficient failure evidence.
		raise ProbeCheckFailure(label, expected, actual)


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
	if stage == "head":
		# Inspect the real, still-absent Photon index using exactly the same
		# scoped importer identity and verified TLS client as the seed probe.
		# A 403 is evidence, NOT permission to create or widen any role.
		status = _request(
			"HEAD",
			"/photon",
			actor="importer",
			password=os.environ["AOS_PROBE_IMPORT_PASSWORD"],
		)
		if type(status) is not int or not 100 <= status <= 599:
			raise ValueError("invalid direct importer status")
		return {
			"stage": "head",
			"actor": "importer",
			"method": "HEAD",
			"route": "/photon",
			"http_status": status,
			"status_class": f"{status // 100}xx",
			"tls_peer_trust_and_hostname": "verified",
		}
	reader_password = os.environ["AOS_PROBE_READER_PASSWORD"]
	importer_password = os.environ["AOS_PROBE_IMPORT_PASSWORD"]
	if stage == "seed":
		# This stage runs only against an isolated, fresh Security-enabled node.
		# Inspect the *effective* importer identity before any index writes.
		ROLE_AUDIT.clear()
		_must(
			_request(
				"GET",
				AUTHINFO_ROUTE,
				actor="importer",
				password=importer_password,
			),
			200,
			"importer authinfo request",
		)
		if ROLE_AUDIT != {
			"correct_importer_identity": True,
			"importer_role_present": True,
			"query_role_absent": True,
			"admin_roles_absent": True,
		}:
			raise ProbeCheckFailure("importer role mapping")
		precreate_exists = _request("HEAD", "/photon", actor="importer", password=importer_password)
		if precreate_exists not in {403, 404}:
			raise ProbeCheckFailure("pre-create index existence response", 404, precreate_exists)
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
		# The existing synthetic index creation is the ONLY test write before
		# this second HEAD. No real Photon process shares this disposable node.
		postcreate_exists = _request("HEAD", "/photon", actor="importer", password=importer_password)
		if postcreate_exists not in {200, 403}:
			raise ProbeCheckFailure("post-create index existence response", 200, postcreate_exists)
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
		# This shared verify stage runs after synthetic OR real Photon import.
		# Prove a granted HEAD sees the now-existing scoped index, while the
		# importer still cannot search, delete, enumerate other indices or
		# administer Security roles.
		_must(
			_request("HEAD", "/photon", actor="importer", password=importer_password),
			200,
			"post-create index existence response",
		)
		_must(
			_request("GET", "/_cluster/health", actor="anonymous", password=None),
			401,
			"unauthenticated cluster health",
		)
		invalid_credential = f"invalid-{reader_password}"
		_must(
			_request("GET", "/_cluster/health", actor="reader", password=invalid_credential),
			401,
			"invalid reader credential",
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
			("HEAD", "/other-index"),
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
		**(
			{
				"importer_role_mapping_verified": all(ROLE_AUDIT.values()),
				"index_exists_before_create_http": precreate_exists,
				"index_exists_after_create_http": postcreate_exists,
			}
			if stage == "seed"
			else {}
		),
		"security_plugin": "enabled",
		"tls_peer_trust_and_hostname": "verified" if stage == "verify" else "required",
		"role_separation": "verified" if stage == "verify" else "pending",
		"events": STATUS_EVENTS,
	}


def main() -> int:
	if os.environ.get("AOS_SECURITY_PROBE") != "YES":
		print("OpenSearch Security verification BLOCKED", file=sys.stderr)
		return 2
	if len(sys.argv) != 2 or sys.argv[1] not in {"seed", "verify", "head"}:
		print("OpenSearch Security probe requires seed, verify or head stage", file=sys.stderr)
		return 2
	try:
		result = run(sys.argv[1])
	except ProbeCheckFailure as exc:
		# Only fixed operation templates and status codes enter GitHub logs.
		print("security_probe_failure=" + safe_failure_report(sys.argv[1], exc), file=sys.stderr)
		return 1
	except (OSError, ValueError, KeyError, RuntimeError, urllib.error.URLError) as exc:
		print(f"OpenSearch Security probe BLOCKED ({type(exc).__name__})", file=sys.stderr)
		# Do not dump service responses or request/identity parameters.
		return 1
	print(json.dumps(result, sort_keys=True))
	return 0


if __name__ == "__main__":
	sys.exit(main())
