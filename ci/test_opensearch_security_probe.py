"""Offline contract and disposable TLS fixture tests for OpenSearch Security probe."""

from __future__ import annotations

import json
import subprocess
import tempfile
import unittest
from pathlib import Path

import yaml
from opensearch_security_probe_client import ROUTES
from prepare_opensearch_security_probe import prepare

ROOT = Path(__file__).resolve().parents[1]
FAKE_READER_HASH = "$2y$12$" + "A" * 53
FAKE_IMPORTER_HASH = "$2y$12$" + "B" * 53


class TestOpenSearchSecurityProbe(unittest.TestCase):
	@classmethod
	def setUpClass(cls) -> None:
		cls.temp = tempfile.TemporaryDirectory(prefix="aos-disposable-security-tests-")
		cls.path = Path(cls.temp.name) / "authz-material"
		prepare(cls.path, FAKE_READER_HASH, FAKE_IMPORTER_HASH)

	@classmethod
	def tearDownClass(cls) -> None:
		cls.temp.cleanup()

	def test_valid_non_demo_certificate_material(self) -> None:
		node = self.path / "node"
		bootstrap = self.path / "bootstrap"
		for path in (
			node / "ca.pem",
			node / "node.pem",
			node / "node-key.pem",
			bootstrap / "ca.pem",
			bootstrap / "admin.pem",
			bootstrap / "admin-key.pem",
		):
			self.assertTrue(path.is_file())
		self.assertFalse((node / "admin-key.pem").exists())
		self.assertFalse((bootstrap / "node-key.pem").exists())
		cert = subprocess.run(
			["openssl", "x509", "-in", str(node / "node.pem"), "-noout", "-ext", "subjectAltName"],
			check=True,
			text=True,
			capture_output=True,
			timeout=10,
		)
		self.assertIn("DNS:opensearch", cert.stdout)
		self.assertEqual((node / "node-key.pem").stat().st_mode & 0o077, 0)

	def test_admin_and_node_certificate_dns_are_distinct(self) -> None:
		node = (self.path / "node/opensearch.yml").read_text(encoding="utf-8")
		self.assertIn("CN=opensearch", node)
		self.assertIn("CN=aos-probe-admin", node)
		self.assertIn("plugins.security.ssl.http.enabled: true", node)
		self.assertIn("clientauth_mode: OPTIONAL", node)
		self.assertNotIn("plugins.security.disabled", node)
		self.assertNotIn("allow_unsafe_democertificates", node)

	def test_securityadmin_directory_upload_has_all_required_yaml(self) -> None:
		"""OpenSearch Security 3.8.0.0 -cd reads mandatory config categories."""
		bootstrap = self.path / "bootstrap"
		required = {
			"config.yml": "config",
			"roles.yml": "roles",
			"roles_mapping.yml": "rolesmapping",
			"internal_users.yml": "internalusers",
			"action_groups.yml": "actiongroups",
			"tenants.yml": "tenants",
			"nodes_dn.yml": "nodesdn",
		}
		for name, config_type in required.items():
			with self.subTest(name=name):
				path = bootstrap / name
				self.assertTrue(path.is_file())
				data = yaml.safe_load(path.read_text(encoding="utf-8"))
				self.assertEqual(data["_meta"], {"type": config_type, "config_version": 2})
		# No new privileges, Dashboard tenancy or demo action groups.
		for name in ("action_groups.yml", "tenants.yml", "nodes_dn.yml"):
			self.assertEqual(
				set(yaml.safe_load((bootstrap / name).read_text(encoding="utf-8"))),
				{"_meta"},
			)
		self.assertFalse((self.path / "node/action_groups.yml").exists())
		self.assertFalse((self.path / "node/tenants.yml").exists())
		self.assertFalse((self.path / "node/nodes_dn.yml").exists())

	def test_securityadmin_runner_preflights_required_mounts(self) -> None:
		script = (ROOT / "ci/run-opensearch-security-probe.sh").read_text(encoding="utf-8")
		self.assertIn("bootstrap helper cannot read the mandatory security configuration files", script)
		self.assertIn('--volume "$MATERIAL/bootstrap:/probe:ro"', script)
		for name in (
			"action_groups.yml",
			"tenants.yml",
			"nodes_dn.yml",
			"internal_users.yml",
			"admin-key.pem",
		):
			self.assertIn(name, script)
		self.assertNotIn("--publish", script)

	def test_probe_roles_limit_indexes_and_actions(self) -> None:
		roles = yaml.safe_load((self.path / "bootstrap/roles.yml").read_text(encoding="utf-8"))
		self.assertEqual(set(roles), {"_meta", "aos_probe_query", "aos_probe_import"})
		for name in ("aos_probe_query", "aos_probe_import"):
			role = roles[name]
			self.assertEqual(len(role["index_permissions"]), 1)
			self.assertEqual(role["index_permissions"][0]["index_patterns"], ["photon"])
			self.assertNotIn("cluster_all", role["cluster_permissions"])
			self.assertNotIn("indices_all", role["index_permissions"][0]["allowed_actions"])
			self.assertNotIn("indices:admin/delete", role["index_permissions"][0]["allowed_actions"])
		query = roles["aos_probe_query"]
		self.assertEqual(query["cluster_permissions"], ["cluster:monitor/health"])
		self.assertEqual(
			query["index_permissions"][0]["allowed_actions"],
			[
				"indices:admin/mappings/get",
				"indices:monitor/stats",
				"indices:admin/refresh",
				"indices:admin/refresh[s]",
				"indices:data/read/search",
			],
		)
		self.assertNotIn("indices:data/write/index", query["index_permissions"][0]["allowed_actions"])

	def test_disposable_importer_has_only_exact_refresh_shard_action(self) -> None:
		"""Match OpenSearch 3.8 TransportShardRefreshAction.NAME exactly."""
		roles = yaml.safe_load((self.path / "bootstrap/roles.yml").read_text(encoding="utf-8"))
		importer = roles["aos_probe_import"]["index_permissions"][0]["allowed_actions"]
		query = roles["aos_probe_query"]["index_permissions"][0]["allowed_actions"]
		self.assertEqual(importer.count("indices:admin/refresh"), 1)
		self.assertEqual(importer.count("indices:admin/refresh[s]"), 1)
		self.assertEqual(query.count("indices:admin/refresh[s]"), 1)
		self.assertNotIn("indices:admin/refresh*", query)
		self.assertEqual(
			{action for action in query if action.startswith("indices:admin/refresh")},
			{"indices:admin/refresh", "indices:admin/refresh[s]"},
		)
		self.assertTrue(all(not action.startswith("indices:data/write/") for action in query))
		self.assertNotIn("indices:admin/refresh*", importer)
		self.assertEqual(
			set(action for action in importer if action.startswith("indices:admin/refresh")),
			{"indices:admin/refresh", "indices:admin/refresh[s]"},
		)
		self.assertNotIn("indices:admin/delete", importer)
		self.assertNotIn("indices:admin/create", query)

	def test_user_role_mapping_is_exact_not_wildcard(self) -> None:
		mapping = yaml.safe_load((self.path / "bootstrap/roles_mapping.yml").read_text(encoding="utf-8"))
		self.assertEqual(mapping["aos_probe_query"]["users"], ["aos-probe-reader"])
		self.assertEqual(mapping["aos_probe_import"]["users"], ["aos-probe-importer"])
		self.assertEqual(mapping["aos_probe_query"]["backend_roles"], [])
		self.assertEqual(mapping["aos_probe_import"]["hosts"], [])

	def test_password_hashes_are_not_plaintext_and_not_shared(self) -> None:
		config = yaml.safe_load((self.path / "bootstrap/internal_users.yml").read_text(encoding="utf-8"))
		self.assertEqual(config["aos-probe-reader"]["hash"], FAKE_READER_HASH)
		self.assertEqual(config["aos-probe-importer"]["hash"], FAKE_IMPORTER_HASH)
		self.assertNotEqual(config["aos-probe-reader"]["hash"], config["aos-probe-importer"]["hash"])
		self.assertFalse((self.path / "node/internal_users.yml").exists())

	def test_incomplete_or_identical_bcrypt_hashes_are_rejected(self) -> None:
		with tempfile.TemporaryDirectory() as root:
			with self.assertRaises(ValueError):
				prepare(Path(root) / "fail", "invalid", FAKE_IMPORTER_HASH)
			with self.assertRaises(ValueError):
				prepare(Path(root) / "fail2", FAKE_READER_HASH, FAKE_READER_HASH)

	def test_runner_is_opt_in_main_only_with_ephemeral_network(self) -> None:
		script_path = ROOT / "ci/run-opensearch-security-probe.sh"
		code = script_path.read_text(encoding="utf-8")
		self.assertEqual(
			subprocess.run(["bash", "-n", str(script_path)], check=False, timeout=5).returncode,
			0,
		)
		for expected in (
			'"$GITHUB_ACTIONS" == "true"',
			'"$GITHUB_REF" == "refs/heads/main"',
			'"$AOS_SECURITY_PROBE_CONFIRM" == "YES"',
			"docker network create --driver bridge --internal",
			"trap cleanup EXIT",
			"DISABLE_INSTALL_DEMO_CONFIG=true",
			"infra/maps/opensearch/production-inventory.json",
		):
			self.assertIn(expected, code)
		for forbidden in (
			"DISABLE_SECURITY_PLUGIN=true",
			"--publish",
			"--network host",
			"-nhnv",
			"docker push",
			"ssh ",
		):
			self.assertNotIn(forbidden, code)

	def test_client_can_only_target_constant_paths(self) -> None:
		self.assertTrue(
			{
				"/_cluster/health",
				"/photon/_refresh",
				"/photon/_mapping",
				"/photon/_search",
				"/photon/_stats",
				"/_bulk",
			}.issubset(ROUTES)
		)
		self.assertNotIn("/_cat/indices/*", ROUTES)
		self.assertNotIn("/.opendistro_security", ROUTES)

	def test_absent_index_diagnostic_is_isolated_and_preserves_roles(self) -> None:
		# A new index is created only in the standalone disposable Security
		# probe's already-existing seed phase, NEVER in the real Photon probe.
		script = (ROOT / "ci/run-opensearch-security-probe.sh").read_text(encoding="utf-8")
		photon = (ROOT / "ci/run-photon-authenticated-gateway-probe.sh").read_text(encoding="utf-8")
		self.assertIn("index_exists_before_create_http", script)
		self.assertIn("index_exists_after_create_http", script)
		self.assertIn("absent-index HEAD denied", script)
		self.assertIn("created-index HEAD denied", script)
		self.assertNotIn("python /probe/client.py seed", photon)
		self.assertIn(
			"run_disposable_opensearch_security_probe",
			(ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8"),
		)
		self.assertIn("/_plugins/_security/authinfo", ROUTES)
		self.assertNotIn("/_plugins/_security/api/roles/aos_probe_import", ROUTES)
		self.assertNotIn("/_plugins/_security/api/internalusers", ROUTES)

	def test_real_photon_gateway_evidence_is_still_blocked(self) -> None:
		plan = json.loads(
			(ROOT / "infra/maps/opensearch/photon-compatibility.json").read_text(encoding="utf-8")
		)
		self.assertFalse(any(plan["evidence_gates"].values()))
		evidence = json.loads(
			(ROOT / "infra/maps/opensearch/photon-authz-evidence.json").read_text(encoding="utf-8")
		)
		self.assertFalse(evidence["security_boundary"]["runtime_tls_authentication_verified"])


if __name__ == "__main__":
	unittest.main()
