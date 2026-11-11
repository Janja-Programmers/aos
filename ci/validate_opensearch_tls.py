"""Offline checks for operator-owned OpenSearch TLS material; never issues certificates."""

from __future__ import annotations

import argparse
import ipaddress
import json
import re
import shutil
import stat
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PLAN_PATH = ROOT / "infra/maps/opensearch/production-inventory.json"
REQUIRED_VALIDITY_SECONDS = 30 * 24 * 60 * 60
DNS_PATTERN = re.compile(r"[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?\.[a-z]{2,63}\Z")


def _safe_name(name: object) -> bool:
	return isinstance(name, str) and bool(re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*\.pem", name))


def _unresolved(value: object) -> bool:
	return not isinstance(value, str) or not value or "__AOS_" in value


def check_inventory(bundle: dict, plan: dict) -> list[str]:
	"""Check certificate identities against the canonical production node inventory."""
	errors: list[str] = []
	if bundle.get("schema_version") != 1:
		errors.append("TLS inventory schema_version must equal 1")
	if plan.get("schema_version") != 1:
		errors.append("production plan schema_version must equal 1")
	if bundle.get("cluster_name") != plan.get("cluster_name") or bundle.get("cluster_name") != "photon":
		errors.append("TLS inventory cluster differs from production plan")
	if not _safe_name(bundle.get("ca_cert")):
		errors.append("CA certificate must be a relative PEM filename")
	mode = plan.get("deployment_mode")
	if not isinstance(mode, str) or mode not in {"single_host_initial", "independent_cluster"}:
		return [*errors, "production deployment mode is missing or unreviewed"]
	expected = 1 if mode == "single_host_initial" else 3
	nodes = bundle.get("nodes")
	planned = plan.get("nodes")
	if (
		not isinstance(nodes, list)
		or not isinstance(planned, list)
		or len(nodes) != expected
		or len(planned) != expected
	):
		errors.append(f"exactly {expected} TLS nodes and production plan nodes required for {mode}")
		return errors
	planned_by_name = {n.get("name"): n for n in planned if isinstance(n, dict)}
	if len(planned_by_name) != expected:
		errors.append("planned nodes have missing or duplicate names")
	seen_names: set[str] = set()
	seen_ips: set[str] = set()
	seen_dns: set[str] = set()
	seen_subjects: set[str] = set()
	seen_files: set[str] = set()
	for i, node in enumerate(nodes, 1):
		if not isinstance(node, dict):
			errors.append(f"node {i} must be an object")
			continue
		name = node.get("name")
		if _unresolved(name) or name in seen_names or name not in planned_by_name:
			errors.append(f"node {i} has unresolved, duplicate, or unknown name")
			continue
		seen_names.add(name)
		if planned_by_name[name].get("status") != "verified":
			errors.append(f"node {i} has not been independently verified")
		ip = node.get("private_ip")
		if ip != planned_by_name[name].get("private_ip") or ip in seen_ips or _unresolved(ip):
			errors.append(f"node {i} private IP differs from verified production plan")
		else:
			seen_ips.add(ip)
			try:
				if ipaddress.IPv4Address(ip) not in ipaddress.IPv4Network("10.77.40.0/24"):
					errors.append(f"node {i} IP must be on the approved private VLAN")
			except ValueError:
				errors.append(f"node {i} has invalid private IPv4 address")
		dns = node.get("dns")
		if _unresolved(dns) or not DNS_PATTERN.fullmatch(str(dns)) or dns in seen_dns:
			errors.append(f"node {i} has missing, invalid, or duplicate private DNS identity")
		else:
			seen_dns.add(dns)
		subject = node.get("subject_dn")
		if _unresolved(subject) or not str(subject).startswith("CN=") or subject in seen_subjects:
			errors.append(f"node {i} has missing or duplicate certificate DN")
		else:
			seen_subjects.add(subject)
		for field in ("cert", "key"):
			filename = node.get(field)
			if not _safe_name(filename) or filename in seen_files:
				errors.append(f"node {i} has invalid or reused {field} filename")
			else:
				seen_files.add(filename)
	if seen_names != set(planned_by_name):
		errors.append("TLS inventory does not cover all verified production nodes")
	admin = bundle.get("admin")
	if not isinstance(admin, dict):
		errors.append("missing distinct administrator certificate identity")
		return errors
	subject = admin.get("subject_dn")
	if _unresolved(subject) or not str(subject).startswith("CN=") or subject in seen_subjects:
		errors.append("administrator certificate DN must be distinct from every node DN")
	for field in ("cert", "key"):
		filename = admin.get(field)
		if not _safe_name(filename) or filename in seen_files:
			errors.append(f"administrator {field} must be a unique relative PEM filename")
		else:
			seen_files.add(filename)
	if bundle.get("ca_cert") in seen_files:
		errors.append("CA certificate filename must be distinct from leaf certificate/key files")
	return errors


def _openssl(*args: str) -> tuple[bool, str]:
	"""Run OpenSSL without invoking a shell or echoing certificate contents on failure."""
	try:
		result = subprocess.run(["openssl", *args], capture_output=True, text=True, check=False, timeout=15)
	except OSError, subprocess.TimeoutExpired:
		return False, ""
	return result.returncode == 0, result.stdout


def _file(root: Path, filename: str, *, secret: bool) -> Path | None:
	if not _safe_name(filename):
		return None
	path = root / filename
	try:
		info = path.lstat()
	except OSError:
		return None
	if not stat.S_ISREG(info.st_mode) or path.is_symlink():
		return None
	if secret and stat.S_IMODE(info.st_mode) & 0o077:
		return None
	return path


def _certificate_checks(
	cert: Path, ca: Path, *, purpose: str, dns: str | None = None, ip: str | None = None
) -> list[str]:
	errors: list[str] = []
	ok, _ = _openssl("x509", "-in", str(cert), "-noout", "-checkend", str(REQUIRED_VALIDITY_SECONDS))
	if not ok:
		errors.append("certificate expires within 30 days or is unreadable")
	command = ["verify", "-no-CApath", "-no-CAstore", "-CAfile", str(ca), "-purpose", purpose]
	if dns:
		command.extend(["-verify_hostname", dns])
	if ip:
		command.extend(["-verify_ip", ip])
	ok, _ = _openssl(*command, str(cert))
	if not ok:
		errors.append("certificate chain, purpose, or expected hostname/IP is not valid")
	ok, ext = _openssl("x509", "-in", str(cert), "-noout", "-ext", "extendedKeyUsage")
	if not ok or "TLS Web Client Authentication" not in ext:
		errors.append("certificate lacks explicit TLS client authentication EKU")
	if purpose == "sslserver" and "TLS Web Server Authentication" not in ext:
		errors.append("node certificate lacks explicit TLS server authentication EKU")
	if purpose == "sslclient" and "TLS Web Server Authentication" in ext:
		errors.append("administrator certificate must not authorize TLS servers")
	ok, constraints = _openssl("x509", "-in", str(cert), "-noout", "-ext", "basicConstraints")
	if not ok or "CA:FALSE" not in constraints:
		errors.append("leaf certificate must explicitly declare CA:FALSE")
	if dns and ip:
		ok, san = _openssl("x509", "-in", str(cert), "-noout", "-ext", "subjectAltName")
		entries = {item.strip() for item in san.split(":", 1)[-1].replace("\n", " ").split(",")}
		if not ok or f"DNS:{dns}" not in entries or f"IP Address:{ip}" not in entries:
			errors.append("node certificate must contain exact private DNS and IP SAN entries")
	return errors


def verify_bundle(bundle: dict, plan: dict, root: Path) -> list[str]:
	"""Validate approved leaf certificates and key ownership without showing secrets."""
	errors = check_inventory(bundle, plan)
	if errors:
		return errors
	if shutil.which("openssl") is None:
		return ["OpenSSL executable is required"]
	if root.resolve().is_relative_to(ROOT.resolve()):
		return ["private TLS material must never be stored inside the source repository"]
	if root.is_symlink() or not root.is_dir():
		return ["TLS root must be an existing, non-symlink directory"]
	ca = _file(root, bundle["ca_cert"], secret=False)
	if ca is None:
		return ["missing or unsafe CA certificate file"]
	ok, ca_text = _openssl("x509", "-in", str(ca), "-noout", "-ext", "basicConstraints")
	if not ok or "CA:TRUE" not in ca_text:
		errors.append("CA certificate does not assert CA:TRUE")
	ok, _ = _openssl("x509", "-in", str(ca), "-noout", "-checkend", str(REQUIRED_VALIDITY_SECONDS))
	if not ok:
		errors.append("CA certificate expires within 30 days or is unreadable")
	ok, _ = _openssl("verify", "-no-CApath", "-no-CAstore", "-CAfile", str(ca), str(ca))
	if not ok:
		errors.append("CA trust certificate cannot be verified")
	seen_public_keys: set[str] = set()
	seen_fingerprints: set[str] = set()
	identities = [(node["name"], node, "sslserver") for node in bundle["nodes"]]
	identities.append(("administrator", bundle["admin"], "sslclient"))
	for label, item, purpose in identities:
		cert = _file(root, item["cert"], secret=False)
		key = _file(root, item["key"], secret=True)
		if cert is None or key is None:
			errors.append(f"{label}: missing, linked, or unsafe certificate/private-key permissions")
			continue
		errors.extend(
			f"{label}: {issue}"
			for issue in _certificate_checks(
				cert, ca, purpose=purpose, dns=item.get("dns"), ip=item.get("private_ip")
			)
		)
		ok, subject = _openssl("x509", "-in", str(cert), "-noout", "-subject", "-nameopt", "RFC2253")
		if not ok or subject.strip() != f"subject={item['subject_dn']}":
			errors.append(f"{label}: certificate subject differs from reviewed DN")
		cert_ok, cert_pub = _openssl("x509", "-in", str(cert), "-noout", "-pubkey")
		key_ok, key_pub = _openssl("pkey", "-in", str(key), "-pubout", "-passin", "pass:")
		expected_header = b"-----BEGIN " + b"PRIVATE " + b"KEY-----"
		if not key.read_bytes().startswith(expected_header):
			errors.append(f"{label}: private key must be unencrypted PKCS #8 PEM")
		if not (cert_ok and key_ok and cert_pub == key_pub):
			errors.append(f"{label}: certificate and private key do not match")
		if cert_ok:
			if cert_pub in seen_public_keys:
				errors.append(f"{label}: reused node or administrator private key")
			seen_public_keys.add(cert_pub)
		ok, fp = _openssl("x509", "-in", str(cert), "-noout", "-fingerprint", "-sha256")
		if not ok or fp in seen_fingerprints:
			errors.append(f"{label}: certificate fingerprint is invalid or reused")
		else:
			seen_fingerprints.add(fp)
	return errors


def main() -> int:
	parser = argparse.ArgumentParser(description=__doc__)
	parser.add_argument("--inventory", type=Path, required=True, help="operator-owned metadata JSON")
	parser.add_argument("--cert-root", type=Path, required=True, help="operator-owned TLS directory")
	parser.add_argument("--plan", type=Path, default=PLAN_PATH)
	args = parser.parse_args()
	try:
		bundle = json.loads(args.inventory.read_text(encoding="utf-8"))
		plan = json.loads(args.plan.read_text(encoding="utf-8"))
		if not isinstance(bundle, dict) or not isinstance(plan, dict):
			raise ValueError("inventory and plan must be objects")
	except (OSError, ValueError) as exc:
		print(f"TLS validation BLOCKED: invalid metadata input ({type(exc).__name__})", file=sys.stderr)
		return 2
	errors = verify_bundle(bundle, plan, args.cert_root)
	if errors:
		print("TLS validation BLOCKED:", file=sys.stderr)
		for issue in errors:
			print(f" - {issue}", file=sys.stderr)
		return 1
	print("TLS certificate preflight PASS (not a production deployment authorization)")
	return 0


if __name__ == "__main__":
	sys.exit(main())
