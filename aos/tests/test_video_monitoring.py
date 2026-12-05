from __future__ import annotations

from datetime import datetime
from unittest import TestCase
from unittest.mock import MagicMock, patch

from aos.services import video_monitoring as monitoring


class TestVideoMonitoring(TestCase):
    def test_database_snapshot_uses_frappe_clock_and_read_only_queries(self):
        now = datetime(2026, 12, 5, 12, 0)
        db = MagicMock()
        db.sql.side_effect = [[{"pending_dispatch": 3, "oldest_dispatch_age_seconds": 320,
                               "compatibility_blocked": 1, "abandoned_active": 2,
                               "manual_review_active": 0, "callback_overdue": 1}],
                              [{"orphan_publications": 1}], [{"jobs_missing_outbox": 2}]]
        with patch.object(monitoring.frappe, "db", db), patch.object(monitoring, "now_datetime", return_value=now):
            values = monitoring.video_monitoring_snapshot()
        self.assertEqual(values["abandoned_active"], 2)
        self.assertEqual(values["orphan_publications"], 1)
        self.assertEqual(values["jobs_missing_outbox"], 2)
        self.assertEqual(values["oldest_dispatch_age_seconds"], 320)
        self.assertEqual(db.sql.call_args_list[0].args[1], (now, now))
        self.assertEqual(db.sql.call_args_list[1].args[1], (now,))
        for call in db.sql.call_args_list:
            self.assertTrue(call.args[0].lstrip().startswith("SELECT"))
            self.assertNotIn("NOW()", call.args[0])
        db.commit.assert_not_called()
        db.set_value.assert_not_called()

    def test_watchdog_heartbeat_fresh_stale_missing_and_clock_skew(self):
        cache = MagicMock()
        with patch.object(monitoring.frappe, "cache", return_value=cache), patch.object(monitoring.time, "time", return_value=1000):
            monitoring.record_reconciliation_run({"errors": 2})
            cache.set_value.assert_called_once_with(monitoring.HEARTBEAT_KEY, {"finished_epoch": 1000, "errors": 2}, expires_in_sec=86400)
            cache.get_value.return_value = {"finished_epoch": 990, "errors": 2}
            self.assertEqual(monitoring.heartbeat_snapshot(), {"present": 1, "age_seconds": 10, "errors": 2})
            cache.get_value.return_value = {"finished_epoch": 500, "errors": 0}
            self.assertEqual(monitoring.heartbeat_snapshot()["age_seconds"], 500)
            cache.get_value.return_value = None
            self.assertEqual(monitoring.heartbeat_snapshot()["present"], 0)
            cache.get_value.return_value = {"finished_epoch": 1100, "errors": 0}
            with self.assertRaises(ValueError):
                monitoring.heartbeat_snapshot()

    def test_cache_failure_does_not_break_recovery(self):
        with patch.object(monitoring.frappe, "cache", side_effect=TimeoutError):
            monitoring.record_reconciliation_run({"errors": 0})
            with self.assertRaises(TimeoutError):
                monitoring.heartbeat_snapshot()

    def test_unavailable_database_does_not_export_false_zero_backlog(self):
        from aos.utils.metrics import _safe_video_metrics
        lines = []
        with patch.object(monitoring, "video_monitoring_snapshot", side_effect=TimeoutError("private database URL")), patch.object(monitoring, "heartbeat_snapshot", return_value={"present": 1, "age_seconds": 10, "errors": 0}):
            _safe_video_metrics(lines)
        payload = "\n".join(lines)
        self.assertIn('aos_video_monitoring_ready{category="database"} 0', payload)
        self.assertIn('aos_video_monitoring_ready{category="watchdog"} 1', payload)
        self.assertNotIn("aos_video_pending_dispatch", payload)
        self.assertNotIn("private database URL", payload)
