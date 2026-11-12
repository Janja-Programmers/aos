"""Create disposable, non-demo TLS and Security-plugin config for an isolated CI probe.

No credentials or certs are committed; neither the generator nor generated files
are a deployment specification. All material lives in the GitHub runner temp dir.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

HASH_PATTERN = re.compile(r"\$2[aby]\$[0-9]{2}\$[./A-Za-z0-9]{53}\Z")


def _openssl(*args: str) -> None:
	result = subprocess.run(["openssl", *args], check=False, capture_output=True, timeout=20)
	if result.returncode:
		raise RuntimeError("disposable OpenSSL certificate generation failed")


def _write(path: Path, contents: str, *, mode: int = 0o644) -> None:
	path.write_text(contents, encoding="utf-8")
	path.chmod(mode)


def _leaf(root: Path, ca_key: Path, ca_cert: Path, *, name: str, server: bool) -> None:
	key = root / f"{name}-key.pem"
	csr = root / f"{name}.csr"
	cert = root / f"{name}.pem"
	ext = root / f"{name}.ext"
	_openssl(
		"req",
		"-new",
		"-newkey",
		"ec",
		"-pkeyopt",
		"ec_paramgen_curve:P-256",
		"-nodes",
		"-subj",
		f"/CN={name}",
		"-keyout",
		str(key),
		"-out",
		str(csr),
	)
	extensions = [
		"basicConstraints=critical,CA:FALSE",
		"keyUsage=critical,digitalSignature",
		"extendedKeyUsage=serverAuth,clientAuth" if server else "extendedKeyUsage=clientAuth",
	]
	if server:
		extensions.append("subjectAltName=DNS:opensearch")
	_write(ext, "\n".join(extensions) + "\n")
	_openssl(
		"x509",
		"-req",
		"-in",
		str(csr),
		"-CA",
		str(ca_cert),
		"-CAkey",
		str(ca_key),
		"-CAcreateserial",
		"-days",
		"2",
		"-out",
		str(cert),
		"-extfile",
		str(ext),
	)
	key.chmod(0o600)


def prepare(
	root: Path,
	reader_hash: str,
	importer_hash: str,
	*,
	audit_diagnostic: bool = False,
	importer_get_trial: bool = False,
	photon_gateway_trial: bool = False,
) -> None:
	"""Generate CA/leaf material with distinct serving and bootstrap key paths."""
	if photon_gateway_trial and (audit_diagnostic or not importer_get_trial):
		raise ValueError("gateway index-get trial requires isolated non-audit import mode")
	if importer_get_trial and not (audit_diagnostic or photon_gateway_trial):
		raise ValueError("index-get grant requires the disposable audit experiment or gateway trial")
	if not HASH_PATTERN.fullmatch(reader_hash) or not HASH_PATTERN.fullmatch(importer_hash):
		raise ValueError("both unique bcrypt hashes are required")
	if reader_hash == importer_hash:
		raise ValueError("query and importer passwords must be different")
	if root.exists() and any(root.iterdir()):
		raise ValueError("probe material root must be empty")
	root.mkdir(mode=0o700, parents=True, exist_ok=True)
	node = root / "node"
	bootstrap = root / "bootstrap"
	node.mkdir(mode=0o755)
	bootstrap.mkdir(mode=0o755)
	ca_key = root / "ca-key.pem"
	ca = root / "ca.pem"
	_openssl(
		"req",
		"-x509",
		"-newkey",
		"ec",
		"-pkeyopt",
		"ec_paramgen_curve:P-256",
		"-nodes",
		"-days",
		"2",
		"-subj",
		"/CN=aos-probe-ca",
		"-keyout",
		str(ca_key),
		"-out",
		str(ca),
		"-addext",
		"basicConstraints=critical,CA:TRUE",
		"-addext",
		"keyUsage=critical,keyCertSign,cRLSign",
	)
	ca_key.chmod(0o600)
	_leaf(root, ca_key, ca, name="opensearch", server=True)
	_leaf(root, ca_key, ca, name="aos-probe-admin", server=False)
	for folder in (node, bootstrap):
		shutil.copyfile(ca, folder / "ca.pem")
		(folder / "ca.pem").chmod(0o644)
	for filename in ("opensearch.pem", "opensearch-key.pem"):
		shutil.copyfile(
			root / filename, node / ("node.pem" if filename == "opensearch.pem" else "node-key.pem")
		)
	for filename in ("aos-probe-admin.pem", "aos-probe-admin-key.pem"):
		shutil.copyfile(
			root / filename,
			bootstrap / ("admin.pem" if filename == "aos-probe-admin.pem" else "admin-key.pem"),
		)
	(node / "node-key.pem").chmod(0o600)
	(bootstrap / "admin-key.pem").chmod(0o600)

	_write(
		node / "opensearch.yml",
		"""cluster.name: photon
node.name: opensearch
network.host: 0.0.0.0
discovery.type: single-node
plugins.security.ssl.transport.pemcert_filepath: node.pem
plugins.security.ssl.transport.pemkey_filepath: node-key.pem
plugins.security.ssl.transport.pemtrustedcas_filepath: ca.pem
plugins.security.ssl.http.enabled: true
plugins.security.ssl.http.clientauth_mode: OPTIONAL
plugins.security.ssl.http.pemcert_filepath: node.pem
plugins.security.ssl.http.pemkey_filepath: node-key.pem
plugins.security.ssl.http.pemtrustedcas_filepath: ca.pem
plugins.security.nodes_dn:
  - CN=opensearch
plugins.security.authcz.admin_dn:
  - CN=aos-probe-admin
plugins.security.allow_default_init_securityindex: false
plugins.security.restapi.roles_enabled: []
""",
	)

	# Transport audit is enabled only on the standalone disposable node.
	# The real Photon/gateway experiment calls prepare() with this flag false.
	if audit_diagnostic:
		# PR #55 proved the threadpool-size=0 override prevents verified TLS.
		# Retain a baseline control and the proven TLS-ready debug-only variant.
		base_config = (node / "opensearch.yml").read_text(encoding="utf-8")
		_write(node / "opensearch-baseline.yml", base_config)
		_write(node / "opensearch.yml", base_config + "plugins.security.audit.type: debug\n")
		_write(
			bootstrap / "audit.yml",
			"""_meta:
  type: audit
  config_version: 2
config:
  enabled: true
  audit:
    enable_rest: false
    enable_transport: true
    log_request_body: false
    resolve_indices: false
    resolve_bulk_requests: false
    exclude_sensitive_headers: true
    disabled_categories:
      - AUTHENTICATED
      - GRANTED_PRIVILEGES
    disabled_transport_categories:
      - CLUSTER_SETTINGS_CHANGED
      - INDEX_SETTINGS_CHANGED
  compliance:
    enabled: false
""",
		)

	_write(
		bootstrap / "config.yml",
		"""_meta:
  type: config
  config_version: 2
config:
  dynamic:
    http:
      anonymous_auth_enabled: false
      xff:
        enabled: false
    authc:
      basic_internal_auth_domain:
        http_enabled: true
        transport_enabled: true
        order: 0
        http_authenticator:
          type: basic
          challenge: true
        authentication_backend:
          type: intern
""",
	)
	# Run #43087726458 confirmed two importer TRANSPORT denials for
	# indices:admin/get, and run #43172009993 proved the exact scoped action
	# enables 404/200 HEAD semantics without weakening negative checks.
	# Only the independently opted-in synthetic audit or disposable real-Photon
	# gateway experiment may enable it; production roles are untouched.
	importer_get_action = "        - indices:admin/get\n" if importer_get_trial else ""
	_write(
		bootstrap / "roles.yml",
		f"""_meta:
  type: roles
  config_version: 2
aos_probe_query:
  reserved: false
  hidden: false
  cluster_permissions:
    - cluster:monitor/health
  index_permissions:
    - index_patterns:
        - photon
      allowed_actions:
        - indices:admin/mappings/get
        - indices:monitor/stats
        - indices:admin/refresh
        - indices:admin/refresh[s]
        - indices:data/read/search
  tenant_permissions: []
aos_probe_import:
  reserved: false
  hidden: false
  cluster_permissions:
    - cluster:monitor/health
    - indices:data/write/bulk*
  index_permissions:
    - index_patterns:
        - photon
      allowed_actions:
        - indices:admin/create
        - indices:admin/exists
{importer_get_action}        - indices:admin/mapping/put
        - indices:admin/mappings/get
        - indices:monitor/settings/get
        - indices:admin/settings/update
        - indices:data/write/bulk*
        - indices:data/write/index
        - indices:admin/refresh
        - indices:admin/refresh[s]
  tenant_permissions: []
""",
	)
	_write(
		bootstrap / "roles_mapping.yml",
		"""_meta:
  type: rolesmapping
  config_version: 2
aos_probe_query:
  users:
    - aos-probe-reader
  backend_roles: []
  hosts: []
aos_probe_import:
  users:
    - aos-probe-importer
  backend_roles: []
  hosts: []
""",
	)
	# OpenSearch Security 3.8.0.0 SecurityAdmin.upload(-cd) requires both
	# action_groups.yml and tenants.yml; missing files fail bootstrap.
	# Keep these empty: the disposable Photon probe does not use action
	# groups, Dashboard tenants or broad security administration.
	_write(
		bootstrap / "action_groups.yml",
		"""_meta:
  type: actiongroups
  config_version: 2
""",
	)
	_write(
		bootstrap / "tenants.yml",
		"""_meta:
  type: tenants
  config_version: 2
""",
	)
	# SecurityAdmin 3.8.0.0 -cd validates nodes_dn.yml with fromYamlFile()
	# BEFORE its optional empty-document fallback can run. The file must exist.
	# No supplemental node DNs are required: the disposable node DN is pinned
	# separately to CN=opensearch in the test node configuration.
	_write(
		bootstrap / "nodes_dn.yml",
		"""_meta:
  type: nodesdn
  config_version: 2
""",
	)
	_write(
		bootstrap / "internal_users.yml",
		f"""_meta:
  type: internalusers
  config_version: 2
aos-probe-reader:
  hash: {json.dumps(reader_hash)}
  reserved: false
  backend_roles: []
  attributes: {{}}
aos-probe-importer:
  hash: {json.dumps(importer_hash)}
  reserved: false
  backend_roles: []
  attributes: {{}}
""",
		mode=0o600,
	)
	print("Disposable non-demo OpenSearch Security config generated; no credentials displayed")


def main() -> int:
	if os.environ.get("AOS_SECURITY_PROBE") != "YES":
		print("OpenSearch Security probe preparation BLOCKED", file=sys.stderr)
		return 2
	try:
		if len(sys.argv) != 2:
			raise ValueError("exactly one output directory is required")
		root = Path(sys.argv[1]).resolve()
		runner_temp = Path(os.environ["RUNNER_TEMP"]).resolve()
		if runner_temp not in root.parents or root.name != "authz-material":
			raise ValueError("material must be inside the disposable GitHub runner directory")
		security_trial = os.environ.get("AOS_SECURITY_PROBE_IMPORT_GET_TRIAL") == "YES"
		gateway_trial = os.environ.get("AOS_PHOTON_AUTH_IMPORT_GET_TRIAL") == "YES"
		if gateway_trial and not (
			os.environ.get("AOS_PHOTON_AUTH_GATEWAY_CONFIRM") == "YES"
			and os.environ.get("GITHUB_ACTIONS") == "true"
			and os.environ.get("CI") == "true"
			and os.environ.get("GITHUB_REF") == "refs/heads/main"
			and not security_trial
		):
			raise ValueError("gateway trial requires explicit reviewed-main Actions confirmation")
		prepare(
			root,
			os.environ["AOS_PROBE_READER_HASH"],
			os.environ["AOS_PROBE_IMPORT_HASH"],
			audit_diagnostic=os.environ.get("AOS_SECURITY_PROBE_AUDIT") == "YES",
			importer_get_trial=security_trial or gateway_trial,
			photon_gateway_trial=gateway_trial,
		)
	except (OSError, ValueError, RuntimeError, KeyError) as exc:
		print(f"OpenSearch Security preparation BLOCKED ({type(exc).__name__})", file=sys.stderr)
		return 1
	return 0


if __name__ == "__main__":
	sys.exit(main())
