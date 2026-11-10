"""Offline tests for sanitized Security-plugin probe failure evidence."""

from __future__ import annotations

import io
import json
import os
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest.mock import patch

import opensearch_security_probe_client as probe


class TestOpenSearchSecurityFailureEvidence(unittest.TestCase):
	def setUp(self) -> None:
		probe.STATUS_EVENTS.clear()

	def tearDown(self) -> None:
		probe.STATUS_EVENTS.clear()

	def test_import_index_creation_reports_exact_safe_status(self) -> None:
		probe.STATUS_EVENTS.append(
			{"actor": "importer", "method": "PUT", "route": "/photon", "status": 403}
		)
		with self.assertRaises(probe.ProbeCheckFailure) as caught:
			probe._must(403, 200, "restricted importer index creation")
		report = json.loads(probe.safe_failure_report("seed", caught.exception))
		self.assertEqual(
			report,
			{
				"stage": "seed",
				"check": "import_index_create",
				"actor": "importer",
				"method": "PUT",
				"route": "/photon",
				"expected_http": 200,
				"actual_http": 403,
			},
		)

	def test_import_bulk_and_refresh_have_distinct_labels(self) -> None:
		for label, expected_label in (
			("restricted importer bulk indexing", "import_bulk_index"),
			("restricted importer refresh", "import_refresh"),
		):
			with self.subTest(label=label):
				failure = probe.ProbeCheckFailure(label, 200, 403)
				self.assertEqual(
					json.loads(probe.safe_failure_report("seed", failure))["check"],
					expected_label,
				)

	def test_untrusted_strings_cannot_appear_in_evidence(self) -> None:
		secret = "synthetic-sensitive-marker"
		probe.STATUS_EVENTS.append(
			{
				"actor": secret,
				"method": secret,
				"route": f"/photon/_search?token={secret}",
				"status": 403,
			}
		)
		failure = probe.ProbeCheckFailure(secret, 200, 403)
		report = probe.safe_failure_report(secret, failure)
		self.assertNotIn(secret, report)
		self.assertNotIn("token=", report)
		self.assertEqual(
			json.loads(report),
			{
				"stage": "unclassified",
				"check": "unclassified",
				"actor": "unclassified",
				"method": "unclassified",
				"route": "unclassified",
				"expected_http": 200,
				"actual_http": 403,
			},
		)

	def test_body_failure_records_http_status_but_never_body(self) -> None:
		class FakeResponse:
			status = 200

			def __enter__(self) -> FakeResponse:
				return self

			def __exit__(self, *args: object) -> None:
				return None

			def read(self, _: int) -> bytes:
				return b'{"errors":true,"detail":"synthetic-sensitive-marker"}'

		with (
			patch.object(probe.ssl, "create_default_context"),
			patch.object(probe.urllib.request, "urlopen", return_value=FakeResponse()),
		):
			with self.assertRaises(probe.ProbeCheckFailure) as caught:
				probe._request(
					"POST",
					"/_bulk",
					actor="importer",
					password="synthetic-password",
					body=probe.BULK,
					content_type="application/x-ndjson",
				)
		report = probe.safe_failure_report("seed", caught.exception)
		self.assertEqual(json.loads(report)["check"], "bulk_document_errors")
		self.assertEqual(json.loads(report)["route"], "/_bulk")
		self.assertNotIn("synthetic-sensitive-marker", report)
		self.assertNotIn("synthetic-password", report)
		self.assertEqual(probe.STATUS_EVENTS[0]["status"], 200)

	def test_cli_failure_writes_only_allowlisted_json_to_stderr(self) -> None:
		probe.STATUS_EVENTS.append(
			{"actor": "importer", "method": "PUT", "route": "/photon", "status": 403}
		)
		out, err = io.StringIO(), io.StringIO()
		with (
			patch.dict(os.environ, {"AOS_SECURITY_PROBE": "YES"}),
			patch.object(probe.sys, "argv", ["probe", "seed"]),
			patch.object(
				probe,
				"run",
				side_effect=probe.ProbeCheckFailure(
					"restricted importer index creation", 200, 403
				),
			),
			redirect_stdout(out),
			redirect_stderr(err),
		):
			status = probe.main()
		self.assertEqual(status, 1)
		self.assertEqual(out.getvalue(), "")
		line = err.getvalue().strip()
		self.assertTrue(line.startswith("security_probe_failure="))
		self.assertEqual(
			json.loads(line.removeprefix("security_probe_failure="))["actual_http"], 403
		)

	def test_unexpected_python_or_transport_error_stays_redacted(self) -> None:
		out, err = io.StringIO(), io.StringIO()
		with (
			patch.dict(os.environ, {"AOS_SECURITY_PROBE": "YES"}),
			patch.object(probe.sys, "argv", ["probe", "seed"]),
			patch.object(
				probe,
				"run",
				side_effect=RuntimeError("synthetic-sensitive-marker"),
			),
			redirect_stdout(out),
			redirect_stderr(err),
		):
			self.assertEqual(probe.main(), 1)
		self.assertNotIn("synthetic-sensitive-marker", err.getvalue())
		self.assertEqual(out.getvalue(), "")


if __name__ == "__main__":
	unittest.main()
