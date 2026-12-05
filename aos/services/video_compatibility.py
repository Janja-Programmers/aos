"""Fail-closed Video Processing compatibility check; no work is submitted."""
from __future__ import annotations

import uuid

import requests

from aos.services.video_contract import canonical_bytes, identity


class VideoCompatibilityError(RuntimeError):
    """Stable sanitized category; never include credentials or HTTP response bodies."""


def assert_video_compatibility() -> dict:
    from aos.services.video_processing_service import (
        build_signature, get_video_processing_config, verify_signature,
    )

    config = get_video_processing_config()
    if not config.service_secret or not config.callback_secret:
        raise VideoCompatibilityError("VIDEO_COMPATIBILITY_CONFIGURATION")
    try:
        expected = identity()
    except (OSError, RuntimeError):
        raise VideoCompatibilityError("VIDEO_COMPATIBILITY_SOURCE_UNAVAILABLE") from None
    nonce = uuid.uuid4().hex
    body = canonical_bytes({**expected, "nonce": nonce, "callback_url": config.callback_url})
    try:
        response = requests.post(
            config.service_url.rstrip("/") + "/internal/compatibility",
            data=body,
            headers={"Content-Type": "application/json", "X-AOS-Signature": build_signature(config.service_secret, body)},
            timeout=(3, 5), allow_redirects=False,
        )
    except requests.RequestException:
        raise VideoCompatibilityError("VIDEO_COMPATIBILITY_UNAVAILABLE") from None
    if response.status_code in {404, 405, 409, 422}:
        raise VideoCompatibilityError("VIDEO_COMPATIBILITY_MISMATCH")
    if response.status_code != 200:
        raise VideoCompatibilityError("VIDEO_COMPATIBILITY_UNAVAILABLE")
    evidence = {**expected, "nonce": nonce, "ready": True}
    try:
        result = response.json()
        if not isinstance(result, dict) or any(result.get(key) != value for key, value in evidence.items()):
            raise ValueError("Invalid evidence")
        if result.get("ready") is not True or type(result.get("contract_version")) is not int:
            raise ValueError("Invalid evidence")
        proof = result.get("callback_proof")
        if not isinstance(proof, str) or not verify_signature(config.callback_secret, canonical_bytes(evidence), proof):
            raise ValueError("Invalid proof")
    except (ValueError, TypeError):
        raise VideoCompatibilityError("VIDEO_COMPATIBILITY_EVIDENCE_INVALID") from None
    return {**expected, "ready": True, "callback_secret_verified": True}
