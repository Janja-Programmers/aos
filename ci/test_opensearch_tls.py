"""Disposable X.509 contract tests for OpenSearch TLS preflight."""

from __future__ import annotations

import copy
import json
import subprocess
import tempfile
import unittest
from pathlib import Path

from validate_opensearch_tls import ROOT, check_inventory, verify_bundle


def _run(*args: str) -> None:
	result = subprocess.run(["openssl", *args], capture_output=True, text=True, check=False, timeout=20)
	if result.returncode:
		raise RuntimeError("test OpenSSL fixture generation failed")


class TestOpenSearchTLS(unittest.TestCase):
	@classmethod
	def setUpClass(cls) -> None:
		cls.temporary = tempfile.TemporaryDirectory(prefix="aos-tls-test-")
		cls.root = Path(cls.temporary.name)
		_run(
			"req",
			"-x509",
			"-newkey",
			"ec",
			"-pkeyopt",
			"ec_paramgen_curve:P-256",
			"-nodes",
			"-keyout",
			str(cls.root / "ca-key.pem"),
			"-out",
			str(cls.root / "ca.pem"),
			"-days",
			"70",
			"-subj",
			"/CN=AOS-Test-CA",
			"-addext",
			"basicConstraints=critical,CA:TRUE",
			"-addext",
			"keyUsage=critical,keyCertSign,cRLSign",
		)
		cls.plan = {
			"schema_version": 1,
			"deployment_mode": "independent_cluster",
			"cluster_name": "photon",
			"nodes": [
				{
					"name": f"maps-test-{i}",
					"private_ip": f"10.77.40.{10 + i}",
					"status": "verified",
				}
				for i in range(1, 4)
			],
		}
		cls.bundle = {
			"schema_version": 1,
			"cluster_name": "photon",
			"ca_cert": "ca.pem",
			"nodes": [],
			"admin": {"subject_dn": "CN=security-admin", "cert": "admin.pem", "key": "admin-key.pem"},
		}
		for i in range(1, 4):
			cls._issue(f"node-{i}", f"maps-{i}.aos.internal", f"10.77.40.{10 + i}")
			cls.bundle["nodes"].append(
				{
					"name": f"maps-test-{i}",
					"private_ip": f"10.77.40.{10 + i}",
					"dns": f"maps-{i}.aos.internal",
					"subject_dn": f"CN=node-{i}",
					"cert": f"node-{i}.pem",
					"key": f"node-{i}-key.pem",
				}
			)
		cls._issue("admin", None, None)

	@classmethod
	def tearDownClass(cls) -> None:
		cls.temporary.cleanup()

	@classmethod
	def _issue(cls, name: str, dns: str | None, ip: str | None, *, days: int = 60) -> None:
		key = cls.root / f"{name}-key.pem"
		csr = cls.root / f"{name}.csr"
		cert = cls.root / f"{name}.pem"
		subject = "security-admin" if name == "admin" else name
		_run(
			"req",
			"-newkey",
			"ec",
			"-pkeyopt",
			"ec_paramgen_curve:P-256",
			"-nodes",
			"-keyout",
			str(key),
			"-out",
			str(csr),
			"-subj",
			f"/CN={subject}",
		)
		key.chmod(0o600)
		extensions = cls.root / f"{name}.ext"
		if dns and ip:
			extensions.write_text(
				"basicConstraints=critical,CA:FALSE\n"
				"keyUsage=critical,digitalSignature\n"
				"extendedKeyUsage=serverAuth,clientAuth\n"
				f"subjectAltName=DNS:{dns},IP:{ip}\n",
				encoding="utf-8",
			)
		else:
			extensions.write_text(
				"basicConstraints=critical,CA:FALSE\n"
				"keyUsage=critical,digitalSignature\n"
				"extendedKeyUsage=clientAuth\n",
				encoding="utf-8",
			)
		_run(
			"x509",
			"-req",
			"-in",
			str(csr),
			"-CA",
			str(cls.root / "ca.pem"),
			"-CAkey",
			str(cls.root / "ca-key.pem"),
			"-CAcreateserial",
			"-out",
			str(cert),
			"-days",
			str(days),
			"-extfile",
			str(extensions),
		)

	def test_genuine_signed_certificate_bundle_passes(self) -> None:
		self.assertEqual(verify_bundle(self.bundle, self.plan, self.root), [])

	def test_initial_single_host_tls_bundle_requires_one_verified_leaf(self) -> None:
		plan = copy.deepcopy(self.plan)
		plan["deployment_mode"] = "single_host_initial"
		plan["nodes"] = [plan["nodes"][0]]
		bundle = copy.deepcopy(self.bundle)
		bundle["nodes"] = [bundle["nodes"][0]]
		self.assertEqual(verify_bundle(bundle, plan, self.root), [])
		for bad in (
			self.bundle,
			{**bundle, "nodes": []},
		):
			self.assertTrue(check_inventory(bad, plan))
		bad = copy.deepcopy(plan)
		bad["nodes"][0]["status"] = "host_prepared"
		self.assertTrue(any("independently verified" in e for e in check_inventory(bundle, bad)))

	def test_tls_preflight_rejects_ambiguous_deployment_mode(self) -> None:
		plan = copy.deepcopy(self.plan)
		plan.pop("deployment_mode")
		self.assertTrue(any("mode" in e for e in check_inventory(self.bundle, plan)))
		for invalid in ([], {}, 0, None):
			plan = copy.deepcopy(self.plan)
			plan["deployment_mode"] = invalid
			self.assertTrue(any("mode" in e for e in check_inventory(self.bundle, plan)))

	def test_unprovisioned_example_fails_closed(self) -> None:
		path = ROOT / "infra/maps/opensearch/tls/certificate-inventory.example.json"
		example = json.loads(path.read_text(encoding="utf-8"))
		self.assertTrue(check_inventory(example, self.plan))

	def test_wrong_hostname_is_rejected(self) -> None:
		bundle = copy.deepcopy(self.bundle)
		bundle["nodes"][0]["dns"] = "wrong-host.aos.internal"
		self.assertTrue(
			any("hostname" in e or "SAN" in e for e in verify_bundle(bundle, self.plan, self.root))
		)

	def test_reused_key_or_certificate_is_rejected(self) -> None:
		bundle = copy.deepcopy(self.bundle)
		bundle["nodes"][1]["key"] = bundle["nodes"][0]["key"]
		self.assertTrue(verify_bundle(bundle, self.plan, self.root))
		bundle = copy.deepcopy(self.bundle)
		bundle["admin"]["cert"] = bundle["nodes"][0]["cert"]
		self.assertTrue(verify_bundle(bundle, self.plan, self.root))

	def test_private_key_permissions_are_checked(self) -> None:
		key = self.root / self.bundle["nodes"][0]["key"]
		key.chmod(0o644)
		try:
			self.assertTrue(any("permissions" in e for e in verify_bundle(self.bundle, self.plan, self.root)))
		finally:
			key.chmod(0o600)

	def test_ca_expiration_window_is_enforced(self) -> None:
		self._issue("short", "short.aos.internal", "10.77.40.11", days=1)
		bundle = copy.deepcopy(self.bundle)
		bundle["nodes"][0]["cert"] = "short.pem"
		bundle["nodes"][0]["key"] = "short-key.pem"
		bundle["nodes"][0]["dns"] = "short.aos.internal"
		bundle["nodes"][0]["subject_dn"] = "CN=short"
		self.assertTrue(any("30 days" in e for e in verify_bundle(bundle, self.plan, self.root)))

	def test_unverified_node_is_rejected(self) -> None:
		plan = copy.deepcopy(self.plan)
		plan["nodes"][1]["status"] = "not_provisioned"
		self.assertTrue(any("independently verified" in e for e in check_inventory(self.bundle, plan)))

	def test_mismatch_with_canonical_ip_is_rejected(self) -> None:
		bundle = copy.deepcopy(self.bundle)
		bundle["nodes"][1]["private_ip"] = "10.77.40.70"
		self.assertTrue(any("differs" in e for e in check_inventory(bundle, self.plan)))

	def test_admin_dn_must_be_distinct(self) -> None:
		bundle = copy.deepcopy(self.bundle)
		bundle["admin"]["subject_dn"] = bundle["nodes"][0]["subject_dn"]
		self.assertTrue(any("distinct" in e for e in check_inventory(bundle, self.plan)))

	def test_certificate_directory_in_source_tree_is_rejected(self) -> None:
		self.assertTrue(any("repository" in e for e in verify_bundle(self.bundle, self.plan, ROOT)))


if __name__ == "__main__":
	unittest.main()
