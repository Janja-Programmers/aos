"""Contract tests for the Photon 1.2.0 OpenSearch protocol/evidence inventory."""

from __future__ import annotations

import copy
import json
import subprocess
import sys
import unittest

import yaml
from validate_photon_compatibility import DEFAULT_PLAN, ROOT, validate_contract


class TestPhotonCompatibility(unittest.TestCase):
	@classmethod
	def setUpClass(cls) -> None:
		cls.plan = json.loads(DEFAULT_PLAN.read_text(encoding="utf-8"))
		cls.dockerfile = (ROOT / "infra/maps/photon/Dockerfile").read_text(encoding="utf-8")
		cls.compose = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
		cls.roles = (ROOT / "infra/maps/opensearch/security/roles.yml.template").read_text(encoding="utf-8")

	def check(
		self,
		plan: dict | None = None,
		*,
		dockerfile: str | None = None,
		compose: str | None = None,
		roles: str | None = None,
	) -> list[str]:
		return validate_contract(
			self.plan if plan is None else plan,
			self.dockerfile if dockerfile is None else dockerfile,
			self.compose if compose is None else compose,
			self.roles if roles is None else roles,
		)

	def test_source_contract_is_valid_but_not_runtime_verified(self) -> None:
		self.assertEqual(self.check(), [])
		self.assertFalse(any(self.plan["evidence_gates"].values()))
		self.assertTrue(all(not item["wire_observed"] for item in self.plan["source_operations"]))

	def test_runtime_evidence_gate_fails_closed(self) -> None:
		result = subprocess.run(
			[sys.executable, str(ROOT / "ci/validate_photon_compatibility.py"), "--require-runtime-evidence"],
			check=False,
			capture_output=True,
			text=True,
			timeout=10,
		)
		self.assertEqual(result.returncode, 1)
		self.assertIn("NOT VERIFIED", result.stderr)

	def test_rejects_missing_or_duplicate_source_operation(self) -> None:
		plan = copy.deepcopy(self.plan)
		plan["source_operations"].pop()
		self.assertTrue(self.check(plan))
		plan = copy.deepcopy(self.plan)
		plan["source_operations"][0] = plan["source_operations"][1]
		self.assertTrue(self.check(plan))

	def test_rejects_fabricated_wire_observation(self) -> None:
		plan = copy.deepcopy(self.plan)
		plan["source_operations"][0]["wire_observed"] = True
		self.assertTrue(any("observed wire traffic" in x for x in self.check(plan)))

	def test_rejects_asserted_gateway_success(self) -> None:
		plan = copy.deepcopy(self.plan)
		plan["evidence_gates"]["private_http_to_verified_https_gateway_verified"] = True
		self.assertTrue(self.check(plan))
		plan = copy.deepcopy(self.plan)
		plan["policy"]["gateway_policy_status"] = "approved"
		self.assertTrue(self.check(plan))

	def test_rejects_unsafe_transport_changes(self) -> None:
		plan = copy.deepcopy(self.plan)
		plan["transport"]["upstream_hostname_validation_required"] = False
		self.assertTrue(self.check(plan))
		plan = copy.deepcopy(self.plan)
		plan["transport"]["cleartext_ingress_scope"] = "0.0.0.0"
		self.assertTrue(self.check(plan))

	def test_requires_audited_metrics_configuration(self) -> None:
		self.assertTrue(
			self.check(
				compose=self.compose.replace(
					'PHOTON_METRICS_ENABLED: "true"', 'PHOTON_METRICS_ENABLED: "false"'
				)
			)
		)
		plan = copy.deepcopy(self.plan)
		plan["staging_checkpoint"]["synonyms_installed"] = True
		self.assertTrue(self.check(plan))

	def test_rejects_unreviewed_artifact_or_version(self) -> None:
		plan = copy.deepcopy(self.plan)
		plan["artifact_digest_source"] = "unreviewed-source"
		self.assertTrue(self.check(plan))
		self.assertTrue(
			self.check(
				dockerfile=self.dockerfile.replace("ARG PHOTON_JAR_SHA256=", "ARG PHOTON_JAR_SHA256=bad")
			)
		)
		plan = copy.deepcopy(self.plan)
		plan["photon_release"] = "1.3.0"
		self.assertTrue(self.check(plan))

	def test_rejects_query_role_privilege_expansion(self) -> None:
		roles = yaml.safe_load(self.roles)
		roles["aos_photon_query"]["cluster_permissions"] = ["cluster_all"]
		self.assertTrue(self.check(roles=yaml.safe_dump(roles)))
		roles = yaml.safe_load(self.roles)
		roles["aos_photon_query"]["index_permissions"][0]["allowed_actions"].append("indices:data/write/bulk")
		self.assertTrue(self.check(roles=yaml.safe_dump(roles)))

	def test_rejects_importer_privilege_expansion(self) -> None:
		roles = yaml.safe_load(self.roles)
		roles["aos_photon_import"]["index_permissions"] = [
			{"index_patterns": ["photon"], "allowed_actions": ["indices:admin/delete"]}
		]
		self.assertTrue(self.check(roles=yaml.safe_dump(roles)))


if __name__ == "__main__":
	unittest.main()
