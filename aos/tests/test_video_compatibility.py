from __future__ import annotations

import json
from secrets import token_hex
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

import requests

from aos.services import video_compatibility as gate
from aos.services import video_processing_service as service
from aos.services.video_contract import canonical_bytes
from aos.tasks import outbox


class TestVideoCompatibility(TestCase):
    def probe(self, *, status=200, alter=None, error=None):
        # Ephemeral synthetic credentials; no literal secret or scanner exception.
        config = SimpleNamespace(
            service_secret=token_hex(32), callback_secret=token_hex(32),
            service_url="https://video.invalid", callback_url="https://app.invalid/callback",
        )
        expected = {"contract_version": 1, "source_digest": "a" * 64}

        def post(url, **kwargs):
            self.assertTrue(url.endswith("/internal/compatibility"))
            self.assertFalse(kwargs["allow_redirects"])
            self.assertTrue(service.verify_signature(config.service_secret, kwargs["data"], kwargs["headers"]["X-AOS-Signature"]))
            if error:
                raise error
            request = json.loads(kwargs["data"])
            evidence = {**expected, "nonce": request["nonce"], "ready": True}
            result = {**evidence, "callback_proof": service.build_signature(config.callback_secret, canonical_bytes(evidence))}
            result.update(alter or {})
            return SimpleNamespace(status_code=status, json=lambda: result)

        with patch.object(service, "get_video_processing_config", return_value=config), patch.object(gate, "identity", return_value=expected), patch.object(gate.requests, "post", side_effect=post):
            return gate.assert_video_compatibility()

    def test_valid_signed_compatibility_evidence(self):
        self.assertTrue(self.probe()["callback_secret_verified"])

    def test_old_companion_and_mismatched_release_fail_closed(self):
        for status in (404, 409, 422):
            with self.assertRaisesRegex(gate.VideoCompatibilityError, "MISMATCH"):
                self.probe(status=status)

    def test_invalid_callback_proof_nonce_and_source_are_rejected(self):
        for alteration in ({"callback_proof": "invalid"}, {"nonce": "0" * 32}, {"source_digest": "b" * 64}, {"ready": 1}):
            with self.assertRaisesRegex(gate.VideoCompatibilityError, "EVIDENCE_INVALID"):
                self.probe(alter=alteration)

    def test_unavailable_companion_fails_closed(self):
        with self.assertRaisesRegex(gate.VideoCompatibilityError, "UNAVAILABLE"):
            self.probe(error=requests.ConnectionError("private detail"))

    def test_claimed_video_dispatch_defers_without_calling_work_dispatch(self):
        row = SimpleNamespace(service_type="video_processing", status="Queued", claim_token="claim")
        with patch.object(outbox.frappe.db, "get_value", return_value=row), patch.object(gate, "assert_video_compatibility", side_effect=gate.VideoCompatibilityError("VIDEO_COMPATIBILITY_MISMATCH")), patch.object(outbox, "defer_incompatible_video_dispatch", return_value={"status": "deferred"}) as defer, patch.object(outbox, "_dispatch") as dispatch:
            self.assertEqual(outbox.dispatch_claimed_outbox("row", "claim"), {"status": "deferred"})
            defer.assert_called_once_with("row", "claim", "VIDEO_COMPATIBILITY_MISMATCH")
            dispatch.assert_not_called()

    def test_compatible_video_and_unrelated_service_dispatch_normally(self):
        for kind in ("video_processing", "moderation"):
            row = SimpleNamespace(service_type=kind, status="Queued", claim_token="claim")
            with patch.object(outbox.frappe.db, "get_value", return_value=row), patch.object(gate, "assert_video_compatibility") as check, patch.object(outbox, "_dispatch", return_value="dispatched"):
                self.assertEqual(outbox.dispatch_claimed_outbox("row", "claim"), "dispatched")
                self.assertEqual(check.call_count, int(kind == "video_processing"))
