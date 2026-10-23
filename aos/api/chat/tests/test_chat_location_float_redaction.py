"""Regression tests: Frappe Float columns are NOT NULL in MariaDB.

Exercises actual location mutations with a simulated NOT NULL guard instead of
mocking away the UPDATE statements that failed in staging.
"""
from __future__ import annotations

import ast
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import Mock


FILE = Path(__file__).resolve().parents[3] / "services/chat/location_ops.py"
NUMERIC_COLUMNS = ("latitude", "longitude", "accuracy_m")


def load_functions(*names: str, env: dict):
    tree = ast.parse(FILE.read_text(encoding="utf-8"))
    selected = [node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name in names]
    if len(selected) != len(names):
        raise AssertionError("Missing location lifecycle function")
    exec(compile(ast.Module(body=selected, type_ignores=[]), str(FILE), "exec"), env)
    return env


class StrictFloatDB:
    def __init__(self):
        self.calls: list[tuple[str, object]] = []
        self.set_value = Mock()
        self.get_value = Mock(return_value="CONV-test")

    def sql(self, sql, params=None, **kwargs):
        normalized = " ".join(sql.lower().split())
        for column in NUMERIC_COLUMNS:
            if f"{column}=null" in normalized or f"{column} = null" in normalized:
                raise ValueError(f"Column '{column}' cannot be null")
        self.calls.append((normalized, params))
        return []


class TestLocationFloatRedaction(unittest.TestCase):
    def setUp(self):
        self.db = StrictFloatDB()
        self.now = datetime(2026, 10, 23, 14, 42)
        self.env = {
            "frappe": SimpleNamespace(db=self.db),
            "now_datetime": lambda: self.now,
            "active_members": lambda conv: [],
            "publish_after_commit": Mock(),
        }
        load_functions("terminate_location", "revoke_location", "revoke_owner_live_locations", env=self.env)

    def assert_erased(self):
        self.assertEqual(len(self.db.calls), 1)
        sql, _ = self.db.calls[0]
        for column in NUMERIC_COLUMNS:
            self.assertIn(f"{column}=0", sql)
        self.assertIn("last_position_at=null", sql)

    def test_stop_clears_precise_position_without_null_float(self):
        self.env["terminate_location"]("MSG-test", status="stopped", ended_at=self.now)
        self.assert_erased()
        self.assertEqual(self.db.calls[0][1], ("stopped", self.now, "MSG-test"))

    def test_expiry_clears_precise_position_without_null_float(self):
        self.env["terminate_location"]("MSG-test", status="expired", ended_at=self.now)
        self.assert_erased()
        self.assertEqual(self.db.calls[0][1][0], "expired")

    def test_message_delete_revokes_and_clears_precise_position(self):
        self.env["revoke_location"]("MSG-test")
        self.assert_erased()
        self.assertIn("status='revoked'", self.db.calls[0][0])

    def test_group_departure_revokes_and_clears_precise_position(self):
        self.env["revoke_owner_live_locations"]("CONV-test", "user@example.com")
        self.assert_erased()
        self.assertEqual(self.db.calls[0][1][1:], ("CONV-test", "user@example.com"))

    def test_terminal_message_projection_never_leaks_redaction_marker(self):
        self.env["get_datetime"] = lambda value: value
        load_functions("_effective_status", "_public_location", env=self.env)
        now = self.now
        row = SimpleNamespace(kind="live", status="stopped", latitude=0.0,
                              longitude=0.0, accuracy_m=0.0, label=None,
                              duration_seconds=900, started_at=now-timedelta(minutes=2),
                              expires_at=now+timedelta(minutes=13),last_position_at=None)
        result = self.env["_public_location"](row, now=now)
        self.assertIsNone(result["latitude"])
        self.assertIsNone(result["longitude"])
        self.assertIsNone(result["accuracy_m"])
        row.status = "active"
        row.latitude = -4.04
        row.longitude = 39.66
        result = self.env["_public_location"](row, now=now)
        self.assertEqual(result["latitude"], -4.04)
        self.assertEqual(result["longitude"], 39.66)
        self.assertIsNone(result["accuracy_m"])  # 0.0 means not supplied

    def test_live_position_without_accuracy_never_writes_null_float(self):
        now = self.now
        row = SimpleNamespace(name="LOC-test", kind="live", status="active",
            expires_at=now+timedelta(minutes=10), position_sequence=0,
            last_position_at=now-timedelta(seconds=10), latitude=1.23,
            longitude=4.56, accuracy_m=5.0, label=None,
            duration_seconds=900, started_at=now-timedelta(seconds=80))
        class Row(dict):
            __getattr__ = dict.get
            __setattr__ = dict.__setitem__

        row = Row(vars(row))
        point = {"latitude": 1.3, "longitude": 4.6, "accuracy_m": None}
        env = {**self.env,
            "require_login": lambda: ("user@example.com", None),
            "rate_limit": lambda **kw: None,
            "rate_limit_key": lambda *args: "test",
            "location_coordinates": lambda kw: point,
            "lock_conversations": lambda ids: None,
            "_visible_message": lambda **kw: SimpleNamespace(sender="user@example.com", creation=now),
            "_lock_location": lambda mid: row,
            "_notify_location": Mock(),
            "ChatError": Exception,
            "ok": lambda m, *, data: {"ok": True, "data": data},
            "_effective_status": lambda r, *, now: r.status,
            "get_datetime": lambda value: value,
            "MAX_UPDATE_REQUESTS_PER_MINUTE": 30,
            "POSITION_INTERVAL_SECONDS": 4,
        }
        # Runs the actual update function, with its numeric data sent to db.set_value.
        load_functions("_effective_status", "_public_location", "update_live_location_impl", env=env)
        env["update_live_location_impl"](message_id="MSG-test", latitude=1.3,
                                          longitude=4.6, sequence=1)
        updates = self.db.set_value.call_args.args[2]
        self.assertEqual(updates["accuracy_m"], 0.0)
        self.assertEqual(updates["latitude"], 1.3)

    def test_new_location_without_accuracy_uses_numeric_default(self):
        doc = SimpleNamespace(insert=Mock())
        db = self.db
        frappe = SimpleNamespace(db=db, new_doc=lambda kind: doc)
        env = {"frappe": frappe, "now_datetime": lambda: self.now,
               "ChatError": Exception}
        load_functions("create_location_share",env=env)
        share = {"kind":"static", "latitude":-4.04, "longitude":39.66, "accuracy_m":None}
        env["create_location_share"](message_id="MSG-test", conversation_id="CONV-test",
                                     owner="user@example.com", share=share)
        self.assertEqual(doc.accuracy_m, 0.0)
        doc.insert.assert_called_once_with(ignore_permissions=True)


if __name__ == "__main__":
    unittest.main()
