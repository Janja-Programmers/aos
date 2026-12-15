"""Shared provider transport with bounded retries, payloads and time budgets."""
from __future__ import annotations

import json
import time
from collections.abc import Callable
from typing import Any

import requests
from urllib3.util import Timeout

from .errors import MapsNotFoundError
from .observability import record

MAX_GEOCODER_BYTES = 2 * 1024 * 1024
MAX_ROUTING_BYTES = 16 * 1024 * 1024
GEOCODING_BUDGET_SECONDS = 20
_RETRY_STATUSES = frozenset({502, 503, 504})
_RETRY_DELAY_SECONDS = 0.2


class ProviderSession(requests.Session):
    """Private HTTP session without implicit retries or redirect-body draining."""

    def __init__(self):
        super().__init__()
        self.trust_env = False

    def resolve_redirects(self, *args, **kwargs):
        # Requests normally prepares Response.next even with allow_redirects=False.
        # That preparation consumes a redirect body outside our response budget.
        return iter(())


class ProviderDeadline:
    """Monotonic, cooperative provider budget; not a hard socket cancellation."""

    def __init__(self, seconds: float, *, parent: ProviderDeadline | None = None):
        self.expires = time.monotonic() + seconds
        if parent is not None:
            self.expires = min(self.expires, parent.expires)

    def remaining(self) -> float:
        return max(0.0, self.expires - time.monotonic())

    def check(self, error_type: type[Exception]) -> float:
        remaining = self.remaining()
        if remaining <= 0:
            raise error_type("The map provider operation exceeded its time budget.")
        return remaining


def read_json(response, error_type, *, deadline=None, max_bytes=MAX_GEOCODER_BYTES):
    """Bound decoded bytes and check the budget at streaming/parse boundaries."""
    body = bytearray()
    if deadline is not None:
        deadline.check(error_type)
    for chunk in response.iter_content(chunk_size=64 * 1024):
        if deadline is not None:
            deadline.check(error_type)
        if len(body) + len(chunk) > max_bytes:
            raise error_type("The map provider response exceeded its size limit.")
        body.extend(chunk)
    if deadline is not None:
        deadline.check(error_type)
    try:
        result = json.loads(body)
    except (ValueError, UnicodeError, RecursionError):
        raise error_type("The map provider returned an invalid response.") from None
    if deadline is not None:
        deadline.check(error_type)
    return result


def request_json(
    send: Callable[[Timeout], Any],
    decode: Callable[[Any, ProviderDeadline], Any],
    *,
    error_type: type[Exception],
    connect_seconds: float,
    read_seconds: float,
    parent_deadline: ProviderDeadline | None = None,
    retry_get: bool = False,
    provider: str = "unknown",
) -> Any:
    """Execute a bounded provider request; only opted-in safe GETs may retry once.

    A single local budget covers both attempts. DNS, socket/header trickling and
    individual blocking reads are not preempted by the cooperative clock. The
    caller's worker/proxy timeout remains an independent operational backstop.
    """
    start = time.perf_counter()
    outcome = "failure"
    retried = False
    deadline = ProviderDeadline(connect_seconds + read_seconds, parent=parent_deadline)
    try:
        for attempt in range(2 if retry_get else 1):
            remaining = deadline.check(error_type)
            timeout = Timeout(total=remaining, connect=min(connect_seconds, remaining),
                              read=min(read_seconds, remaining))
            outcome = "failure"
            received_response = False
            can_retry = retry_get and attempt == 0
            try:
                if attempt:
                    retried = True
                with send(timeout) as response:
                    received_response = True
                    deadline.check(error_type)
                    retry_status = (can_retry and response.status_code in _RETRY_STATUSES
                                    and "Retry-After" not in response.headers
                                    and deadline.remaining() > _RETRY_DELAY_SECONDS)
                    if not retry_status:
                        result = decode(response, deadline)
                    # Close retryable error responses without downloading their bodies.
                if not retry_status:
                    deadline.check(error_type)
                    outcome = "success"
                    return result
            except (requests.ConnectTimeout, requests.ReadTimeout):
                outcome = "timeout"
                # Do not replay a partly consumed response or retry TLS/other errors.
                if not can_retry or received_response or deadline.remaining() <= _RETRY_DELAY_SECONDS:
                    raise error_type("The map provider timed out.") from None
            except requests.RequestException:
                outcome = "failure"
                raise error_type("The map provider is unavailable.") from None
            if deadline.check(error_type) <= _RETRY_DELAY_SECONDS:
                raise error_type("The map provider operation exceeded its time budget.")
            time.sleep(_RETRY_DELAY_SECONDS)
        raise error_type("The map provider is unavailable.")
    except MapsNotFoundError:
        outcome = "not_found"
        raise
    finally:
        if outcome not in {"success", "not_found"} and deadline.remaining() <= 0:
            outcome = "deadline"
        elapsed = time.perf_counter() - start
        record("provider." + provider, outcome, elapsed=elapsed)
        if retried and provider == "photon":
            record("provider.photon.retry", "started")
