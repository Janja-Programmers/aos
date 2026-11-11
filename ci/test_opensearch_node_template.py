"""Contract tests for the fail-closed OpenSearch production node template."""

from __future__ import annotations

import unittest
from pathlib import Path

import yaml
from validate_opensearch_node_template import (
	DEFAULT_TEMPLATE,
	INITIAL_TEMPLATE,
	validate_initial_template,
	validate_template,
)


class TestOpenSearchNodeTemplate(unittest.TestCase):
	def setUp(self) -> None:
		self.original = Path(DEFAULT_TEMPLATE).read_text(encoding="utf-8")
		self.config = yaml.safe_load(self.original)

	def check_rejected(self, mutation: dict) -> None:
		modified = self.config | mutation
		self.assertTrue(validate_template(yaml.safe_dump(modified)))

	def test_reviewed_template_stays_non_deployable(self) -> None:
		self.assertEqual(validate_template(self.original), [])
		self.assertIn("__AOS_NODE_PRIVATE_IP__", self.original)

	def test_rejects_http_without_tls(self) -> None:
		self.check_rejected({"plugins.security.ssl.http.enabled": False})

	def test_rejects_transport_tls_hostname_bypass(self) -> None:
		self.check_rejected({"transport.ssl.enforce_hostname_verification": False})

	def test_rejects_public_bind(self) -> None:
		self.check_rejected({"network.bind_host": "0.0.0.0"})

	def test_rejects_demo_security(self) -> None:
		self.check_rejected({"plugins.security.allow_unsafe_democertificates": True})

	def test_rejects_single_node_and_bootstrap_persistence(self) -> None:
		self.check_rejected({"discovery.type": "single-node"})
		self.check_rejected({"cluster.initial_cluster_manager_nodes": ["aos-maps-prod"]})

	def test_rejects_missing_peer_or_certificates(self) -> None:
		self.check_rejected({"discovery.seed_hosts": ["localhost:9300"]})
		self.check_rejected({"plugins.security.nodes_dn": ["CN=shared-node"]})

	def test_rejects_missing_administrator(self) -> None:
		self.check_rejected({"plugins.security.authcz.admin_dn": []})



class TestSingleHostReviewTemplate(unittest.TestCase):
	def setUp(self) -> None:
		self.raw = Path(INITIAL_TEMPLATE).read_text(encoding="utf-8")
		self.cfg = yaml.safe_load(self.raw)

	def reject(self, changes: dict) -> None:
		self.assertTrue(validate_initial_template(yaml.safe_dump(self.cfg | changes)))

	def test_secure_single_host_template_is_deliberately_not_deployable(self) -> None:
		self.assertEqual(validate_initial_template(self.raw), [])
		self.assertEqual(self.cfg["discovery.type"], "single-node")
		self.assertIn("__AOS_SINGLE_NODE_PRIVATE_IP__", self.raw)
		self.assertIn("__AOS_ADMIN_CERT_DN__", self.raw)
		self.assertNotIn("OPENSEARCH_INITIAL_ADMIN_PASSWORD", self.raw)

	def test_rejects_public_bind_or_missing_identity(self) -> None:
		self.reject({"network.bind_host": "0.0.0.0"})
		self.reject({"node.name": "aos-maps-prod"})
		self.reject({"plugins.security.nodes_dn": ["*"]})

	def test_rejects_security_and_transport_downgrades(self) -> None:
		self.reject({"plugins.security.disabled": True})
		self.reject({"plugins.security.ssl.http.enabled": False})
		self.reject({"plugins.security.ssl.transport.enabled": False})
		self.reject({"transport.ssl.enforce_hostname_verification": False})
		self.reject({"plugins.security.allow_unsafe_democertificates": True})

	def test_rejects_bootstrap_shortcuts_and_unknown_settings(self) -> None:
		self.reject({"discovery.seed_hosts": ["localhost:9300"]})
		self.reject({"cluster.initial_cluster_manager_nodes": ["aos-maps-prod"]})
		self.reject({"plugins.security.authcz.admin_dn": []})
		self.reject({"discovery.type": "zen"})
		self.reject({"plugins.security.ssl.http.pemkey_filepath": "/tmp/demo-key.pem"})



if __name__ == "__main__":
	unittest.main()
