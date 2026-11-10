"""Offline tests for private, bounded OpenSearch bootstrap failure classification."""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from classify_opensearch_bootstrap import MAX_LOG_BYTES, classify_log
from validate_photon_compatibility import ROOT


class TestOpenSearchBootstrapDiagnostics(unittest.TestCase):
	def test_admin_dn_rejection(self) -> None:
		self.assertEqual(
			classify_log("ERR: CN=synthetic-user is not an admin user"),
			"admin_certificate_rejected",
		)

	def test_untrusted_ca_or_hostname_mismatch(self) -> None:
		for message in ("PKIX path building failed", "SSLHandshakeException", "No name matching server"):
			with self.subTest(message=message):
				self.assertEqual(classify_log(message), "certificate_or_hostname_validation")

	def test_cluster_state_and_connection_failures_are_distinct(self) -> None:
		self.assertEqual(
			classify_log("Cannot retrieve cluster state due to: initializing"),
			"cluster_state_not_ready",
		)
		self.assertEqual(classify_log("Connection refused"), "cluster_connection_unavailable")

	def test_configuration_and_private_key_errors_are_distinct(self) -> None:
		self.assertEqual(classify_log("Failed to parse roles"), "security_configuration_invalid")
		self.assertEqual(classify_log("PKCS#8 expected"), "private_key_material")

	def test_sensitive_content_never_appears_in_classification(self) -> None:
		synthetic_secret = "example-client-credential-never-log-this"
		synthetic_url = "https://private.invalid:9200/?credential=example"
		contents = f"{synthetic_secret} {synthetic_url} CN=someone not an admin user"
		result = classify_log(contents)
		self.assertEqual(result, "admin_certificate_rejected")
		self.assertNotIn(synthetic_secret, result)
		self.assertNotIn(synthetic_url, result)

	def test_unmatched_error_fails_to_claim_a_root_cause(self) -> None:
		self.assertEqual(classify_log("Unexpected upstream error"), "undetermined_bootstrap_failure")

	def test_cli_refuses_log_outside_runner_temp(self) -> None:
		with tempfile.TemporaryDirectory() as outer:
			base = Path(outer)
			runner = base / "runner"
			runner.mkdir()
			outside = base / "private-log"
			outside.write_text("PKIX path building failed", encoding="utf-8")
			env = {**os.environ, "AOS_SECURITY_PROBE": "YES", "RUNNER_TEMP": str(runner)}
			result = subprocess.run(
				[sys.executable, str(ROOT / "ci/classify_opensearch_bootstrap.py"), str(outside)],
				check=False,
				env=env,
				capture_output=True,
				text=True,
				timeout=10,
			)
			self.assertNotEqual(result.returncode, 0)
			self.assertEqual(result.stdout, "")
			self.assertIn("unavailable_diagnostic", result.stderr)

	def test_cli_rejects_oversized_log_without_printing_it(self) -> None:
		with tempfile.TemporaryDirectory() as outer:
			base = Path(outer)
			log = base / "private-log"
			log.write_bytes(b"X" * (MAX_LOG_BYTES + 1))
			env = {**os.environ, "AOS_SECURITY_PROBE": "YES", "RUNNER_TEMP": outer}
			result = subprocess.run(
				[sys.executable, str(ROOT / "ci/classify_opensearch_bootstrap.py"), str(log)],
				check=False,
				env=env,
				capture_output=True,
				text=True,
				timeout=10,
			)
			self.assertNotEqual(result.returncode, 0)
			self.assertEqual(result.stdout, "")

	def test_runner_keeps_raw_bootstrap_log_off_artifact_path(self) -> None:
		script_path = ROOT / "ci/run-opensearch-security-probe.sh"
		script = script_path.read_text(encoding="utf-8")
		self.assertEqual(
			subprocess.run(["bash", "-n", str(script_path)], check=False, timeout=5).returncode,
			0,
		)
		self.assertIn('BOOTSTRAP_LOG="$(mktemp "$TEMP_ROOT/securityadmin.XXXXXXXX.log")"', script)
		self.assertIn('>"$BOOTSTRAP_LOG" 2>&1', script)
		self.assertIn('rm -f "$BOOTSTRAP_LOG"', script)
		self.assertIn("ci/classify_opensearch_bootstrap.py", script)
		self.assertIn('openssl verify -CAfile "$MATERIAL/node/ca.pem" -verify_hostname opensearch', script)
		self.assertNotIn('cat "$BOOTSTRAP_LOG"', script)
		self.assertNotIn('cp "$BOOTSTRAP_LOG"', script)
		self.assertNotIn("-nhnv", script)


if __name__ == "__main__":
	unittest.main()
