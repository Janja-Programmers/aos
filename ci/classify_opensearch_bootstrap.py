"""Classify disposable securityadmin startup failures without emitting raw logs.

This classifier is purposely lossy: output is only a fixed, allowlisted
category, never certificate text, command arguments, credentials or URLs.
The raw file must stay in the ephemeral runner and be removed after use.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

MAX_LOG_BYTES = 512 * 1024
PATTERNS = (
	("admin_certificate_rejected", ("is not an admin user", "not an admin certificate")),
	(
		"certificate_or_hostname_validation",
		(
			"pkix path building failed",
			"unable to find valid certification path",
			"no subject alternative dns name",
			"no name matching",
			"certificate_unknown",
			"unable to get local issuer certificate",
			"sslhandshakeexception",
		),
	),
	(
		"private_key_material",
		(
			"invalidkeyspecexception",
			"pkcs#8",
			"pkcs8",
			"error loading private key",
			"private key could not be loaded",
		),
	),
	(
		"security_configuration_invalid",
		(
			"failed to parse",
			"invalid configuration",
			"invalid config",
			"not an allowed action",
			"unknown security action",
			"invalid security action",
			"error while reading",
		),
	),
	(
		"cluster_state_not_ready",
		(
			"cluster state is red",
			"red cluster state",
			"cluster state is not at least yellow",
			"cannot retrieve cluster state",
		),
	),
	(
		"cluster_connection_unavailable",
		(
			"connection refused",
			"seems there is no opensearch running",
			"none of the configured nodes are available",
			"connection timed out",
			"connectexception",
			"connecttimeoutexception",
		),
	),
	(
		"bootstrap_files_unavailable",
		(
			"file not found",
			"no such file or directory",
			"permission denied",
			"accessdeniedexception",
			"could not find file",
		),
	),
)


def classify_log(raw_text: str) -> str:
	"""Return only one fixed category; never interpolate untrusted output."""
	text = raw_text.lower()
	for label, needles in PATTERNS:
		if any(needle in text for needle in needles):
			return label
	return "undetermined_bootstrap_failure"


def main() -> int:
	if os.environ.get("AOS_SECURITY_PROBE") != "YES":
		print("bootstrap_failure_category=probe_not_authorized", file=sys.stderr)
		return 2
	if len(sys.argv) != 2:
		print("bootstrap_failure_category=invalid_arguments", file=sys.stderr)
		return 2
	try:
		path = Path(sys.argv[1]).resolve(strict=True)
		temp = Path(os.environ["RUNNER_TEMP"]).resolve(strict=True)
		if temp not in path.parents:
			raise ValueError("not a disposable runner file")
		size = path.stat().st_size
		if not 0 < size <= MAX_LOG_BYTES:
			raise ValueError("empty or oversized diagnostic")
		log = path.read_text(encoding="utf-8", errors="replace")
	except (OSError, ValueError, KeyError):
		print("bootstrap_failure_category=unavailable_diagnostic", file=sys.stderr)
		return 1
	print(f"bootstrap_failure_category={classify_log(log)}")
	return 0


if __name__ == "__main__":
	sys.exit(main())
