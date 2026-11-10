"""Validate non-deployable OpenSearch RBAC templates; never provisions identities."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
POLICY_DIR = ROOT / "infra/maps/opensearch/security"
EXPECTED_ROLE_KEYS = {
	"reserved",
	"hidden",
	"cluster_permissions",
	"index_permissions",
	"tenant_permissions",
}
EXPECTED_MAPPING_KEYS = {
	"reserved",
	"hidden",
	"users",
	"backend_roles",
	"and_backend_roles",
	"hosts",
}
ROLE_NAMES = {"aos_photon_query", "aos_photon_import"}


class UniqueKeyLoader(yaml.SafeLoader):
	"""Safe YAML loader that refuses duplicate mapping keys."""


def _construct_unique_mapping(loader: UniqueKeyLoader, node: yaml.MappingNode) -> dict:
	mapping: dict = {}
	for key_node, value_node in node.value:
		key = loader.construct_object(key_node, deep=True)
		if key in mapping:
			raise yaml.constructor.ConstructorError(None, None, "duplicate YAML key", key_node.start_mark)
		mapping[key] = loader.construct_object(value_node, deep=True)
	return mapping


UniqueKeyLoader.add_constructor(
	yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _construct_unique_mapping
)


def _parse(raw: str, label: str, errors: list[str]) -> dict:
	try:
		loader = UniqueKeyLoader(raw)
		try:
			data = loader.get_single_data()
		finally:
			loader.dispose()
	except (yaml.YAMLError, TypeError, ValueError):
		errors.append(f"{label}: invalid or duplicate-key YAML")
		return {}
	if not isinstance(data, dict):
		errors.append(f"{label}: root must be a mapping")
		return {}
	return data


def _meta(data: dict, name: str, expected_type: str, errors: list[str]) -> None:
	if set(data) != ROLE_NAMES | {"_meta"}:
		errors.append(f"{name}: unexpected or missing role entries")
	if data.get("_meta") != {"type": expected_type, "config_version": 2}:
		errors.append(f"{name}: unsupported OpenSearch security configuration schema")


def check_rbac(roles_yaml: str, mappings_yaml: str) -> list[str]:
	"""Pin the smallest reviewed permissions; any privilege expansion fails."""
	errors: list[str] = []
	roles = _parse(roles_yaml, "roles", errors)
	mappings = _parse(mappings_yaml, "rolesmapping", errors)
	if errors:
		return errors
	_meta(roles, "roles", "roles", errors)
	_meta(mappings, "rolesmapping", "rolesmapping", errors)
	for name in sorted(ROLE_NAMES):
		role = roles.get(name)
		mapping = mappings.get(name)
		if not isinstance(role, dict) or set(role) != EXPECTED_ROLE_KEYS:
			errors.append(f"{name}: missing or unreviewed role fields")
			continue
		if role.get("reserved") is not False or role.get("hidden") is not False:
			errors.append(f"{name}: role flags differ from reviewed policy")
		if role.get("cluster_permissions") != [] or role.get("tenant_permissions") != []:
			errors.append(f"{name}: cluster and tenant privileges are forbidden")
		if not isinstance(mapping, dict) or set(mapping) != EXPECTED_MAPPING_KEYS:
			errors.append(f"{name}: missing or unreviewed mapping fields")
			continue
		if mapping.get("reserved") is not False or mapping.get("hidden") is not False:
			errors.append(f"{name}: role mapping flags differ from reviewed policy")
		for field in ("backend_roles", "and_backend_roles", "hosts"):
			if mapping.get(field) != []:
				errors.append(f"{name}: mapping by {field} is not approved")

	query = roles.get("aos_photon_query")
	if isinstance(query, dict) and query.get("index_permissions") != [
		{
			"index_patterns": ["photon"],
			"allowed_actions": ["indices:data/read/search"],
		}
	]:
		errors.append("query role must grant only search on the exact photon index")
	importer = roles.get("aos_photon_import")
	if isinstance(importer, dict) and importer.get("index_permissions") != []:
		errors.append("import role must remain disabled until request evidence is reviewed")

	expected_users = {
		"aos_photon_query": ["__AOS_PHOTON_QUERY_USER__"],
		"aos_photon_import": ["__AOS_PHOTON_IMPORT_USER__"],
	}
	for name, users in expected_users.items():
		mapping = mappings.get(name)
		if isinstance(mapping, dict) and mapping.get("users") != users:
			errors.append(f"{name}: mapping must contain only its unresolved identity placeholder")
	return errors


def main() -> int:
	parser = argparse.ArgumentParser(description=__doc__)
	parser.add_argument("--roles", type=Path, default=POLICY_DIR / "roles.yml.template")
	parser.add_argument("--mappings", type=Path, default=POLICY_DIR / "roles_mapping.yml.template")
	args = parser.parse_args()
	try:
		roles = args.roles.read_text(encoding="utf-8")
		mappings = args.mappings.read_text(encoding="utf-8")
	except OSError:
		print("RBAC policy BLOCKED: template file missing or unreadable", file=sys.stderr)
		return 2
	errors = check_rbac(roles, mappings)
	if errors:
		for error in errors:
			print(f"RBAC policy BLOCKED: {error}", file=sys.stderr)
		return 1
	print("OpenSearch RBAC templates VALID (non-deployable; import privilege disabled)")
	return 0


if __name__ == "__main__":
	sys.exit(main())
