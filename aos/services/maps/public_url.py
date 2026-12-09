"""Canonical public map asset URL shared by API and operator tooling."""
from __future__ import annotations

import re
from urllib.parse import urlsplit

_HOST = re.compile(r"[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?")


def normalize_public_base(value: object) -> str:
    if not isinstance(value, str) or not value or "?" in value or "#" in value or len(value) > 1024 or any(
        c.isspace() or ord(c) < 32 or ord(c) == 127 or c == "\\" for c in value
    ):
        raise ValueError("Invalid Maps public base URL.")
    try:
        parsed = urlsplit(value)
        host = parsed.hostname or ""
        valid = (
            parsed.scheme == "https" and not parsed.username and not parsed.password
            and not parsed.query and not parsed.fragment and parsed.path in ("/basemap", "/basemap/")
            and parsed.port in (None, 443) and len(host) <= 253
            and all(_HOST.fullmatch(label) for label in host.split("."))
            and parsed.netloc.lower() in (host, host + ":443")
        )
    except ValueError:
        valid = False
    if not valid:
        raise ValueError("Expected an HTTPS Maps public base URL ending in /basemap.")
    return f"https://{host}/basemap"
