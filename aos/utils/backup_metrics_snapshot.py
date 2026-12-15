"""Small site-local, time-limited monitoring evidence; never verify on a scrape.

Only an explicit operator/background invocation may run the full validator.
The site service account is the writer trust boundary, as for the application.
"""
from __future__ import annotations

import json
import math
import os
import stat
import tempfile
import time
from datetime import UTC, datetime
from pathlib import Path

import frappe

_MAX_BYTES = 4096
_MAX_AGE_SECONDS = 26 * 3600
_SPECS = {
    "latest_backup_artifact": ("latest_backup_age_hours", "latest_backup_age_seconds", "max_backup_age_hours", 3600),
    "offsite_backup_scope": ("sync_marker_age_hours", "sync_marker_age_seconds", "max_sync_age_hours", 3600),
    "restore_rehearsal": ("restore_rehearsal_age_days", "restore_rehearsal_age_seconds", "max_age_days", 86400),
    "backup_encryption": (None, None, None, 1),
}


def _path() -> Path:
    return Path(frappe.get_site_path("private", "aos-monitoring", "backup-readiness-v1.json"))


def _number(value):
    return type(value) in (int, float) and math.isfinite(value) and 0 <= value <= 366 * 86400


def _seconds(value, multiplier):
    if not _number(value):
        return None
    result = value * multiplier
    return result if _number(result) else None


def _project(report, checked_at):
    checks = {}
    raw = report.get("checks") or []
    for name, (age_key, exact_key, limit_key, multiplier) in _SPECS.items():
        matches = [item for item in raw if item.get("name") == name]
        item = matches[0] if len(matches) == 1 else {}
        details = item.get("details") or {}
        age = _seconds(details.get(exact_key), 1) if exact_key else None
        limit = _seconds(details.get(limit_key), multiplier) if limit_key else None
        ok = item.get("status") == "healthy"
        if age_key:
            ok = ok and age is not None and limit is not None and 0 < limit and age <= limit
        checks[name] = {"ok": ok, "age": age, "limit": limit}
    return {"version": 1, "checked_at": checked_at, "ready": report.get("ready") is True, "checks": checks}


def _private_directory(path: Path):
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o700:
        raise ValueError("Invalid monitoring snapshot directory")


def _write(snapshot):
    path = _path()
    path.parent.mkdir(mode=0o700, exist_ok=True)
    _private_directory(path.parent)
    encoded = json.dumps(snapshot, allow_nan=False, separators=(",", ":")).encode("utf-8")
    if len(encoded) > _MAX_BYTES:
        raise ValueError("Invalid monitoring snapshot size")
    fd, temporary = tempfile.mkstemp(prefix=".backup-readiness-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(encoded)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def refresh_backup_metrics_snapshot():
    """Operator-only bench execute entrypoint; full verification can be expensive.

    Run under an externally bounded, nonoverlapping job. On ordinary validation
    exceptions publish negative evidence and report failure to the caller.
    """
    from aos.utils.backup_readiness import validate_backup_readiness

    checked_at = time.time()
    try:
        report = validate_backup_readiness(now=datetime.fromtimestamp(checked_at, UTC))
        snapshot = _project(report, checked_at)
    except Exception:
        _write(_project({}, checked_at))
        raise RuntimeError("Backup metrics verification failed") from None
    _write(snapshot)
    return {"snapshot_written": True, "ready": snapshot["ready"] and all(c["ok"] for c in snapshot["checks"].values())}


def _unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate snapshot field")
        result[key] = value
    return result


def _read():
    path = _path()
    _private_directory(path.parent)
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as handle:
        info = os.fstat(handle.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                or stat.S_IMODE(info.st_mode) != 0o600 or not 0 < info.st_size <= _MAX_BYTES):
            raise ValueError("Invalid monitoring snapshot file")
        raw = handle.read(_MAX_BYTES + 1)
    if len(raw) > _MAX_BYTES:
        raise ValueError("Oversized monitoring snapshot")
    return json.loads(raw, object_pairs_hook=_unique)


def load_backup_metrics_snapshot():
    """Read bounded evidence only. No backup validator or artifact I/O here."""
    unavailable = {"ready": False, "checks": [], "snapshot_ready": False, "snapshot_age_seconds": None}
    try:
        snapshot = _read()
        if (type(snapshot) is not dict or set(snapshot) != {"version", "checked_at", "ready", "checks"}
                or type(snapshot["version"]) is not int or snapshot["version"] != 1
                or type(snapshot["ready"]) is not bool):
            return unavailable
        stamp = snapshot["checked_at"]
        if type(stamp) not in (int, float) or not math.isfinite(stamp):
            return unavailable
        elapsed = time.time() - stamp
        if not 0 <= elapsed <= _MAX_AGE_SECONDS:
            return unavailable
        checks = snapshot["checks"]
        if type(checks) is not dict or set(checks) != set(_SPECS):
            return unavailable
        result = []
        for name, (age_key, exact_key, limit_key, multiplier) in _SPECS.items():
            item = checks[name]
            if type(item) is not dict or set(item) != {"ok", "age", "limit"} or type(item["ok"]) is not bool:
                return unavailable
            age, limit = item["age"], item["limit"]
            if any(v is not None and not _number(v) for v in (age, limit)):
                return unavailable
            ok = item["ok"]
            details = {}
            if age_key:
                age = age + elapsed if age is not None else None
                ok = ok and age is not None and limit is not None and 0 < limit and age <= limit
                details[age_key] = age / multiplier if age is not None else None
                details[limit_key] = limit / multiplier if limit is not None else None
            elif age is not None or limit is not None:
                return unavailable
            result.append({"name": name, "status": "healthy" if ok else "unhealthy", "details": details})
        return {"ready": snapshot["ready"] and all(c["status"] == "healthy" for c in result),
                "checks": result, "snapshot_ready": True, "snapshot_age_seconds": elapsed}
    except Exception:
        return unavailable
