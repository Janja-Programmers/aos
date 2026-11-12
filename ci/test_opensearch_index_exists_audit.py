"""Offline denial-action audit sanitizer tests; never run a node in ordinary CI."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from classify_opensearch_index_exists_audit import (
	AuditDiagnosticFailure,
	main,
	observe,
	summarize,
)
from prepare_opensearch_security_probe import main as prepare_probe_main
from prepare_opensearch_security_probe import prepare

FAKE_READER_HASH = "$2y$12$" + "A" * 53
FAKE_IMPORTER_HASH = "$2y$12$" + "B" * 53


class TestIndexExistsAudit(unittest.TestCase):
	def setUp(self) -> None:
		self.tmp = tempfile.TemporaryDirectory()
		self.addCleanup(self.tmp.cleanup)
		self.log = Path(self.tmp.name) / "private-node.log"
		self.seed = Path(self.tmp.name) / "seed.json"
		self.write_seed(403, 403)

	def write_seed(self, before: int, after: int) -> None:
		operations = (
			("GET", "/_plugins/_security/authinfo", 200),
			("HEAD", "/photon", before),
			("PUT", "/photon", 200),
			("HEAD", "/photon", after),
			("POST", "/_bulk", 200),
			("POST", "/photon/_refresh", 200),
		)
		self.seed.write_text(
			json.dumps(
				{
					"stage": "seed",
					"importer_role_mapping_verified": True,
					"index_exists_before_create_http": before,
					"index_exists_after_create_http": after,
					"events": [
						{
							"actor": "importer",
							"method": method,
							"route": route,
							"status": status,
						}
						for method, route, status in operations
					],
				}
			),
			encoding="utf-8",
		)

	@staticmethod
	def denied(action: str, *, user: str = "aos-probe-importer") -> str:
		# Intentionally contains private marker fields. The sanitizer must
		# discard everything besides approved role, action and status.
		return "node-info " + json.dumps(
			{
				"audit_category": "MISSING_PRIVILEGES",
				"audit_request_layer": "TRANSPORT",
				"audit_request_effective_user": user,
				"audit_request_privilege": action,
				"audit_request_body": "sensitive-fixture-token",
				"audit_transport_headers": "sensitive-header-token",
				"audit_node_host_address": "sensitive-private-address",
			}
		)

	def test_exposes_only_fixed_privilege_and_bounded_count(self) -> None:
		self.log.write_text(
			"\n".join(
				[
					"startup not audit JSON",
					self.denied("indices:admin/get"),
					self.denied("indices:admin/get"),
				]
			),
			encoding="utf-8",
		)
		report = summarize(self.log, self.seed)
		self.assertEqual(
			report,
			{
				"stage": "standalone-index-exists-audit",
				"actor": "importer",
				"source": "transport_missing_privileges",
				"importer_role_mapping_verified": True,
				"index_exists_before_create_http": 403,
				"index_exists_after_create_http": 403,
				"missing_privileges": [{"action": "indices:admin/get", "count": 2}],
			},
		)
		encoded = json.dumps(report)
		for secret in ("sensitive-fixture-token", "sensitive-header-token", "sensitive-private-address"):
			self.assertNotIn(secret, encoded)

	def test_audit_json_after_non_audit_first_key_is_classified(self) -> None:
		# The disposable debug sink need not put an audit_* key first.
		first = {
			"log_level": "DEBUG",
			"audit_category": "MISSING_PRIVILEGES",
			"audit_request_layer": "TRANSPORT",
			"audit_request_effective_user": "aos-probe-importer",
			"audit_request_privilege": "indices:admin/get",
			"request_headers": "do-not-emit",
		}
		second = {
			"audit_category": "MISSING_PRIVILEGES",
			"audit_request_layer": "TRANSPORT",
			"audit_request_effective_user": "aos-probe-importer",
			"audit_request_privilege": "indices:admin/get",
		}
		self.log.write_text(
			"node debug " + json.dumps(first) + "\nnode debug " + json.dumps(second),
			encoding="utf-8",
		)
		self.assertEqual(
			summarize(self.log, self.seed)["missing_privileges"],
			[{"action": "indices:admin/get", "count": 2}],
		)
		shape = observe(self.log, self.seed)
		self.assertEqual(shape["audit_marker_lines"], 2)
		self.assertEqual(shape["parseable_json_audit_events"], 2)
		self.assertEqual(shape["importer_transport_missing_privileges"], 2)
		self.assertNotIn("do-not-emit", json.dumps(shape))

	def test_nested_audit_object_and_unrelated_prefix_are_bounded(self) -> None:
		first = {
			"audit_category": "MISSING_PRIVILEGES",
			"audit_request_layer": "TRANSPORT",
			"audit_request_effective_user": "aos-probe-importer",
			"audit_request_privilege": "indices:admin/exists",
		}
		self.log.write_text(
			'context {"not_audit":"a"} '
			+ json.dumps({"message": "debug", "audit": first})
			+ "\ncontext "
			+ json.dumps({"message": "debug", "audit": first}),
			encoding="utf-8",
		)
		self.assertEqual(
			summarize(self.log, self.seed)["missing_privileges"],
			[{"action": "indices:admin/exists", "count": 2}],
		)
		self.assertEqual(observe(self.log, self.seed)["parseable_json_audit_events"], 2)

	def test_embedded_json_keeps_unknown_action_and_other_user_fail_closed(self) -> None:
		unknown = {
			"log_level": "DEBUG",
			"audit_category": "MISSING_PRIVILEGES",
			"audit_request_layer": "TRANSPORT",
			"audit_request_effective_user": "aos-probe-importer",
			"audit_request_privilege": "indices:admin/private-unreviewed",
		}
		self.log.write_text(
			"debug " + json.dumps(unknown) + "\n" + self.denied("indices:admin/get"),
			encoding="utf-8",
		)
		with self.assertRaisesRegex(AuditDiagnosticFailure, "unapproved_or_missing_denial_action"):
			summarize(self.log, self.seed)
		self.assertEqual(observe(self.log, self.seed)["importer_missing_privileges_unapproved_action"], 1)
		unknown["audit_request_effective_user"] = "other-user"
		self.log.write_text("debug " + json.dumps(unknown), encoding="utf-8")
		with self.assertRaisesRegex(AuditDiagnosticFailure, "missing_transport_denial_audit"):
			summarize(self.log, self.seed)

	def test_escaped_json_string_does_not_impersonate_audit_event(self) -> None:
		embedded = self.denied("indices:admin/get")
		self.log.write_text(json.dumps({"message": embedded}), encoding="utf-8")
		self.assertEqual(observe(self.log, self.seed)["parseable_json_audit_events"], 0)
		with self.assertRaisesRegex(AuditDiagnosticFailure, "missing_transport_denial_audit"):
			summarize(self.log, self.seed)

	def test_original_exists_action_is_reported_not_assumed(self) -> None:
		self.log.write_text(
			self.denied("indices:admin/exists") + "\n" + self.denied("indices:admin/exists"),
			encoding="utf-8",
		)
		self.assertEqual(
			summarize(self.log, self.seed)["missing_privileges"],
			[{"action": "indices:admin/exists", "count": 2}],
		)

	def test_one_denial_after_creation_is_supported(self) -> None:
		self.write_seed(404, 403)
		self.log.write_text(self.denied("indices:admin/get"), encoding="utf-8")
		self.assertEqual(
			summarize(self.log, self.seed)["missing_privileges"],
			[{"action": "indices:admin/get", "count": 1}],
		)

	def test_no_denial_on_normal_404_and_200(self) -> None:
		self.write_seed(404, 200)
		self.log.write_text("node started\n", encoding="utf-8")
		self.assertEqual(summarize(self.log, self.seed)["missing_privileges"], [])

	def test_does_not_attribute_reader_or_other_request_to_importer(self) -> None:
		self.log.write_text(
			self.denied("indices:admin/get", user="aos-probe-reader"),
			encoding="utf-8",
		)
		with self.assertRaisesRegex(AuditDiagnosticFailure, "missing_transport_denial_audit"):
			summarize(self.log, self.seed)

	def test_unknown_privilege_and_incomplete_audit_fail_closed(self) -> None:
		self.log.write_text(self.denied("indices:admin/get"), encoding="utf-8")
		with self.assertRaisesRegex(AuditDiagnosticFailure, "incomplete_transport_denial_audit"):
			summarize(self.log, self.seed)
		self.log.write_text(
			self.denied("indices:admin/unknown-sensitive-action") + "\n" + self.denied("indices:admin/get"),
			encoding="utf-8",
		)
		with self.assertRaisesRegex(AuditDiagnosticFailure, "unapproved_or_missing_denial_action"):
			summarize(self.log, self.seed)

	def test_untrusted_seed_rejected_before_log_classification(self) -> None:
		self.log.write_text(self.denied("indices:admin/get"), encoding="utf-8")
		parsed = json.loads(self.seed.read_text(encoding="utf-8"))
		parsed["importer_role_mapping_verified"] = False
		self.seed.write_text(json.dumps(parsed), encoding="utf-8")
		with self.assertRaisesRegex(AuditDiagnosticFailure, "invalid_seed_evidence"):
			summarize(self.log, self.seed)

	def test_bounded_multiline_audit_frames_share_strict_authorization_gate(self) -> None:
		first = json.loads(self.denied("indices:admin/get").split("node-info ", 1)[1])
		second = json.loads(self.denied("indices:admin/exists").split("node-info ", 1)[1])
		self.log.write_text(
			"node-debug "
			+ json.dumps(first, indent=2)
			+ "\n"
			+ "node-debug "
			+ json.dumps({"log_level": "DEBUG", "audit": second}, indent=2),
			encoding="utf-8",
		)
		result = summarize(self.log, self.seed)
		self.assertEqual(
			result["missing_privileges"],
			[
				{"action": "indices:admin/exists", "count": 1},
				{"action": "indices:admin/get", "count": 1},
			],
		)
		counts = observe(self.log, self.seed)
		self.assertEqual(counts["multiline_audit_events"], 2)
		self.assertEqual(counts["unframed_audit_marker_lines"], 0)
		self.assertEqual(counts["invalid_multiline_frames"], 0)
		self.assertEqual(counts["parseable_json_audit_events"], 2)
		self.assertEqual(counts["importer_transport_missing_privileges"], 2)
		self.assertNotIn("sensitive-fixture-token", json.dumps(counts))

	def test_multiline_and_single_line_events_are_not_double_counted(self) -> None:
		first = json.loads(self.denied("indices:admin/get").split("node-info ", 1)[1])
		self.log.write_text(
			"node-debug " + json.dumps(first, indent=2) + "\n" + self.denied("indices:admin/get"),
			encoding="utf-8",
		)
		self.assertEqual(
			summarize(self.log, self.seed)["missing_privileges"],
			[{"action": "indices:admin/get", "count": 2}],
		)
		self.assertEqual(observe(self.log, self.seed)["multiline_audit_events"], 1)

	def test_multiline_unknown_action_and_other_user_remain_denied(self) -> None:
		other = json.loads(self.denied("indices:admin/private-unapproved").split("node-info ", 1)[1])
		self.log.write_text(
			json.dumps(other, indent=2) + "\n" + self.denied("indices:admin/get"), encoding="utf-8"
		)
		with self.assertRaisesRegex(AuditDiagnosticFailure, "unapproved_or_missing_denial_action"):
			summarize(self.log, self.seed)
		self.assertEqual(observe(self.log, self.seed)["importer_missing_privileges_unapproved_action"], 1)
		other["audit_request_effective_user"] = "aos-probe-reader"
		self.log.write_text(json.dumps(other, indent=2), encoding="utf-8")
		with self.assertRaisesRegex(AuditDiagnosticFailure, "missing_transport_denial_audit"):
			summarize(self.log, self.seed)

	def test_truncated_interleaved_and_stringified_frames_never_pass(self) -> None:
		first = json.loads(self.denied("indices:admin/get").split("node-info ", 1)[1])
		good = self.denied("indices:admin/get") + "\n" + self.denied("indices:admin/get")
		for damaged in (
			json.dumps(first, indent=2)[:-3],
			'{\n  "audit_category": "MISSING_PRIVILEGES",\n'
			'INFO another event\n  "audit_request_layer": "TRANSPORT"\n}',
			json.dumps({"debug_message": json.dumps(first)}, indent=2),
			"{\n" + "\n" * 65 + json.dumps(first, indent=2) + "\n}",
		):
			with self.subTest(damaged=damaged[:18]):
				self.log.write_text(damaged + "\n" + good, encoding="utf-8")
				# A two-event allowlist cannot override an additional malformed audit marker.
				if '"audit_category"' in damaged:
					with self.assertRaises(AuditDiagnosticFailure):
						summarize(self.log, self.seed)
				else:
					self.assertEqual(
						summarize(self.log, self.seed)["missing_privileges"],
						[{"action": "indices:admin/get", "count": 2}],
					)
				self.assertNotIn("sensitive-fixture-token", json.dumps(observe(self.log, self.seed)))

	def test_extra_importer_transport_denial_fails_closed(self) -> None:
		self.log.write_text("\n".join([self.denied("indices:admin/get")] * 3), encoding="utf-8")
		with self.assertRaisesRegex(AuditDiagnosticFailure, "unexpected_extra_transport_denial"):
			summarize(self.log, self.seed)

	def test_multiline_depth_and_byte_limits_fail_closed(self) -> None:
		obj = json.loads(self.denied("indices:admin/get").split("node-info ", 1)[1])
		too_deep = {"audit": obj}
		for _ in range(18):
			too_deep = {"audit": too_deep}
		oversized = '{\n  "audit_category": "' + ("x" * (64 * 1024)) + '"\n}'
		for damaged in (json.dumps(too_deep, indent=2), oversized):
			with self.subTest(len=len(damaged)):
				self.log.write_text(
					damaged
					+ "\n"
					+ self.denied("indices:admin/get")
					+ "\n"
					+ self.denied("indices:admin/get"),
					encoding="utf-8",
				)
				with self.assertRaises(AuditDiagnosticFailure):
					summarize(self.log, self.seed)

	def test_observation_is_count_only_even_with_private_audit_fields(self) -> None:
		self.log.write_text(
			"\n".join(
				[
					"private-token=never-disclose",
					self.denied("indices:admin/get"),
					self.denied("indices:admin/unknown-sensitive-action"),
					self.denied("indices:admin/get", user="private-other-user"),
					'debug {"audit_category":"FAILED_LOGIN","audit_request_layer":"REST","private":"token"}',
					'not-json {"audit_category":',
				]
			),
			encoding="utf-8",
		)
		report = observe(self.log, self.seed)
		self.assertEqual(
			report,
			{
				"stage": "disposable-audit-shape-observation",
				"index_exists_before_create_http": 403,
				"index_exists_after_create_http": 403,
				"audit_marker_lines": 5,
				"parseable_json_audit_events": 4,
				"transport_missing_privileges": 3,
				"importer_transport_missing_privileges": 2,
				"importer_missing_privileges_unapproved_action": 1,
				"audit_key_token_lines": 5,
				"plain_quoted_audit_key_lines": 5,
				"escaped_quoted_audit_key_lines": 0,
				"mapping_style_audit_key_lines": 0,
				"json_object_candidate_lines": 5,
				"decodable_json_object_lines": 4,
				"unrecognized_audit_key_lines": 1,
				"multiline_audit_events": 0,
				"unframed_audit_marker_lines": 1,
				"invalid_multiline_frames": 1,
			},
		)
		serialized = json.dumps(report, sort_keys=True)
		for private in (
			"private-token",
			"sensitive-fixture-token",
			"sensitive-header-token",
			"sensitive-private-address",
			"private-other-user",
			"indices:admin/unknown-sensitive-action",
		):
			self.assertNotIn(private, serialized)
		with self.assertRaisesRegex(AuditDiagnosticFailure, "unapproved_or_missing_denial_action"):
			summarize(self.log, self.seed)

	def test_format_observation_classifies_private_shapes_without_leaking(self) -> None:
		# Format hints cannot turn JSON wrapped in a string into an audit event.
		fixture_marker = "sensitive-raw-log-must-not-appear"
		self.log.write_text(
			"\n".join(
				(
					"debug audit_category=MISSING_PRIVILEGES " + fixture_marker,
					json.dumps({"message": self.denied("indices:admin/get") + fixture_marker}),
					'debug {"audit_category":',
					self.denied("indices:admin/get"),
				)
			),
			encoding="utf-8",
		)
		result = observe(self.log, self.seed)
		self.assertEqual(result["audit_key_token_lines"], 4)
		self.assertEqual(result["audit_marker_lines"], 2)
		self.assertEqual(result["plain_quoted_audit_key_lines"], 2)
		self.assertEqual(result["escaped_quoted_audit_key_lines"], 1)
		self.assertEqual(result["mapping_style_audit_key_lines"], 1)
		self.assertEqual(result["json_object_candidate_lines"], 3)
		self.assertEqual(result["decodable_json_object_lines"], 2)
		self.assertEqual(result["unrecognized_audit_key_lines"], 1)
		self.assertEqual(result["parseable_json_audit_events"], 1)
		self.assertNotIn(fixture_marker, json.dumps(result))
		self.assertNotIn("audit_request_privilege", json.dumps(result))
		with self.assertRaisesRegex(AuditDiagnosticFailure, "incomplete_transport_denial_audit"):
			summarize(self.log, self.seed)

	def test_observation_handles_non_string_action_without_releasing_it(self) -> None:
		event = {
			"audit_category": "MISSING_PRIVILEGES",
			"audit_request_layer": "TRANSPORT",
			"audit_request_effective_user": "aos-probe-importer",
			"audit_request_privilege": {"unapproved_field": "never-disclose"},
		}
		self.log.write_text(json.dumps(event) + "\n" + self.denied("indices:admin/get"), encoding="utf-8")
		result = observe(self.log, self.seed)
		self.assertEqual(result["importer_missing_privileges_unapproved_action"], 1)
		self.assertNotIn("never-disclose", json.dumps(result))
		with self.assertRaisesRegex(AuditDiagnosticFailure, "unapproved_or_missing_denial_action"):
			summarize(self.log, self.seed)

	def test_observation_exposes_missing_sink_without_altering_denial_gate(self) -> None:
		self.log.write_text("startup only\n", encoding="utf-8")
		report = observe(self.log, self.seed)
		self.assertEqual(report["parseable_json_audit_events"], 0)
		self.assertEqual(report["importer_transport_missing_privileges"], 0)
		with self.assertRaisesRegex(AuditDiagnosticFailure, "missing_transport_denial_audit"):
			summarize(self.log, self.seed)

	def test_observation_refuses_invalid_seed_and_oversized_private_log(self) -> None:
		self.log.write_text(self.denied("indices:admin/get"), encoding="utf-8")
		self.write_seed(200, 403)
		with self.assertRaisesRegex(AuditDiagnosticFailure, "invalid_seed_evidence"):
			observe(self.log, self.seed)
		self.write_seed(403, 403)
		self.log.write_text("x" * (4 * 1024 * 1024 + 1), encoding="utf-8")
		with self.assertRaisesRegex(AuditDiagnosticFailure, "missing_or_oversized_private_evidence"):
			observe(self.log, self.seed)

	def test_oversized_private_logs_fail_closed_without_echo(self) -> None:
		self.log.write_text("x" * (4 * 1024 * 1024 + 1), encoding="utf-8")
		with self.assertRaisesRegex(AuditDiagnosticFailure, "missing_or_oversized_private_evidence"):
			summarize(self.log, self.seed)

	def test_cli_refuses_no_opt_in(self) -> None:
		with (
			patch.dict(os.environ, {"AOS_SECURITY_PROBE_AUDIT": "NO"}),
			patch("sys.argv", ["classifier", str(self.log), str(self.seed)]),
		):
			self.assertEqual(main(), 2)

	def test_runner_keeps_raw_audit_private_and_real_photon_unmodified(self) -> None:
		root = Path(__file__).resolve().parents[1]
		standalone = (root / "ci/run-opensearch-security-probe.sh").read_text(encoding="utf-8")
		real_photon = (root / "ci/run-photon-authenticated-gateway-probe.sh").read_text(encoding="utf-8")
		for required in (
			"AOS_SECURITY_PROBE_AUDIT=YES",
			'AUDIT_RAW="$TEMP_ROOT/opensearch-security-audit-private.log"',
			'docker logs "$OPENSEARCH" >"$AUDIT_RAW" 2>&1',
			'>"$REPORT/audit-observation.json"',
			'"$ROOT/ci/classify_opensearch_index_exists_audit.py" --observe',
			'>"$REPORT/index-exists-audit.json"',
			'rm -f "$AUDIT_RAW"',
			"classify_opensearch_index_exists_audit.py",
		):
			self.assertIn(required, standalone)
		self.assertNotIn("AOS_SECURITY_PROBE_AUDIT=YES", real_photon)
		self.assertNotIn("classify_opensearch_index_exists_audit.py", real_photon)
		self.assertNotIn("python /probe/client.py seed", real_photon)
		self.assertNotIn('cp "$AUDIT_RAW"', standalone)
		self.assertNotIn('cat "$AUDIT_RAW"', standalone)
		self.assertIn('fail "sanitized index-exists transport audit unavailable"', standalone)

	def test_disposable_index_get_trial_is_explicit_and_only_importer_scoped(self) -> None:
		get_action = "\n        - indices:admin/get\n"
		for active in (False, True):
			with self.subTest(trial=active):
				folder = Path(self.tmp.name) / ("trial-get" if active else "baseline-get")
				prepare(
					folder,
					FAKE_READER_HASH,
					FAKE_IMPORTER_HASH,
					audit_diagnostic=True,
					importer_get_trial=active,
				)
				roles = (folder / "bootstrap/roles.yml").read_text(encoding="utf-8")
				query, importer = roles.split("aos_probe_import:", 1)
				self.assertNotIn(get_action, query)
				self.assertEqual(get_action in importer, active)
				self.assertIn("\n        - indices:admin/exists\n", importer)
				self.assertIn("index_patterns:\n        - photon\n", importer)
				self.assertNotIn("indices:admin/*", importer)
				self.assertNotIn("all_access", roles)
		with self.assertRaisesRegex(ValueError, "disposable audit experiment"):
			prepare(
				Path(self.tmp.name) / "forbidden-real-gateway",
				FAKE_READER_HASH,
				FAKE_IMPORTER_HASH,
				importer_get_trial=True,
			)

	def test_real_photon_gateway_trial_is_index_scoped_and_requires_separate_opt_in(self) -> None:
		folder = Path(self.tmp.name) / "real-photon-trial"
		prepare(
			folder,
			FAKE_READER_HASH,
			FAKE_IMPORTER_HASH,
			importer_get_trial=True,
			photon_gateway_trial=True,
		)
		roles = (folder / "bootstrap/roles.yml").read_text(encoding="utf-8")
		query, importer = roles.split("aos_probe_import:", 1)
		self.assertNotIn("\n        - indices:admin/get\n", query)
		self.assertEqual(importer.count("\n        - indices:admin/get\n"), 1)
		self.assertIn("index_patterns:\n        - photon\n", importer)
		self.assertNotIn("indices:admin/*", importer)
		self.assertNotIn("all_access", roles)
		self.assertFalse((folder / "bootstrap/audit.yml").exists())
		self.assertNotIn(
			"plugins.security.audit.type: debug",
			(folder / "node/opensearch.yml").read_text(encoding="utf-8"),
		)
		for kwargs in (
			{"photon_gateway_trial": True},
			{"importer_get_trial": True, "photon_gateway_trial": True, "audit_diagnostic": True},
		):
			with self.subTest(kwargs=kwargs):
				with self.assertRaises(ValueError):
					prepare(
						Path(self.tmp.name) / "rejected-gateway",
						FAKE_READER_HASH,
						FAKE_IMPORTER_HASH,
						**kwargs,
					)

	def test_gateway_trial_preparation_rejects_missing_runner_confirmation(self) -> None:
		root = Path(self.tmp.name) / "authz-material"
		with (
			patch.dict(
				os.environ,
				{
					"AOS_SECURITY_PROBE": "YES",
					"AOS_PHOTON_AUTH_IMPORT_GET_TRIAL": "YES",
					"AOS_PHOTON_AUTH_GATEWAY_CONFIRM": "NO",
					"GITHUB_ACTIONS": "true",
					"CI": "true",
					"GITHUB_REF": "refs/heads/main",
					"RUNNER_TEMP": self.tmp.name,
					"AOS_PROBE_READER_HASH": FAKE_READER_HASH,
					"AOS_PROBE_IMPORT_HASH": FAKE_IMPORTER_HASH,
				},
				clear=True,
			),
			patch("sys.argv", ["prepare", str(root)]),
		):
			self.assertEqual(prepare_probe_main(), 1)
		self.assertFalse(root.exists())

	def test_disposable_trial_is_absent_from_real_gateway_runner(self) -> None:
		root = Path(__file__).resolve().parents[1]
		standalone = (root / "ci/run-opensearch-security-probe.sh").read_text(encoding="utf-8")
		real_gateway = (root / "ci/run-photon-authenticated-gateway-probe.sh").read_text(encoding="utf-8")
		client = (root / "ci/opensearch_security_probe_client.py").read_text(encoding="utf-8")
		self.assertIn("AOS_SECURITY_PROBE_IMPORT_GET_TRIAL=YES", standalone)
		self.assertNotIn("AOS_SECURITY_PROBE_IMPORT_GET_TRIAL", real_gateway)
		self.assertIn("AOS_PHOTON_AUTH_IMPORT_GET_TRIAL=YES", real_gateway)
		self.assertIn("AOS_PHOTON_AUTH_GATEWAY_CONFIRM=YES", real_gateway)
		self.assertNotIn("AOS_SECURITY_PROBE_AUDIT=YES", real_gateway)
		self.assertIn('("HEAD", "/other-index")', client)
		self.assertIn('("POST", "/photon/_search")', client)
		self.assertIn('("HEAD", "/photon", actor="importer"', client)

	def test_generator_enables_audit_only_with_explicit_flag(self) -> None:
		for active in (False, True):
			with self.subTest(active=active):
				folder = Path(self.tmp.name) / ("enabled" if active else "disabled")
				prepare(folder, FAKE_READER_HASH, FAKE_IMPORTER_HASH, audit_diagnostic=active)
				config = (folder / "node/opensearch.yml").read_text(encoding="utf-8")
				audit_path = folder / "bootstrap/audit.yml"
				self.assertEqual(audit_path.exists(), active)
				self.assertEqual("plugins.security.audit.type: debug" in config, active)
				if active:
					audit = audit_path.read_text(encoding="utf-8")
					self.assertIn("enable_transport: true", audit)
					self.assertIn("log_request_body: false", audit)
					self.assertIn("resolve_indices: false", audit)
					self.assertIn("enabled: false", audit)


if __name__ == "__main__":
	unittest.main()
