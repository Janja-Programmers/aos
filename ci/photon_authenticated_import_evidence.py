"""Fail-closed validation of sanitized disposable Photon import gateway events."""

from __future__ import annotations

import json
import sys
from pathlib import Path

# Exact importer wire operations, not a general-purpose log parser.
ROUTES = frozenset({
    ("GET", "/_cluster/health"),
    ("HEAD", "/photon"),
    ("PUT", "/photon"),
    ("PUT", "/photon/_mapping"),
    ("GET", "/photon/_settings"),
    ("PUT", "/photon/_settings"),
    ("POST", "/_bulk"),
    ("POST", "/photon/_refresh"),
})
REQUIRED = frozenset({
    ("GET", "/_cluster/health"),
    ("PUT", "/photon"),
    ("POST", "/_bulk"),
    ("POST", "/photon/_refresh"),
})
BASE_KEYS = frozenset({"phase", "method", "route", "status_class", "forwarded"})


class ImportEvidenceFailure(ValueError):
    """A source-controlled error code; never embed untrusted evidence."""


def validate_import(path: Path) -> None:
    try:
        if path.is_symlink() or not path.is_file() or not 0 < path.stat().st_size <= 131072:
            raise ImportEvidenceFailure("missing_or_oversized_evidence")
        lines = path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeError) as exc:
        raise ImportEvidenceFailure("unreadable_evidence") from exc

    successes: set[tuple[str, str]] = set()
    index_statuses: list[int] = []
    for line in lines:
        try:
            event = json.loads(line)
        except (ValueError, TypeError) as exc:
            raise ImportEvidenceFailure("invalid_event_schema") from exc
        if not isinstance(event, dict) or not BASE_KEYS.issubset(event) or set(event) - BASE_KEYS - {"http_status"}:
            raise ImportEvidenceFailure("invalid_event_schema")
        if (event["phase"] != "import" or type(event["forwarded"]) is not bool
                or type(event["status_class"]) is not str
                or event["status_class"] not in {"2xx", "3xx", "4xx", "5xx"}):
            raise ImportEvidenceFailure("invalid_event_schema")
        method, route = event["method"], event["route"]
        if not isinstance(method, str) or not isinstance(route, str):
            raise ImportEvidenceFailure("invalid_event_schema")
        if event["forwarded"]:
            if (method, route) not in ROUTES:
                raise ImportEvidenceFailure("unreviewed_forwarded_operation")
            status = event.get("http_status")
            if (type(status) is not int or not 100 <= status <= 599
                    or f"{status // 100}xx" != event["status_class"]):
                raise ImportEvidenceFailure("missing_or_invalid_http_status")
            if (method, route) == ("HEAD", "/photon"):
                index_statuses.append(status)
            if 200 <= status < 300:
                successes.add((method, route))
        elif "http_status" in event:
            raise ImportEvidenceFailure("unforwarded_status_disclosed")
    if index_statuses != [404]:
        raise ImportEvidenceFailure("unexpected_initial_index_status")
    if REQUIRED - successes:
        raise ImportEvidenceFailure("incomplete_import_operations")


def main() -> int:
    if len(sys.argv) != 2:
        print("import_trace_failure=missing_evidence_argument", file=sys.stderr)
        return 2
    try:
        validate_import(Path(sys.argv[1]))
    except ImportEvidenceFailure as exc:
        print(f"import_trace_failure={exc}", file=sys.stderr)
        return 1
    print("import_trace=verified")
    return 0


if __name__ == "__main__":
    sys.exit(main())
