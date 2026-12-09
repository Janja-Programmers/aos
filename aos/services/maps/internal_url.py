"""SSRF-safe internal Maps service URL helpers."""

from __future__ import annotations

import ipaddress
import re
from urllib.parse import urlsplit, urlunsplit


class InvalidInternalMapsURL(ValueError):
    pass


def normalize_internal_maps_url(value: object, *, service: str) -> str:
    text = str(value or "").strip().rstrip("/")
    if not text:
        raise InvalidInternalMapsURL(f"{service} service URL is not configured.")
    if any(c.isspace() or ord(c) < 32 or ord(c) == 127 or c == "\\" for c in text):
        raise InvalidInternalMapsURL(f"{service} service URL contains unsupported characters.")
    try:
        parsed = urlsplit(text)
        port = parsed.port
    except ValueError as exc:
        raise InvalidInternalMapsURL(f"{service} service URL is invalid.") from exc
    if port is not None and not 1 <= port <= 65535:
        raise InvalidInternalMapsURL(f"{service} service URL port is invalid.")
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise InvalidInternalMapsURL(f"{service} service URL must use HTTP or HTTPS.")
    if parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise InvalidInternalMapsURL(f"{service} service URL contains unsupported components.")
    host = parsed.hostname
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        # Single-label Docker/cluster service names are operator-configured.
        # Network egress policy and private DNS are still required.
        if not re.fullmatch(r"[a-zA-Z][a-zA-Z0-9-]{0,62}", host) or host.lower().startswith("0x"):
            raise InvalidInternalMapsURL(f"{service} service URL must target an internal host.")
    else:
        if not (address.is_private or address.is_loopback) or address.is_link_local or address.is_unspecified or address.is_multicast or address.is_reserved and not address.is_loopback:
            raise InvalidInternalMapsURL(f"{service} service URL must target an internal address.")
    netloc = parsed.netloc.lower()
    return urlunsplit((parsed.scheme.lower(), netloc, parsed.path.rstrip("/"), "", ""))


def build_internal_maps_url(base_url: str, endpoint: str) -> str:
    path = endpoint if str(endpoint).startswith("/") else f"/{endpoint}"
    if not re.fullmatch(r"/[A-Za-z0-9_.-]+", path) or path in {"/.", "/.."}:
        raise InvalidInternalMapsURL("Maps service endpoint is invalid.")
    return f"{base_url}{path}"
