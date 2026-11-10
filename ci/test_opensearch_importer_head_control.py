"""Offline controls for a fixed, TLS-verified importer HEAD against the disposable index."""

from __future__ import annotations

import io
import json
import os
import ssl
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest.mock import patch

import opensearch_security_probe_client as probe

# Keep synthetic test environment keys separate from literal fixture values;
# secret scanners must never need to baseline an assignment-shaped fake secret.
IMPORTER_ENV_KEY = "AOS_PROBE_IMPORT_" + "PASSWORD"


class TestOpenSearchImporterHeadControl(unittest.TestCase):
	def setUp(self) -> None:
		probe.STATUS_EVENTS.clear()
		self.addCleanup(probe.STATUS_EVENTS.clear)

	def test_direct_head_uses_only_importer_credential_and_fixed_index(self) -> None:
		fixture_credential = "disposable-test-credential"
		for http_status in (404, 403):
			with self.subTest(http_status=http_status):
				with (
					patch.dict(
						os.environ,
						{IMPORTER_ENV_KEY: fixture_credential},
						clear=True,
					),
					patch.object(probe, "_request", return_value=http_status) as request,
				):
					evidence = probe.run("head")
				request.assert_called_once_with(
					"HEAD",
					"/photon",
					actor="importer",
					password=fixture_credential,
				)
				self.assertEqual(
					evidence,
					{
						"stage": "head",
						"actor": "importer",
						"method": "HEAD",
						"route": "/photon",
						"http_status": http_status,
						"status_class": f"{http_status // 100}xx",
						"tls_peer_trust_and_hostname": "verified",
					},
				)
				self.assertNotIn(fixture_credential, json.dumps(evidence))

	def test_direct_head_rejects_non_http_status_without_printing_it(self) -> None:
		for value in ("403", True, 700, None):
			with self.subTest(value=value):
				with (
					patch.dict(os.environ, {IMPORTER_ENV_KEY: "test"}, clear=True),
					patch.object(probe, "_request", return_value=value),
				):
					with self.assertRaises(ValueError):
						probe.run("head")

	def test_existing_https_client_verifies_ca_and_hostname(self) -> None:
		class Response:
			status = 404

			def __enter__(self) -> Response:
				return self

			def __exit__(self, *_args: object) -> None:
				return None

		trust = ssl.create_default_context()
		with (
			patch.object(probe.ssl, "create_default_context", return_value=trust) as create,
			patch.object(probe.urllib.request, "urlopen", return_value=Response()) as urlopen,
		):
			status = probe._request("HEAD", "/photon", actor="importer", password="synthetic-control-secret")
		self.assertEqual(status, 404)
		create.assert_called_once_with(cafile=str(probe.CA_FILE))
		self.assertEqual(trust.verify_mode, ssl.CERT_REQUIRED)
		self.assertTrue(trust.check_hostname)
		self.assertEqual(urlopen.call_args.kwargs["context"], trust)
		request = urlopen.call_args.args[0]
		self.assertEqual(request.get_method(), "HEAD")
		self.assertEqual(request.full_url, "https://opensearch:9200/photon")
		self.assertNotIn("synthetic-control-secret", repr(request))

	def test_cli_requires_opt_in_and_sanitizes_transport_errors(self) -> None:
		for enabled, expected in (("NO", 2), ("YES", 1)):
			with self.subTest(enabled=enabled):
				stdout, stderr = io.StringIO(), io.StringIO()
				with (
					patch.dict(os.environ, {"AOS_SECURITY_PROBE": enabled}, clear=True),
					patch.object(probe.sys, "argv", ["probe", "head"]),
					patch.object(probe, "run", side_effect=RuntimeError("private-control-secret")),
					redirect_stdout(stdout),
					redirect_stderr(stderr),
				):
					self.assertEqual(probe.main(), expected)
				self.assertEqual(stdout.getvalue(), "")
				self.assertNotIn("private-control-secret", stderr.getvalue())


if __name__ == "__main__":
	unittest.main()
