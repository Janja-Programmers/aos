"""Classify isolated OpenSearch TLS startup without leaking private Docker logs.

The runner keeps the node's State JSON and logs in its disposable temp
directory. Only fixed status fields and reviewed categories enter artifacts.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

STATE_LIMIT = 16 * 1024
LOG_LIMIT = 2 * 1024 * 1024
VARIANTS = frozenset({"baseline", "debug-only", "pool-only", "audit"})


class StartupDiagnosticFailure(ValueError):
	"""Fixed failure code, never copied from Docker output."""


def _private_bytes(path: Path, limit: int, runner_temp: Path, *, allow_empty: bool = False) -> bytes:
	if (
		path.is_symlink()
		or not path.is_file()
		or runner_temp not in path.resolve().parents
		or not (0 <= path.stat().st_size <= limit if allow_empty else 0 < path.stat().st_size <= limit)
	):
		raise StartupDiagnosticFailure("invalid_private_input")
	try:
		return path.read_bytes()
	except OSError as exc:
		raise StartupDiagnosticFailure("unreadable_private_input") from exc


def _category(raw: str, *, running: bool, oom_killed: bool, exit_code: int) -> str:
	if oom_killed:
		return "container_oom_killed"
	if exit_code == 137 and not running:
		return "container_sigkill"
	log = raw.lower()
	if ("unknown setting" in log or "unknown settings" in log) and "plugins.security.audit" in log:
		return "audit_setting_rejected"
	if "audit" in log and any(
		token in log
		for token in ("failed to initialize", "unable to initialize", "exception", "illegalargumentexception")
	):
		return "audit_initialization_failure"
	if "settings_exception" in log or "failed to load settings" in log:
		return "configuration_rejected"
	if any(token in log for token in ("invalidkeyspecexception", "error loading private key", "pkcs#8")):
		return "private_key_material_failure"
	if any(token in log for token in ("sslhandshakeexception", "certificate_unknown", "pkix path building")):
		return "tls_certificate_failure"
	if (
		"could not create the java virtual machine" in log
		or "a fatal error has been detected by the java runtime" in log
	):
		return "jvm_startup_failure"
	return "tls_not_ready_while_running" if running else "container_exited_unclassified"


def classify(state: object, log: str, *, variant: str, tls_ready: bool) -> dict:
	if variant not in VARIANTS or type(tls_ready) is not bool or not isinstance(state, dict):
		raise StartupDiagnosticFailure("invalid_startup_evidence")
	running = state.get("Running")
	oom = state.get("OOMKilled")
	exit_code = state.get("ExitCode")
	if (
		type(running) is not bool
		or type(oom) is not bool
		or type(exit_code) is not int
		or not 0 <= exit_code <= 255
		or (tls_ready and (not running or oom))
	):
		raise StartupDiagnosticFailure("invalid_startup_evidence")
	return {
		"stage": "disposable-opensearch-startup",
		"variant": variant,
		"tls_ready": tls_ready,
		"container_running": running,
		"oom_killed": oom,
		"exit_code": None if running else exit_code,
		"failure_category": "none"
		if tls_ready
		else _category(log, running=running, oom_killed=oom, exit_code=exit_code),
	}


def main() -> int:
	if os.environ.get("AOS_SECURITY_PROBE_STARTUP") != "YES" or len(sys.argv) != 5:
		print("startup_diagnostic_failure=opt_in_required", file=sys.stderr)
		return 2
	try:
		variant = sys.argv[1]
		ready = {"verified": True, "failed": False}[sys.argv[2]]
		runner_temp = Path(os.environ["RUNNER_TEMP"]).resolve(strict=True)
		state_path = Path(sys.argv[3])
		log_path = Path(sys.argv[4])
		state = json.loads(_private_bytes(state_path, STATE_LIMIT, runner_temp))
		log = _private_bytes(log_path, LOG_LIMIT, runner_temp, allow_empty=True).decode(
			"utf-8", errors="replace"
		)
		report = classify(state, log, variant=variant, tls_ready=ready)
	except StartupDiagnosticFailure, OSError, ValueError, KeyError, TypeError:
		print("startup_diagnostic_failure=invalid_or_unavailable_evidence", file=sys.stderr)
		return 1
	print(json.dumps(report, sort_keys=True))
	return 0


if __name__ == "__main__":
	sys.exit(main())
