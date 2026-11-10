"""Offline contract tests for the deliberately disposable Photon wire recorder."""

from __future__ import annotations

import io
import json
import subprocess
import unittest

from photon_wire_recorder import _read_chunked, allowed, safe_route
from validate_photon_compatibility import ROOT


class TestPhotonWireRecorder(unittest.TestCase):
	def test_source_level_route_templates_never_contain_search_or_coordinates(self) -> None:
		self.assertEqual(safe_route("/photon/_search?q=private-value"), "/photon/_search")
		self.assertEqual(safe_route("/photon/_doc/synthetic-secret-id"), "/photon/_doc/{id}")
		self.assertEqual(safe_route("/photon/arbitrary?lat=12&lon=34"), "unclassified")

	def test_import_can_write_only_on_disposable_photon_prefix(self) -> None:
		self.assertTrue(allowed("import", "DELETE", "/photon"))
		self.assertTrue(allowed("import", "POST", "/_bulk"))
		self.assertTrue(allowed("import", "PUT", "/photon/_mapping"))
		self.assertFalse(allowed("import", "DELETE", "/other-index"))
		self.assertFalse(allowed("import", "GET", "/_plugins/_security/api/roles"))

	def test_serving_allows_reads_and_observed_startup_refresh_only(self) -> None:
		self.assertTrue(allowed("serve", "GET", "/_cluster/health?wait_for_status=yellow"))
		self.assertTrue(allowed("serve", "GET", "/photon/_mapping"))
		self.assertTrue(allowed("serve", "POST", "/photon/_search"))
		self.assertTrue(allowed("serve", "POST", "/photon/_refresh"))
		self.assertFalse(allowed("serve", "DELETE", "/photon"))
		self.assertFalse(allowed("serve", "POST", "/_bulk"))
		self.assertFalse(allowed("serve", "PUT", "/photon/_settings"))

	def test_rejects_url_confusion_and_unknown_phases(self) -> None:
		self.assertFalse(allowed("serve", "GET", "//photon/_mapping"))
		self.assertFalse(allowed("serve", "GET", "/photon/%5fsearch"))
		self.assertFalse(allowed("serve", "GET", "/photon/../_mapping"))
		self.assertFalse(allowed("unknown", "GET", "/photon/_mapping"))

	def test_chunked_body_decoding_is_bounded(self) -> None:
		self.assertEqual(_read_chunked(io.BytesIO(b"4\r\ntest\r\n0\r\n\r\n")), b"test")
		for malformed in (
			b"invalid\r\n",
			b"2\r\nx\r\n0\r\n\r\n",
			b"4\r\ntest\r\n0\r\nX-Bad: 1\r\n\r\n",
		):
			with self.subTest(malformed=malformed):
				with self.assertRaises(ValueError):
					_read_chunked(io.BytesIO(malformed))

	def test_synthetic_import_fixture_matches_photon_dump_shape(self) -> None:
		path = ROOT / "ci/fixtures/photon-wire-probe.jsonl"
		rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
		self.assertEqual(rows[0]["type"], "NominatimDumpFile")
		self.assertEqual(rows[0]["content"]["version"], "0.1.0")
		self.assertEqual(rows[1]["type"], "Place")
		self.assertGreaterEqual(len(rows[1]["content"]), 1)
		self.assertTrue(all("centroid" in item and "name" in item for item in rows[1]["content"]))

	def test_script_has_explicit_operator_gate_and_internal_network(self) -> None:
		path = ROOT / "ci/run-photon-wire-probe.sh"
		script = path.read_text(encoding="utf-8")
		result = subprocess.run(["bash", "-n", str(path)], check=False, timeout=5)
		self.assertEqual(result.returncode, 0)
		self.assertIn('"$GITHUB_ACTIONS" == "true"', script)
		self.assertIn('"$GITHUB_REF" == "refs/heads/main"', script)
		self.assertIn('"$AOS_PROBE_CONFIRM" == "YES"', script)
		self.assertIn("docker network create --driver bridge --internal", script)
		self.assertIn("trap cleanup EXIT", script)
		self.assertIn("http://recorder:9200/__probe_ready", script)
		self.assertNotIn("http://recorder:9200/_cluster/health", script)
		self.assertNotIn("--publish", script)
		self.assertNotIn("--network host", script)
		self.assertNotIn("docker push", script)
		self.assertNotIn("ssh ", script)

	def test_image_sources_are_canonical_and_not_duplicated(self) -> None:
		script = (ROOT / "ci/run-photon-wire-probe.sh").read_text(encoding="utf-8")
		self.assertIn("infra/maps/opensearch/production-inventory.json", script)
		self.assertIn("infra/translation/Dockerfile", script)
		self.assertNotIn("opensearchproject/opensearch:latest", script)

	def test_recording_cannot_be_mistaken_for_release_approval(self) -> None:
		plan = json.loads(
			(ROOT / "infra/maps/opensearch/photon-compatibility.json").read_text(encoding="utf-8")
		)
		self.assertTrue(all(not value for value in plan["evidence_gates"].values()))
		self.assertFalse(plan["policy"]["production_changes_permitted"])


if __name__ == "__main__":
	unittest.main()
