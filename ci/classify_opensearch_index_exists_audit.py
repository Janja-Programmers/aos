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
MAP_STYLE_AUDIT_KEY = re.compile(r"(?<![A-Za-z0-9_])audit_category\s*=")
MAX_JSON_CANDIDATES_PER_LINE = 24
# Only a single syntactically complete JSON object may cross log lines.
# These hard caps also bound attacker-controlled debug-log input.
MULTILINE_OBJECT_START = re.compile(r'\{(?=\s*(?:"|$))')
MAX_MULTILINE_LINES = 64
MAX_MULTILINE_BYTES = 64 * 1024
MAX_JSON_DEPTH = 16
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


def _json_frame_end(text: str, start: int) -> tuple[str, int]:
	"""Find an entire JSON-like object without treating braces in strings as framing."""
	stack: list[str] = []
	quoted = False
	escaped = False
	for pos in range(start, len(text)):
		char = text[pos]
		if quoted:
			if escaped:
				escaped = False
			elif char == "\\":
				escaped = True
			elif char == '"':
				quoted = False
			continue
		if char == '"':
			quoted = True
		elif char in "{[":
			stack.append(char)
			if len(stack) > MAX_JSON_DEPTH:
				return "invalid", -1
		elif char in "}]":
			if not stack or stack.pop() != ("{" if char == "}" else "["):
				return "invalid", -1
			if not stack:
				return "complete", pos + 1
	return "incomplete", -1


def _collect_audit_records(raw: str) -> tuple[list[dict], int, int, int]:
	"""Reassemble bounded JSON frames; account for unframed or invalid records.

	Every malformed candidate remains a strict authorization blocker even if a
	later nested object superficially resembles a valid importer-denial event.
	No private event body or unknown action is returned by observe().
	"""
	lines = raw.splitlines()
	records: list[dict] = []
	covered_marker_lines: set[int] = set()
	multiline_count = 0
	invalid_frames = 0
	index = 0
	while index < len(lines):
		line = lines[index]
		event = _extract_audit_event(line)
		if event is not None:
			records.append(event)
			if len(records) > MAX_EVENTS:
				raise AuditDiagnosticFailure("too_many_audit_records")
			covered_marker_lines.add(index)
			index += 1
			continue
		end_index = None
		for candidate in list(MULTILINE_OBJECT_START.finditer(line))[:MAX_JSON_CANDIDATES_PER_LINE]:
			state, _ = _json_frame_end(line, candidate.start())
			if state != "incomplete":
				continue
			frame = line[candidate.start() :]
			completed = False
			damaged = False
			for next_index in range(index + 1, min(len(lines), index + MAX_MULTILINE_LINES)):
				frame += "\n" + lines[next_index]
				if len(frame.encode("utf-8")) > MAX_MULTILINE_BYTES:
					damaged = True
					break
				state, end = _json_frame_end(frame, 0)
				if state == "invalid":
					damaged = True
					break
				if state == "complete":
					completed = True
					if frame[end:].strip():
						damaged = True
					else:
						event = _extract_audit_event(frame[:end])
						if event is not None:
							records.append(event)
							multiline_count += 1
							covered_marker_lines.update(
								i for i in range(index, next_index + 1) if '"audit_category"' in lines[i]
							)
							end_index = next_index
					break
			if not completed:
				damaged = True
			if damaged:
				invalid_frames += 1
			if end_index is not None or completed:
				break
		index = end_index + 1 if end_index is not None else index + 1
	unframed = sum(
		1 for i, line in enumerate(lines) if '"audit_category"' in line and i not in covered_marker_lines
	)
	return records, multiline_count, unframed, invalid_frames


def _audit_events(events: list[dict]) -> list[dict]:
	result = []
	for event in events:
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
		except TypeError, ValueError:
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
	records, multiline_count, unframed, invalid_frames = _collect_audit_records(raw)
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
		"unframed_audit_marker_lines": min(unframed, MAX_EVENTS),
		"multiline_audit_events": min(multiline_count, MAX_EVENTS),
		"invalid_multiline_frames": min(invalid_frames, MAX_EVENTS),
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
	counts["unrecognized_audit_key_lines"] = min(unframed, MAX_EVENTS)
	for event in records:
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
	all_events, _, unframed, invalid_frames = _collect_audit_records(_read_file(private_log, MAX_RAW_BYTES))
	audit = _audit_events(all_events)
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
	if len(audit) > expected_denials:
		raise AuditDiagnosticFailure("unexpected_extra_transport_denial")
	if unframed or invalid_frames:
		raise AuditDiagnosticFailure("incomplete_or_ambiguous_audit_frame")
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
