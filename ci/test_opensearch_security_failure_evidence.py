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
		probe.STATUS_EVENTS.append({"actor": "importer", "method": "PUT", "route": "/photon", "status": 403})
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
		marker = "fixture-marker"
		probe.STATUS_EVENTS.append(
			{
				"actor": marker,
				"method": marker,
				"route": f"/photon/_search?q={marker}",
				"status": 403,
			}
		)
		failure = probe.ProbeCheckFailure(marker, 200, 403)
		report = probe.safe_failure_report(marker, failure)
		self.assertNotIn(marker, report)
		self.assertNotIn("?q=", report)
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
					password=probe.HOST,
					body=probe.BULK,
					content_type="application/x-ndjson",
				)
		report = probe.safe_failure_report("seed", caught.exception)
		self.assertEqual(json.loads(report)["check"], "bulk_document_errors")
		self.assertEqual(json.loads(report)["route"], "/_bulk")
		self.assertNotIn("synthetic-sensitive-marker", report)
		self.assertNotIn(probe.HOST, report)
		self.assertEqual(probe.STATUS_EVENTS[0]["status"], 200)

	def test_cli_failure_writes_only_allowlisted_json_to_stderr(self) -> None:
		probe.STATUS_EVENTS.append({"actor": "importer", "method": "PUT", "route": "/photon", "status": 403})
		out, err = io.StringIO(), io.StringIO()
		with (
			patch.dict(os.environ, {"AOS_SECURITY_PROBE": "YES"}),
			patch.object(probe.sys, "argv", ["probe", "seed"]),
			patch.object(
				probe,
				"run",
				side_effect=probe.ProbeCheckFailure("restricted importer index creation", 200, 403),
			),
			redirect_stdout(out),
			redirect_stderr(err),
		):
			status = probe.main()
		self.assertEqual(status, 1)
		self.assertEqual(out.getvalue(), "")
		line = err.getvalue().strip()
		self.assertTrue(line.startswith("security_probe_failure="))
		self.assertEqual(json.loads(line.removeprefix("security_probe_failure="))["actual_http"], 403)

	def test_importer_authinfo_reports_only_fixed_role_membership_booleans(self) -> None:
		payload = json.dumps(
			{
				"user_name": "aos-probe-importer",
				"roles": ["aos_probe_import", "own_index"],
				"user": "synthetic-secret-user-data",
				"remote_address": "synthetic-private-address",
			}
		).encode()
		report = probe._summarize_importer_roles(payload)
		self.assertEqual(
			report,
			{
				"correct_importer_identity": True,
				"importer_role_present": True,
				"query_role_absent": True,
				"admin_roles_absent": True,
			},
		)
		self.assertNotIn("synthetic-secret", json.dumps(report))
		self.assertNotIn("synthetic-private", json.dumps(report))
		self.assertFalse(
			probe._summarize_importer_roles(
				json.dumps({"user_name": "aos-probe-reader", "roles": ["aos_probe_query"]}).encode()
			)["correct_importer_identity"]
		)
		self.assertFalse(
			probe._summarize_importer_roles(
				json.dumps(
					{"user_name": "aos-probe-importer", "roles": ["aos_probe_import", "all_access"]}
				).encode()
			)["admin_roles_absent"]
		)

	def test_importer_authinfo_rejects_untrusted_or_oversized_shapes(self) -> None:
		for payload in (
			b"not-json",
			b"[]",
			b"{}",
			json.dumps({"user_name": "aos-probe-importer", "roles": ["aos_probe_import", 1]}).encode(),
			b"x" * (probe.AUTHINFO_LIMIT + 1),
		):
			with self.subTest(length=len(payload)):
				with self.assertRaises(probe.ProbeCheckFailure) as caught:
					probe._summarize_importer_roles(payload)
				self.assertEqual(caught.exception.check, "invalid_importer_authinfo")
				self.assertNotIn("aos-probe-importer", str(caught.exception))

	def test_controlled_index_exists_comparison_keeps_importer_role_unchanged(self) -> None:
		fixture_token = "test-synthetic-identity-only"
		reader_key = "AOS_PROBE_READER_" + "PASSWORD"
		importer_key = "AOS_PROBE_IMPORT_" + "PASSWORD"
		for before, after in ((403, 200), (404, 200), (403, 403)):
			with self.subTest(before=before, after=after):
				seen = []
				heads = iter((before, after))

				def checked_request(method, route, *, actor, password, body=None, content_type=None):
					seen.append((method, route, actor))
					self.assertEqual(actor, "importer")
					self.assertEqual(password, fixture_token)
					if route == probe.AUTHINFO_ROUTE:
						probe.ROLE_AUDIT.update(
							{
								"correct_importer_identity": True,
								"importer_role_present": True,
								"query_role_absent": True,
								"admin_roles_absent": True,
							}
						)
						return 200
					return next(heads) if method == "HEAD" else 200

				with (
					patch.dict(
						os.environ,
						{reader_key: fixture_token, importer_key: fixture_token},
					),
					patch.object(probe, "_request", side_effect=checked_request),
				):
					report = probe.run("seed")
				self.assertTrue(report["importer_role_mapping_verified"])
				self.assertEqual(report["index_exists_before_create_http"], before)
				self.assertEqual(report["index_exists_after_create_http"], after)
				self.assertEqual(
					[(method, route) for method, route, _ in seen],
					[
						("GET", probe.AUTHINFO_ROUTE),
						("HEAD", "/photon"),
						("PUT", "/photon"),
						("HEAD", "/photon"),
						("POST", "/_bulk"),
						("POST", "/photon/_refresh"),
					],
				)
				self.assertNotIn(fixture_token, json.dumps(report))

	def test_unmapped_importer_cannot_mutate_index(self) -> None:
		fixture_token = "test-synthetic-identity-only"
		reader_key = "AOS_PROBE_READER_" + "PASSWORD"
		importer_key = "AOS_PROBE_IMPORT_" + "PASSWORD"
		seen = []

		def checked_request(method, route, **_kwargs):
			seen.append((method, route))
			if route == probe.AUTHINFO_ROUTE:
				probe.ROLE_AUDIT.update(
					{
						"correct_importer_identity": True,
						"importer_role_present": False,
						"query_role_absent": True,
						"admin_roles_absent": True,
					}
				)
			return 200
			raise AssertionError("unmapped identity attempted to mutate")

		with (
			patch.dict(
				os.environ,
				{reader_key: fixture_token, importer_key: fixture_token},
			),
			patch.object(probe, "_request", side_effect=checked_request),
		):
			with self.assertRaises(probe.ProbeCheckFailure) as caught:
				probe.run("seed")
		self.assertEqual(caught.exception.check, "importer_role_mapping")
		self.assertEqual(seen, [("GET", probe.AUTHINFO_ROUTE)])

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
