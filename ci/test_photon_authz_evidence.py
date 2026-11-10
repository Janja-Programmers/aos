"""Negative tests for real Photon wire provenance and RBAC candidate contract."""

from __future__ import annotations

import copy
import json
import unittest

import yaml
from photon_gateway_experiment import CANDIDATE_ROUTES
from validate_photon_authz_evidence import CONTRACT, ROLES, check_contract


class TestPhotonAuthorizationEvidence(unittest.TestCase):
	@classmethod
	def setUpClass(cls) -> None:
		cls.contract = json.loads(CONTRACT.read_text(encoding="utf-8"))
		cls.roles = ROLES.read_text(encoding="utf-8")

	def check(self, contract: dict | None = None, roles: str | None = None) -> list[str]:
		return check_contract(
			self.contract if contract is None else contract,
			self.roles if roles is None else roles,
		)

	def test_actual_disposable_wire_summary_is_accepted(self) -> None:
		self.assertEqual(self.check(), [])

	def test_evidence_cannot_claim_plugin_authentication_or_tls(self) -> None:
		for field in ("security_plugin_enabled", "tls_verified", "authorization_verified"):
			with self.subTest(field=field):
				contract = copy.deepcopy(self.contract)
				contract["evidence"][field] = True
				self.assertTrue(self.check(contract))

	def test_observed_startup_refresh_cannot_be_removed(self) -> None:
		contract = copy.deepcopy(self.contract)
		del contract["observed"]["serve_forwarded"]["POST /photon/_refresh 2xx"]
		self.assertTrue(self.check(contract))

	def test_no_unobserved_write_can_be_added_as_serving(self) -> None:
		contract = copy.deepcopy(self.contract)
		contract["observed"]["serve_forwarded"]["PUT /photon/_mapping 2xx"] = 1
		self.assertTrue(self.check(contract))

	def test_import_deletion_must_not_be_fabricated(self) -> None:
		contract = copy.deepcopy(self.contract)
		contract["observed"]["import_forwarded"]["DELETE /photon 2xx"] = 1
		self.assertTrue(self.check(contract))

	def test_recorder_denial_does_not_prove_security_plugin(self) -> None:
		contract = copy.deepcopy(self.contract)
		contract["security_boundary"]["open_search_security_plugin_authorization_verified"] = True
		self.assertTrue(self.check(contract))

	def test_candidate_action_expansion_is_rejected(self) -> None:
		contract = copy.deepcopy(self.contract)
		contract["serving_action_candidates"]["POST /photon/_search"] = ["indices:data/write/index"]
		self.assertTrue(self.check(contract))

	def test_query_role_must_remain_read_only(self) -> None:
		roles = yaml.safe_load(self.roles)
		roles["aos_photon_query"]["cluster_permissions"] = ["cluster_all"]
		self.assertTrue(self.check(roles=yaml.safe_dump(roles)))
		roles = yaml.safe_load(self.roles)
		roles["aos_photon_query"]["index_permissions"][0]["allowed_actions"].append("indices:admin/refresh")
		self.assertTrue(self.check(roles=yaml.safe_dump(roles)))

	def test_import_role_must_remain_disabled(self) -> None:
		roles = yaml.safe_load(self.roles)
		roles["aos_photon_import"]["index_permissions"] = [
			{"index_patterns": ["photon"], "allowed_actions": ["indices:data/write/bulk"]}
		]
		self.assertTrue(self.check(roles=yaml.safe_dump(roles)))

	def test_synthetic_gateway_gap_is_explicit_not_faked(self) -> None:
		observed_serving = {
			(" ".join(key.split()[:2])) for key in self.contract["observed"]["serve_forwarded"]
		}
		refresh = ("POST", "/photon/_refresh")
		self.assertIn("POST /photon/_refresh", observed_serving)
		self.assertNotIn(refresh, CANDIDATE_ROUTES)
		self.assertTrue(
			all(
				value is False
				for key, value in self.contract["security_boundary"].items()
				if key.endswith("_verified")
			)
		)

	def test_require_non_demo_identities_and_isolated_environment(self) -> None:
		contract = copy.deepcopy(self.contract)
		contract["next_experiment"]["security_plugin"] = "disabled"
		self.assertTrue(self.check(contract))
		contract = copy.deepcopy(self.contract)
		contract["next_experiment"]["deployment_environment"] = "aos-maps-prod"
		self.assertTrue(self.check(contract))


if __name__ == "__main__":
	unittest.main()
