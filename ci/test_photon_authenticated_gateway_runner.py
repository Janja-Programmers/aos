"""Fail-closed offline contract for the opt-in real Photon gateway Docker run."""

from __future__ import annotations

import subprocess
import unittest
from pathlib import Path

from photon_authenticated_gateway_probe import IMPORT, SERVING
from validate_photon_compatibility import ROOT


class TestPhotonAuthenticatedGatewayRunner(unittest.TestCase):
	@classmethod
	def setUpClass(cls) -> None:
		cls.path = ROOT / "ci/run-photon-authenticated-gateway-probe.sh"
		cls.script = cls.path.read_text(encoding="utf-8")

	def test_script_has_valid_shell_syntax(self) -> None:
		result = subprocess.run(["bash", "-n", str(self.path)], check=False, timeout=5)
		self.assertEqual(result.returncode, 0)

	def test_manual_main_only_hosted_runner_gate_and_cleanup(self) -> None:
		for expected in (
			'"$GITHUB_ACTIONS" == "true"',
			'"$GITHUB_REF" == "refs/heads/main"',
			'"$AOS_PHOTON_AUTH_GATEWAY_CONFIRM" == "YES"',
			"trap cleanup EXIT",
			'docker rm --force "$PHOTON" "$GATEWAY" "$OPENSEARCH"',
			'docker network rm "$FRONT" "$BACK"',
			'docker image rm "$PHOTON_IMAGE"',
			'rm -rf -- "$TEMP_ROOT"',
		):
			self.assertIn(expected, self.script)

	def test_separate_front_and_back_internal_network_topology(self) -> None:
		self.assertIn(
			'docker network create --driver bridge --internal --label "aos.maps.disposable=true" "$FRONT"',
			self.script,
		)
		self.assertIn(
			'docker network create --driver bridge --internal --label "aos.maps.disposable=true" "$BACK"',
			self.script,
		)
		self.assertIn('--network "$BACK" --network-alias opensearch', self.script)
		self.assertIn('--network "$FRONT" --network-alias gateway', self.script)
		self.assertIn('docker network connect "$BACK" "$GATEWAY"', self.script)
		self.assertIn('--network "$FRONT" --network-alias photon', self.script)
		self.assertIn("hosts opensearch >/dev/null 2>&1", self.script)
		self.assertNotIn('--network "$FRONT" --network-alias opensearch', self.script)
		self.assertNotIn('--network "$BACK" --network-alias photon', self.script)

	def test_local_only_identity_separation_and_automatic_gateway_teardown(self) -> None:
		self.assertIn("start_gateway import", self.script)
		self.assertIn("stop_gateway import", self.script)
		self.assertIn("start_gateway serve", self.script)
		self.assertIn("stop_gateway serve", self.script)
		self.assertIn('password="$IMPORT_PASSWORD"', self.script)
		self.assertIn('password="$READER_PASSWORD"', self.script)
		self.assertIn('"AOS_AUTHENTICATED_GATEWAY_PROBE=YES', self.script.replace("'", '"'))
		self.assertIn('docker rm --force "$GATEWAY"', self.script)
		self.assertIn('docker logs "$GATEWAY"', self.script)
		self.assertNotIn('docker logs "$PHOTON"', self.script)

	def test_reuses_existing_security_bootstrap_and_photon_jar_pin(self) -> None:
		for expected in (
			"infra/maps/opensearch/production-inventory.json",
			"infra/translation/Dockerfile",
			'docker build --pull --tag "$PHOTON_IMAGE" "$ROOT/infra/maps/photon"',
			"prepare_opensearch_security_probe.py",
			"securityadmin.sh",
			"opensearch_security_probe_client.py",
			"photon-wire-probe.jsonl",
		):
			self.assertIn(expected, self.script)

	def test_probes_real_photon_and_security_negative_operations(self) -> None:
		for endpoint in (
			"/api?q=AOS%20Fixture%20Town",
			"/reverse?lon=0&lat=0",
			"/structured?city=AOS%20Fixture%20Town",
			"/metrics",
		):
			self.assertIn(endpoint, self.script)
		self.assertIn("python /probe/client.py verify", self.script)
		self.assertIn('for request in "DELETE /photon" "PUT /photon"', self.script)
		self.assertIn("authorization.json", self.script)
		self.assertIn("summary.json", self.script)

	def test_rejects_release_and_host_deployment_shortcuts(self) -> None:
		for disallowed in (
			"DISABLE_SECURITY_PLUGIN=true",
			"--publish",
			"--network host",
			"docker push",
			"ghcr.io",
			"-nhnv",
			"ssh ",
		):
			self.assertNotIn(disallowed, self.script)

	def test_serving_only_has_known_observed_routes(self) -> None:
		self.assertIn(("POST", "/photon/_refresh"), SERVING)
		self.assertIn(("POST", "/photon/_search"), SERVING)
		self.assertNotIn(("POST", "/_bulk"), SERVING)
		self.assertNotIn(("DELETE", "/photon"), SERVING)
		self.assertIn(("POST", "/_bulk"), IMPORT)
		self.assertIn(("PUT", "/photon/_mapping"), IMPORT)
		self.assertNotIn(("POST", "/photon/_search"), IMPORT)
		self.assertNotIn(("DELETE", "/photon"), IMPORT)

	def test_import_evidence_and_reader_verification_precede_serving(self) -> None:
		import_gate = self.script.index("photon_authenticated_import_evidence.py")
		reader_verify = self.script.index("python /probe/client.py verify")
		serve_start = self.script.index("start_gateway serve")
		self.assertLess(self.script.index("stop_gateway import"), import_gate)
		self.assertLess(import_gate, reader_verify)
		self.assertLess(reader_verify, serve_start)
		self.assertIn(
			"missing_or_invalid_http_status",
			(ROOT / "ci/photon_authenticated_import_evidence.py").read_text(encoding="utf-8"),
		)
		self.assertNotIn("python /probe/client.py seed", self.script)

	def test_direct_importer_control_precedes_gateway_and_is_compared(self) -> None:
		direct_probe = self.script.index("python /probe/client.py head")
		gateway_import = self.script.index("start_gateway import")
		compare = self.script.index("photon_authenticated_import_evidence.py")
		serving = self.script.index("start_gateway serve")
		self.assertLess(direct_probe, gateway_import)
		self.assertLess(gateway_import, compare)
		self.assertLess(compare, serving)
		self.assertIn('--network "$BACK"', self.script)
		self.assertIn('"$REPORT/direct-index-exists.json"', self.script)
		self.assertIn('"$REPORT/import.jsonl" "$REPORT/direct-index-exists.json"', self.script)
		self.assertNotIn("python /probe/client.py seed", self.script)

	def test_no_new_production_service_or_readiness_gates(self) -> None:
		self.assertFalse((ROOT / "infra/maps/opensearch/photon-compatibility.json").is_dir())
		self.assertTrue((ROOT / "infra/maps/opensearch/photon-compatibility.json").is_file())
		self.assertNotIn("production_changes_permitted=true", self.script)


if __name__ == "__main__":
	unittest.main()
