"""Sanitize disposable Security transport-denial audit; never publish raw node logs.

Only the standalone opt-in runner may call this classifier. Audit events may
contain users, IP addresses, headers or request content: drop every field
except a source-approved transport privilege and a bounded count.
"""

from __future__ import annotations

import collections
import json
import os
import re
import sys
from pathlib import Path

MAX_RAW_BYTES = 4 * 1024 * 1024
MAX_SEED_BYTES = 16 * 1024
MAX_EVENTS = 256
# Never echo a privilege received from the node unless the string is explicitly
# source-approved. If a different action is observed, fail closed and investigate
# in another reviewed diagnostic increment, without releasing raw logs.
SAFE_PRIVILEGES = frozenset(
	{
		"indices:admin/exists",
		"indices:admin/exists[s]",
		"indices:admin/get",
		"indices:admin/get[s]",
	}
)
# Debug audit events can be embedded in a log envelope whose first JSON
# field does not begin with audit_. Read only bounded JSON-object candidates.
JSON_OBJECT_START = re.compile(r'\{(?=\s*")')
MAP_STYLE_AUDIT_KEY = re.compile(r'(?<![A-Za-z0-9_])audit_category\s*=')
MAX_JSON_CANDIDATES_PER_LINE = 24
HEAD = ("HEAD", "/photon")
SEED_SEQUENCE = (
	("GET", "/_plugins/_security/authinfo"),
	HEAD,
	("PUT", "/photon"),
	HEAD,
	("POST", "/_bulk"),
	("POST", "/photon/_refresh"),
)


class AuditDiagnosticFailure(ValueError):
	"""Only a fixed source-controlled failure category enters CI logs."""


def _read_file(path: Path, limit: int) -> str:
	try:
		if path.is_symlink() or not path.is_file() or not 0 < path.stat().st_size <= limit:
			raise AuditDiagnosticFailure("missing_or_oversized_private_evidence")
		return path.read_text(encoding="utf-8")
	except (OSError, UnicodeError) as exc:
		raise AuditDiagnosticFailure("unreadable_private_evidence") from exc


def _seed_statuses(path: Path) -> tuple[int, int]:
	try:
		seed = json.loads(_read_file(path, MAX_SEED_BYTES))
	except (ValueError, TypeError) as exc:
		raise AuditDiagnosticFailure("invalid_seed_evidence") from exc
	if (
		not isinstance(seed, dict)
		or seed.get("stage") != "seed"
		or seed.get("importer_role_mapping_verified") is not True
		or not isinstance(seed.get("events"), list)
		or len(seed["events"]) != len(SEED_SEQUENCE)
	):
		raise AuditDiagnosticFailure("invalid_seed_evidence")
	for event, (method, route) in zip(seed["events"], SEED_SEQUENCE, strict=True):
		if (
			not isinstance(event, dict)
			or event.get("actor") != "importer"
			or event.get("method") != method
			or event.get("route") != route
			or type(event.get("status")) is not int
		):
			raise AuditDiagnosticFailure("invalid_seed_evidence")
	before = seed.get("index_exists_before_create_http")
	after = seed.get("index_exists_after_create_http")
	if (
		type(before) is not int
		or before not in (403, 404)
		or type(after) is not int
		or after not in (200, 403)
		or seed["events"][1]["status"] != before
		or seed["events"][3]["status"] != after
		or any(seed["events"][i]["status"] != 200 for i in (0, 2, 4, 5))
	):
		raise AuditDiagnosticFailure("invalid_seed_evidence")
	return before, after


def _extract_audit_event(line: str) -> dict | None:
	"""Decode an audit JSON object within a log envelope; never return raw text.

	The old parser assumed audit_* was the first JSON key. A debug sink may
	prepend non-audit fields or wrap audit JSON in an outer object. Check a
	bounded set of JSON-object starts and take at most one event per log line.
	"""
	if '"audit_category"' not in line:
		return None
	decoder = json.JSONDecoder()
	for index, candidate in enumerate(JSON_OBJECT_START.finditer(line)):
		if index >= MAX_JSON_CANDIDATES_PER_LINE:
			break
		try:
			event, _ = decoder.raw_decode(line[candidate.start() :])
		except TypeError, ValueError:
			continue
		if isinstance(event, dict) and "audit_category" in event:
			return event
	return None


def _audit_events(raw: str) -> list[dict]:
	result = []
	for line in raw.splitlines():
		event = _extract_audit_event(line)
		if event is None:
			continue
		if (
			event.get("audit_category") != "MISSING_PRIVILEGES"
			or event.get("audit_request_layer") != "TRANSPORT"
			or event.get("audit_request_effective_user") != "aos-probe-importer"
		):
			continue
		result.append(event)
		if len(result) > MAX_EVENTS:
			raise AuditDiagnosticFailure("too_many_importer_denials")
	return result


def _audit_format_flags(line: str) -> tuple[bool, bool]:
	"""Report bounded syntax evidence, without returning values from node logs."""
	decoder = json.JSONDecoder()
	candidate_found = False
	object_decoded = False
	for index, candidate in enumerate(JSON_OBJECT_START.finditer(line)):
		if index >= MAX_JSON_CANDIDATES_PER_LINE:
			break
		candidate_found = True
		try:
			value, _ = decoder.raw_decode(line[candidate.start() :])
		except (TypeError, ValueError):
			continue
		if isinstance(value, dict):
			object_decoded = True
			break
	return candidate_found, object_decoded


def observe(private_log: Path, seed_path: Path) -> dict:
	"""Report bounded audit *shape* counters, never identities or raw actions.

	An empty/unsupported debug sink must remain a failure in summarize().
	This opt-in sidecar only distinguishes logging from parsing/correlation.
	"""
	before, after = _seed_statuses(seed_path)
	raw = _read_file(private_log, MAX_RAW_BYTES)
	counts = {
		"audit_marker_lines": 0,
		"parseable_json_audit_events": 0,
		"transport_missing_privileges": 0,
		"importer_transport_missing_privileges": 0,
		"importer_missing_privileges_unapproved_action": 0,
		"audit_key_token_lines": 0,
		"plain_quoted_audit_key_lines": 0,
		"escaped_quoted_audit_key_lines": 0,
		"mapping_style_audit_key_lines": 0,
		"json_object_candidate_lines": 0,
		"decodable_json_object_lines": 0,
		"unrecognized_audit_key_lines": 0,
	}
	for line in raw.splitlines():
		has_audit_token = "audit_category" in line
		if has_audit_token:
			counts["audit_key_token_lines"] += 1
			if '"audit_category"' in line:
				counts["audit_marker_lines"] += 1
				counts["plain_quoted_audit_key_lines"] += 1
			if '\\"audit_category\\"' in line:
				counts["escaped_quoted_audit_key_lines"] += 1
			if MAP_STYLE_AUDIT_KEY.search(line):
				counts["mapping_style_audit_key_lines"] += 1
			candidate_found, object_decoded = _audit_format_flags(line)
			if candidate_found:
				counts["json_object_candidate_lines"] += 1
			if object_decoded:
				counts["decodable_json_object_lines"] += 1
		event = _extract_audit_event(line)
		if event is None:
			if has_audit_token:
				counts["unrecognized_audit_key_lines"] += 1
			continue
		counts["parseable_json_audit_events"] += 1
		if (
			event.get("audit_category") != "MISSING_PRIVILEGES"
			or event.get("audit_request_layer") != "TRANSPORT"
		):
			continue
		counts["transport_missing_privileges"] += 1
		if event.get("audit_request_effective_user") != "aos-probe-importer":
			continue
		counts["importer_transport_missing_privileges"] += 1
		privilege = event.get("audit_request_privilege")
		if not isinstance(privilege, str) or privilege not in SAFE_PRIVILEGES:
			counts["importer_missing_privileges_unapproved_action"] += 1
	return {
		"stage": "disposable-audit-shape-observation",
		"index_exists_before_create_http": before,
		"index_exists_after_create_http": after,
		# Synthetic probe only; cap counts to avoid unbounded disclosure.
		**{name: min(count, MAX_EVENTS) for name, count in counts.items()},
	}


def summarize(private_log: Path, seed_path: Path) -> dict:
	before, after = _seed_statuses(seed_path)
	audit = _audit_events(_read_file(private_log, MAX_RAW_BYTES))
	# Only the seed phase has run when the caller captures these logs. The
	# authenticated importer has exactly two denied HEAD requests; create,
	# bulk and refresh succeeded, so their permissions are not missing.
	expected_denials = (before == 403) + (after == 403)
	if expected_denials == 0 and audit:
		raise AuditDiagnosticFailure("unexpected_importer_audit_denial")
	if expected_denials > 0 and not audit:
		raise AuditDiagnosticFailure("missing_transport_denial_audit")
	if len(audit) < expected_denials:
		raise AuditDiagnosticFailure("incomplete_transport_denial_audit")
	privileges = collections.Counter()
	for event in audit:
		privilege = event.get("audit_request_privilege")
		if not isinstance(privilege, str) or privilege not in SAFE_PRIVILEGES:
			raise AuditDiagnosticFailure("unapproved_or_missing_denial_action")
		privileges[privilege] += 1
	return {
		"stage": "standalone-index-exists-audit",
		"actor": "importer",
		"source": "transport_missing_privileges",
		"importer_role_mapping_verified": True,
		"index_exists_before_create_http": before,
		"index_exists_after_create_http": after,
		"missing_privileges": [
			{"action": action, "count": count} for action, count in sorted(privileges.items())
		],
	}


def main() -> int:
	if os.environ.get("AOS_SECURITY_PROBE_AUDIT") != "YES":
		print("audit_diagnostic_failure=opt_in_required", file=sys.stderr)
		return 2
	observation_only = len(sys.argv) == 4 and sys.argv[1] == "--observe"
	if not observation_only and len(sys.argv) != 3:
		print("audit_diagnostic_failure=invalid_arguments", file=sys.stderr)
		return 2
	try:
		report = (
			observe(Path(sys.argv[2]), Path(sys.argv[3]))
			if observation_only
			else summarize(Path(sys.argv[1]), Path(sys.argv[2]))
		)
	except AuditDiagnosticFailure as exc:
		print(f"audit_diagnostic_failure={exc}", file=sys.stderr)
		return 1
	# Fixed keys, bounded numeric data, and source-approved transport actions only.
	print(json.dumps(report, sort_keys=True))
	return 0


if __name__ == "__main__":
	sys.exit(main())
