"""Offline startup A/B and sanitized Docker-state classification tests."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from classify_opensearch_startup import StartupDiagnosticFailure, classify
from prepare_opensearch_security_probe import prepare

ROOT = Path(__file__).resolve().parents[1]
FAKE_READER_HASH = "$2y$12$" + "A" * 53
FAKE_IMPORTER_HASH = "$2y$12$" + "B" * 53


class TestDisposableStartupDiagnostics(unittest.TestCase):
	def setUp(self) -> None:
		self.tmp = tempfile.TemporaryDirectory()
		self.addCleanup(self.tmp.cleanup)
		self.folder = Path(self.tmp.name)
		self.state_path = self.folder / "private-state.json"
		self.log_path = self.folder / "private-node.log"

	@staticmethod
	def state(*, running: bool = False, oom: bool = False, code: int = 1) -> dict:
		return {
			"Running": running,
			"OOMKilled": oom,
			"ExitCode": code,
			"Error": "private-untrusted-docker-error",
			"Pid": 16243,
			"StartedAt": "private-host-timestamp",
		}

	def test_four_configs_differ_only_by_explicit_audit_settings(self) -> None:
		folder = self.folder / "audit-material"
		prepare(folder, FAKE_READER_HASH, FAKE_IMPORTER_HASH, audit_diagnostic=True)
		baseline = (folder / "node/opensearch-baseline.yml").read_text(encoding="utf-8")
		debug_only = (folder / "node/opensearch-debug-only.yml").read_text(encoding="utf-8")
		pool_only = (folder / "node/opensearch-pool-only.yml").read_text(encoding="utf-8")
		audit = (folder / "node/opensearch.yml").read_text(encoding="utf-8")
		debug_setting = "plugins.security.audit.type: debug\\n"
		pool_setting = "plugins.security.audit.threadpool.size: 0\\n"
		self.assertEqual(debug_only, baseline + debug_setting)
		self.assertEqual(pool_only, baseline + pool_setting)
		self.assertEqual(audit, baseline + debug_setting + pool_setting)
		self.assertIn("plugins.security.ssl.http.enabled: true", baseline)
		self.assertIn("plugins.security.ssl.http.clientauth_mode: OPTIONAL", baseline)
		self.assertNotIn("plugins.security.disabled", audit)
		self.assertNotIn("plugins.security.audit.type", baseline)
		self.assertNotIn("plugins.security.audit.threadpool.size", baseline)
		self.assertTrue((folder / "bootstrap/audit.yml").is_file())

	def test_real_photon_default_does_not_create_baseline_or_audit_config(self) -> None:
		folder = self.folder / "default-material"
		prepare(folder, FAKE_READER_HASH, FAKE_IMPORTER_HASH)
		self.assertFalse((folder / "node/opensearch-baseline.yml").exists())
		self.assertFalse((folder / "node/opensearch-debug-only.yml").exists())
		self.assertFalse((folder / "node/opensearch-pool-only.yml").exists())
		self.assertFalse((folder / "bootstrap/audit.yml").exists())
		self.assertNotIn(
			"plugins.security.audit.type",
			(folder / "node/opensearch.yml").read_text(encoding="utf-8"),
		)

	def test_ready_baseline_and_audit_report_only_boolean_and_fixed_keys(self) -> None:
		for variant in ("baseline", "debug-only", "pool-only", "audit"):
			with self.subTest(variant=variant):
				report = classify(
					self.state(running=True, code=0),
					"private-tls-log with synthetic-secret-token",
					variant=variant,
					tls_ready=True,
				)
				self.assertEqual(
					report,
					{
						"stage": "disposable-opensearch-startup",
						"variant": variant,
						"tls_ready": True,
						"container_running": True,
						"oom_killed": False,
						"exit_code": None,
						"failure_category": "none",
					},
				)
				self.assertNotIn("synthetic-secret-token", json.dumps(report))

	def test_startup_errors_only_emit_fixed_allowlisted_categories(self) -> None:
		for raw, expected in (
			("unknown setting [plugins.security.audit.threadpool.size]", "audit_setting_rejected"),
			("Exception in audit subsystem, private token=secret", "audit_initialization_failure"),
			("Failed to load settings", "configuration_rejected"),
			("InvalidKeySpecException", "private_key_material_failure"),
			("SSLHandshakeException", "tls_certificate_failure"),
			("Could not create the Java Virtual Machine", "jvm_startup_failure"),
			("private unrecognized startup failure", "container_exited_unclassified"),
		):
			with self.subTest(expected=expected):
				result = classify(self.state(), raw, variant="audit", tls_ready=False)
				self.assertEqual(result["failure_category"], expected)
				self.assertEqual(result["exit_code"], 1)
				self.assertNotIn("secret", json.dumps(result))
		self.assertEqual(
			classify(self.state(oom=True, code=137), "untrusted", variant="audit", tls_ready=False)[
				"failure_category"
			],
			"container_oom_killed",
		)
		self.assertEqual(
			classify(self.state(code=137), "untrusted", variant="audit", tls_ready=False)["failure_category"],
			"container_sigkill",
		)

	def test_still_running_without_tls_does_not_claim_node_crash(self) -> None:
		result = classify(self.state(running=True, code=0), "", variant="audit", tls_ready=False)
		self.assertEqual(result["failure_category"], "tls_not_ready_while_running")
		self.assertIsNone(result["exit_code"])

	def test_invalid_or_inconsistent_docker_states_fail_closed(self) -> None:
		for state, ready in (
			({}, False),
			([], False),
			(self.state(running=False), True),
			(self.state(running=True, oom=True), True),
			({**self.state(), "ExitCode": True}, False),
			({**self.state(), "Running": "false"}, False),
			({**self.state(), "ExitCode": 300}, False),
		):
			with self.subTest(state=str(state), ready=ready):
				with self.assertRaises(StartupDiagnosticFailure):
					classify(state, "untrusted", variant="audit", tls_ready=ready)
		with self.assertRaises(StartupDiagnosticFailure):
			classify(self.state(), "", variant="production", tls_ready=False)

	def test_cli_rejects_nonrunner_or_symlink_paths_without_exposing_input(self) -> None:
		self.state_path.write_text(json.dumps(self.state()), encoding="utf-8")
		self.log_path.write_text("private-secret log", encoding="utf-8")
		runner = self.folder / "runner"
		runner.mkdir()
		env = {
			**os.environ,
			"AOS_SECURITY_PROBE_STARTUP": "YES",
			"RUNNER_TEMP": str(runner),
		}
		result = subprocess.run(
			[
				sys.executable,
				str(ROOT / "ci/classify_opensearch_startup.py"),
				"audit",
				"failed",
				str(self.state_path),
				str(self.log_path),
			],
			capture_output=True,
			text=True,
			env=env,
			timeout=10,
			check=False,
		)
		self.assertNotEqual(result.returncode, 0)
		self.assertEqual(result.stdout, "")
		self.assertNotIn("private-secret", result.stderr)

	def test_cli_accepts_only_runner_temp_private_inputs(self) -> None:
		self.state_path.write_text(json.dumps(self.state()), encoding="utf-8")
		self.log_path.write_text("unknown setting [plugins.security.audit.type]", encoding="utf-8")
		env = {**os.environ, "AOS_SECURITY_PROBE_STARTUP": "YES", "RUNNER_TEMP": self.tmp.name}
		result = subprocess.run(
			[
				sys.executable,
				str(ROOT / "ci/classify_opensearch_startup.py"),
				"audit",
				"failed",
				str(self.state_path),
				str(self.log_path),
			],
			capture_output=True,
			text=True,
			env=env,
			timeout=10,
			check=False,
		)
		self.assertEqual(result.returncode, 0, result.stderr)
		payload = json.loads(result.stdout)
		self.assertEqual(payload["failure_category"], "audit_setting_rejected")
		self.assertNotIn("plugins.security.audit.type", result.stdout)

	def test_runner_collects_all_four_before_fail_gate_and_never_publishes_raw_logs(self) -> None:
		script_path = ROOT / "ci/run-opensearch-security-probe.sh"
		script = script_path.read_text(encoding="utf-8")
		self.assertEqual(
			subprocess.run(["bash", "-n", str(script_path)], timeout=5, check=False).returncode,
			0,
		)
		loop = script.index("for variant in baseline debug-only pool-only audit; do")
		baseline_case = script.index('baseline) node_config="$MATERIAL/node/opensearch-baseline.yml"')
		debug_case = script.index('debug-only) node_config="$MATERIAL/node/opensearch-debug-only.yml"')
		pool_case = script.index('pool-only) node_config="$MATERIAL/node/opensearch-pool-only.yml"')
		combined_case = script.index('audit) node_config="$MATERIAL/node/opensearch.yml"')
		start_node = script.index('start_node "$node_config"', loop)
		collect = script.index('startup_evidence "$variant" "$tls_status"', loop)
		teardown = script.index('docker rm --force "$OPENSEARCH"', collect)
		gate = script.index('[[ "$startup_matrix_failed" == "0" ]]', teardown)
		bootstrap = script.index("securityadmin.sh")
		self.assertLess(loop, baseline_case)
		self.assertLess(baseline_case, debug_case)
		self.assertLess(debug_case, pool_case)
		self.assertLess(pool_case, combined_case)
		self.assertLess(combined_case, start_node)
		self.assertLess(start_node, collect)
		self.assertLess(collect, teardown)
		self.assertLess(teardown, gate)
		self.assertLess(gate, bootstrap)
		for required in (
			"AOS_SECURITY_PROBE_STARTUP=YES",
			"docker inspect --format '{{json .State}}'",
			'docker logs --tail 400 "$OPENSEARCH" >"$private_log" 2>&1',
			'rm -f "$private_state" "$private_log"',
			'>"$REPORT/startup-$variant.json"',
			"startup_matrix_failed=1",
			"OpenSearch startup matrix has unverified TLS variants",
			'if [[ "$variant" != "audit" ]]; then',
			"docker network create --driver bridge --internal",
			"DISABLE_INSTALL_DEMO_CONFIG=true",
			'--volume "$MATERIAL/node/ca.pem:/probe/ca.pem:ro"',
			'! -e "$REPORT/startup-debug-only.json"',
			'! -e "$REPORT/startup-pool-only.json"',
		):
			self.assertIn(required, script)
		self.assertNotIn('cp "$private_log"', script)
		self.assertNotIn('cat "$private_log"', script)
		self.assertNotIn("docker push", script)
		self.assertNotIn("--publish", script)
		self.assertNotIn("--network host", script)
		real_photon = (ROOT / "ci/run-photon-authenticated-gateway-probe.sh").read_text(encoding="utf-8")
		for forbidden in (
			"classify_opensearch_startup.py",
			"opensearch-baseline.yml",
			"opensearch-debug-only.yml",
			"opensearch-pool-only.yml",
		):
			self.assertNotIn(forbidden, real_photon)


if __name__ == "__main__":
	unittest.main()
