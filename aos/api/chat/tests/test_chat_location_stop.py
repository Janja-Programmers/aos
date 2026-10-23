"""Dependency-free checks of the real live-location consent-revocation function.

Extracting just the function AST lets this safety-critical control path run in
CI without a database; the full Frappe suite still covers repository wiring.
"""
from __future__ import annotations

import ast
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import Mock


ROOT = Path(__file__).resolve().parents[4]
FILE = ROOT / "aos/services/chat/location_ops.py"


class StopError(Exception):
    def __init__(self, message, *, code=None, http_status=None):
        super().__init__(message)
        self.code = code
        self.http_status = http_status


class TestStopLocationSafety(unittest.TestCase):
    def setUp(self):
        tree = ast.parse(FILE.read_text(encoding="utf-8"))
        fn = next(node for node in tree.body if isinstance(node, ast.FunctionDef)
                  and node.name == "stop_live_location_impl")
        code = compile(ast.Module(body=[fn], type_ignores=[]), str(FILE), "exec")
        self.now = datetime(2026, 10, 23, 13, 0)
        self.message = SimpleNamespace(conversation="CONV-demo", sender="owner@example.com",
                                       message_type="location", creation=self.now - timedelta(seconds=90))
        self.row = SimpleNamespace(kind="live", status="active", expires_at=self.now + timedelta(minutes=10),
                                   latitude=1.23, longitude=4.56, accuracy_m=10.0, last_position_at=self.now,
                                   label="my point", duration_seconds=900, started_at=self.now)
        self.db = SimpleNamespace(get_value=Mock(return_value=self.message))
        self.lock_conversations = Mock()
        self.lock_location = Mock(return_value=self.row)
        self.terminate = Mock()
        self.notify = Mock()
        self.env = {
            "require_login": lambda: ("owner@example.com", None),
            "frappe": SimpleNamespace(db=self.db),
            "ChatError": StopError,
            "lock_conversations": self.lock_conversations,
            "_lock_location": self.lock_location,
            "now_datetime": lambda: self.now,
            "_effective_status": lambda row, *, now: (
                "expired" if row.status == "active" and row.expires_at <= now else row.status),
            "terminate_location": self.terminate,
            "_notify_location": self.notify,
            "_public_location": lambda row, *, now: {"kind": row.kind, "status": row.status,
                                                      "latitude": row.latitude, "longitude": row.longitude},
            "ok": lambda message, *, data: {"ok": True, "message": message, "data": data},
        }
        exec(code, self.env)
        self.stop = self.env["stop_live_location_impl"]

    def test_active_share_stops_and_purges_coordinates(self):
        result = self.stop(message_id="MSG-demo")
        self.assertTrue(result["ok"])
        self.assertEqual(result["data"]["location"]["status"], "stopped")
        self.assertIsNone(result["data"]["location"]["latitude"])
        self.assertIsNone(self.row.label)
        self.terminate.assert_called_once_with("MSG-demo", status="stopped", ended_at=self.now)
        self.notify.assert_called_once()

    def test_stop_is_idempotent_with_no_repeated_events(self):
        self.assertTrue(self.stop(message_id="MSG-demo")["ok"])
        self.assertTrue(self.stop(message_id="MSG-demo")["ok"])
        self.terminate.assert_called_once()
        self.notify.assert_called_once()

    def test_expired_share_is_purged_instead_of_reactivated(self):
        self.row.expires_at = self.now - timedelta(seconds=1)
        result = self.stop(message_id="MSG-demo")
        self.assertEqual(result["data"]["location"]["status"], "expired")
        self.terminate.assert_called_once_with("MSG-demo", status="expired", ended_at=self.now)

    def test_sender_can_stop_after_losing_message_visibility(self):
        # The stop path must not call any message read-visibility / Chat Lock
        # helper: hiding/clearing/locking a message must not trap consent.
        self.env["_visible_message"] = Mock(side_effect=AssertionError("read visibility used"))
        self.env["authorize_locked_conversation"] = Mock(side_effect=AssertionError("lock used"))
        self.assertTrue(self.stop(message_id="MSG-demo")["ok"])

    def test_unknown_message_and_nonowner_are_indistinguishable(self):
        for msg in (None, SimpleNamespace(conversation="CONV-demo", sender="other@example.com",
                                          message_type="location", creation=self.now),
                    SimpleNamespace(conversation="CONV-demo", sender="owner@example.com",
                                    message_type="text", creation=self.now)):
            with self.subTest(message=msg):
                self.db.get_value.return_value = msg
                with self.assertRaises(StopError) as error:
                    self.stop(message_id="MSG-demo")
                self.assertEqual(error.exception.code, "CHAT_NOT_FOUND")
        self.lock_location.assert_not_called()
        self.lock_conversations.assert_not_called()

    def test_static_share_rejected(self):
        self.row.kind = "static"
        with self.assertRaises(StopError) as error:
            self.stop(message_id="MSG-demo")
        self.assertEqual(error.exception.code, "CHAT_INVALID_STATE")
        self.terminate.assert_not_called()


if __name__ == "__main__":
    unittest.main()
