"""Maps admission policy on the shared site-scoped Redis limiter.

Only the actual request peer or an explicitly trusted proxy may supply the
client identity. Never use X-Forwarded-For or Frappe's derived request_ip here.
"""
from __future__ import annotations

import hashlib
import ipaddress

import frappe
from redis.exceptions import RedisError

from aos.api.shared.rate_limit import rate_limit

from .errors import MapsDependencyError
from .observability import record

_TRUSTED_PROXY_KEY = "maps_trusted_proxy_cidrs"
_WINDOW_SECONDS = 60


def _address(value):
    if not isinstance(value, str) or len(value) > 64 or "%" in value:
        return None
    try:
        address = ipaddress.ip_address(value.strip())
    except ValueError:
        return None
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
        return address.ipv4_mapped
    return address


def _trusted_networks():
    values = frappe.conf.get(_TRUSTED_PROXY_KEY, [])
    if not isinstance(values, (tuple, list)) or len(values) > 32:
        raise MapsDependencyError("Maps proxy configuration is unavailable.")
    try:
        networks = []
        for value in values:
            if not isinstance(value, str) or len(value) > 64 or "/" not in value or "%" in value:
                raise ValueError("Invalid proxy CIDR")
            network = ipaddress.ip_network(value, strict=True)
            # Reject catch-all and excessively broad trust ranges. Operators
            # should normally configure exact /32 or /128 proxy identities.
            if network.prefixlen < (24 if network.version == 4 else 64):
                raise ValueError("Proxy CIDR too broad")
            if isinstance(network, ipaddress.IPv6Network) and network.network_address.ipv4_mapped is not None:
                raise ValueError("Use canonical IPv4 proxy CIDR")
            networks.append(network)
        return networks
    except ValueError:
        raise MapsDependencyError("Maps proxy configuration is unavailable.") from None


def client_bucket() -> str:
    """Return a canonical IP bucket; IPv6 clients share their /64 prefix.

    Deployment must verify that remote_addr is the actual ingress peer and
    that a trusted peer overwrites X-Real-IP. No raw forwarded chain is trusted.
    Missing/invalid direct peers share a conservative unknown bucket.
    """
    networks = _trusted_networks()
    request = getattr(frappe.local, "request", None)
    peer = _address(getattr(request, "remote_addr", None))
    if peer is None:
        return "unknown"
    if any(peer.version == network.version and peer in network for network in networks):
        client = _address(request.headers.get("X-Real-IP"))
        if client is None:
            raise MapsDependencyError("Maps client identity is temporarily unavailable.")
    else:
        client = peer
    if isinstance(client, ipaddress.IPv6Address):
        return str(ipaddress.ip_network((client, 64), strict=False))
    return str(client)


def _enforce(operation: str, dimension: str, identity: str, *, limit: int, message: str):
    # Hash every identity, including short email-like or numeric identifiers.
    # These are pseudonymous counters, not anonymized data.
    digest = hashlib.sha256(identity.encode("utf-8")).hexdigest()
    key = f"aos:maps:rl:v2:{operation}:{dimension}:{digest}"
    try:
        result = rate_limit(key=key, ttl_seconds=_WINDOW_SECONDS, limit=limit, message=message)
    except (RedisError, OSError, RuntimeError, TypeError, ValueError, OverflowError):
        # Fail closed: no process-local fallback and no provider/cache access
        # if the distributed admission decision cannot be established.
        record(f"admission.{operation}", "unavailable")
        raise MapsDependencyError("Maps request limiting is temporarily unavailable.") from None
    if result is not None:
        record(f"admission.{operation}", "rejected")
    return result


def ip_rate_limit(operation: str, *, limit: int, message: str):
    try:
        identity = client_bucket()
    except MapsDependencyError:
        record(f"admission.{operation}", "unavailable")
        raise
    return _enforce(operation, "ip", identity, limit=limit, message=message)


def user_rate_limit(operation: str, *, user: str, limit: int, message: str):
    return _enforce(operation, "user", user, limit=limit, message=message)
