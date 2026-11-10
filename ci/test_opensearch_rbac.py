"""Negative tests for OpenSearch Photon query/import RBAC boundaries."""

from __future__ import annotations

import copy
import unittest

import yaml
from validate_opensearch_rbac import POLICY_DIR, check_rbac


class TestOpenSearchRBAC(unittest.TestCase):
	def setUp(self) -> None:
		self.roles_text = (POLICY_DIR / "roles.yml.template").read_text(encoding="utf-8")
		self.mappings_text = (POLICY_DIR / "roles_mapping.yml.template").read_text(encoding="utf-8")
		self.roles = yaml.safe_load(self.roles_text)
		self.mappings = yaml.safe_load(self.mappings_text)

	def _assert_rejected(self, roles: dict | None = None, mappings: dict | None = None) -> None:
		roles_text = yaml.safe_dump(roles if roles is not None else self.roles)
		mappings_text = yaml.safe_dump(mappings if mappings is not None else self.mappings)
		self.assertTrue(check_rbac(roles_text, mappings_text))

	def test_initial_templates_follow_policy(self) -> None:
		self.assertEqual(check_rbac(self.roles_text, self.mappings_text), [])

	def test_query_must_not_get_write_or_admin(self) -> None:
		roles = copy.deepcopy(self.roles)
		roles["aos_photon_query"]["index_permissions"][0]["allowed_actions"].append(
			"indices:data/write/index"
		)
		self._assert_rejected(roles=roles)
		roles = copy.deepcopy(self.roles)
		roles["aos_photon_query"]["cluster_permissions"] = ["cluster_all"]
		self._assert_rejected(roles=roles)

	def test_query_index_must_be_exact(self) -> None:
		roles = copy.deepcopy(self.roles)
		roles["aos_photon_query"]["index_permissions"][0]["index_patterns"] = ["*"]
		self._assert_rejected(roles=roles)
		roles["aos_photon_query"]["index_permissions"][0]["index_patterns"] = ["photon*"]
		self._assert_rejected(roles=roles)

	def test_import_privileges_remain_disabled(self) -> None:
		roles = copy.deepcopy(self.roles)
		roles["aos_photon_import"]["index_permissions"] = [
			{"index_patterns": ["photon"], "allowed_actions": ["indices:data/write/bulk"]}
		]
		self._assert_rejected(roles=roles)

	def test_rejects_wildcard_users(self) -> None:
		mappings = copy.deepcopy(self.mappings)
		mappings["aos_photon_query"]["users"] = ["*"]
		self._assert_rejected(mappings=mappings)

	def test_rejects_host_or_backend_role_mapping(self) -> None:
		mappings = copy.deepcopy(self.mappings)
		mappings["aos_photon_query"]["hosts"] = ["*"]
		self._assert_rejected(mappings=mappings)
		mappings = copy.deepcopy(self.mappings)
		mappings["aos_photon_query"]["backend_roles"] = ["all_access"]
		self._assert_rejected(mappings=mappings)

	def test_rejects_identity_reuse(self) -> None:
		mappings = copy.deepcopy(self.mappings)
		mappings["aos_photon_import"]["users"] = mappings["aos_photon_query"]["users"]
		self._assert_rejected(mappings=mappings)

	def test_rejects_unexpected_role(self) -> None:
		roles = copy.deepcopy(self.roles)
		roles["all_access"] = roles["aos_photon_query"]
		self._assert_rejected(roles=roles)

	def test_rejects_unreviewed_role_fields(self) -> None:
		roles = copy.deepcopy(self.roles)
		roles["aos_photon_query"]["static"] = True
		self._assert_rejected(roles=roles)

	def test_rejects_duplicate_yaml_keys(self) -> None:
		self.assertTrue(
			check_rbac(
				self.roles_text + "\naos_photon_query: {}\n",
				self.mappings_text,
			)
		)

	def test_rejects_invalid_yaml(self) -> None:
		self.assertTrue(check_rbac("not: [valid", self.mappings_text))


if __name__ == "__main__":
	unittest.main()
