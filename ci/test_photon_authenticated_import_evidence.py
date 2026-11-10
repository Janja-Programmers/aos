"""Offline import trace completeness, exact-status, and redaction tests."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from photon_authenticated_import_evidence import ImportEvidenceFailure, validate_import


class TestAuthenticatedImportEvidence(unittest.TestCase):
	def setUp(self) -> None:
		self.tmp = tempfile.TemporaryDirectory()
		self.addCleanup(self.tmp.cleanup)
		self.path = Path(self.tmp.name) / "import.jsonl"
		self.direct_path = Path(self.tmp.name) / "direct-index-exists.json"
		self.write_direct(404)
		self.events = [
			self.event("GET", "/_cluster/health", 200),
			self.event("HEAD", "/photon", 404),
			self.event("PUT", "/photon", 200),
			self.event("PUT", "/photon/_mapping", 200),
			self.event("POST", "/_bulk", 200),
			self.event("POST", "/photon/_refresh", 200),
		]

	@staticmethod
	def event(method: str, route: str, code: int) -> dict:
		return {
			"phase": "import",
			"method": method,
			"route": route,
			"status_class": f"{code // 100}xx",
			"http_status": code,
			"forwarded": True,
		}

	def write(self) -> None:
		self.path.write_text("".join(json.dumps(e) + "\n" for e in self.events), encoding="utf-8")

	def write_direct(self, code: int) -> None:
		self.direct_path.write_text(
			json.dumps(
				{
					"stage": "head",
					"actor": "importer",
					"method": "HEAD",
					"route": "/photon",
					"http_status": code,
					"status_class": f"{code // 100}xx",
					"tls_peer_trust_and_hostname": "verified",
				},
				sort_keys=True,
			)
			+ "\n",
			encoding="utf-8",
		)

	def test_complete_import_trace_is_accepted(self) -> None:
		self.write()
		validate_import(self.path, self.direct_path)

	def test_missing_mutations_fail_even_when_import_process_exited_zero(self) -> None:
		self.events = self.events[:2]
		self.write()
		with self.assertRaisesRegex(ImportEvidenceFailure, "incomplete_import_operations"):
			validate_import(self.path, self.direct_path)

	def test_index_existence_forbidden_is_not_treated_as_absent(self) -> None:
		self.events[1] = self.event("HEAD", "/photon", 403)
		self.write()
		with self.assertRaisesRegex(ImportEvidenceFailure, "direct_gateway_index_status_mismatch"):
			validate_import(self.path, self.direct_path)

	def test_direct_and_gateway_403_are_classified_without_permission_changes(self) -> None:
		self.events[1] = self.event("HEAD", "/photon", 403)
		self.write_direct(403)
		self.write()
		with self.assertRaisesRegex(ImportEvidenceFailure, "direct_and_gateway_index_exists_denied"):
			validate_import(self.path, self.direct_path)

	def test_invalid_or_untrusted_direct_control_is_rejected(self) -> None:
		self.write()
		for invalid in ({"unexpected": "private-query"}, {"http_status": 403}, []):
			with self.subTest(invalid=invalid):
				self.direct_path.write_text(json.dumps(invalid), encoding="utf-8")
				with self.assertRaises(ImportEvidenceFailure):
					validate_import(self.path, self.direct_path)
		self.write_direct(404)
		self.direct_path.write_text(
			self.direct_path.read_text(encoding="utf-8").replace('"verified"', '"disabled"'),
			encoding="utf-8",
		)
		with self.assertRaisesRegex(ImportEvidenceFailure, "invalid_direct_control"):
			validate_import(self.path, self.direct_path)

	def test_unverified_refresh_or_bulk_is_rejected(self) -> None:
		for operation in (4, 5):
			with self.subTest(operation=operation):
				saved = self.events[operation].copy()
				self.events[operation] = self.event(saved["method"], saved["route"], 403)
				self.write()
				with self.assertRaisesRegex(ImportEvidenceFailure, "incomplete_import_operations"):
					validate_import(self.path, self.direct_path)
				self.events[operation] = saved

	def test_missing_or_untrusted_http_status_is_rejected(self) -> None:
		for invalid in (None, "404", True, 700):
			with self.subTest(invalid=invalid):
				self.events[1]["http_status"] = invalid
				self.write()
				with self.assertRaisesRegex(ImportEvidenceFailure, "missing_or_invalid_http_status"):
					validate_import(self.path, self.direct_path)
				self.events[1]["http_status"] = 404

	def test_unreviewed_forwarded_path_and_raw_data_are_never_echoed(self) -> None:
		self.events.append(self.event("GET", "/private-secret?key=hidden", 200))
		self.write()
		result = subprocess.run(
			[
				sys.executable,
				str(Path(__file__).with_name("photon_authenticated_import_evidence.py")),
				str(self.path),
				str(self.direct_path),
			],
			capture_output=True,
			text=True,
			timeout=5,
		)
		self.assertEqual(result.returncode, 1)
		self.assertIn("unreviewed_forwarded_operation", result.stderr)
		self.assertNotIn("private-secret", result.stderr)
		self.assertNotIn("key=hidden", result.stderr)

	def test_invalid_schema_and_oversized_artifact_fail(self) -> None:
		self.write()
		self.path.write_text("{" + "x" * 131073, encoding="utf-8")
		with self.assertRaisesRegex(ImportEvidenceFailure, "missing_or_oversized_evidence"):
			validate_import(self.path, self.direct_path)
		self.path.write_text('{"injected":"secret"}\n', encoding="utf-8")
		with self.assertRaisesRegex(ImportEvidenceFailure, "invalid_event_schema"):
			validate_import(self.path, self.direct_path)

	def test_untrusted_event_type_is_rejected(self) -> None:
		self.events[0]["status_class"] = ["2xx"]
		self.write()
		with self.assertRaisesRegex(ImportEvidenceFailure, "invalid_event_schema"):
			validate_import(self.path, self.direct_path)


if __name__ == "__main__":
	unittest.main()
