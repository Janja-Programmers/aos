from __future__ import annotations

from unittest.mock import patch

import frappe
from frappe.tests.utils import FrappeTestCase
from frappe.utils import add_to_date, now_datetime

from aos.services.video_monitoring import video_monitoring_snapshot
from aos.tests.outbox_fixtures import create_durable_job, create_outbox


class TestVideoMonitoringRuntime(FrappeTestCase):
    def test_active_dead_letter_and_terminal_history_are_distinguished(self):
        baseline = video_monitoring_snapshot()
        fixture = create_durable_job("video_processing", status="Processing")
        with patch("aos.services.transactional_outbox.register_after_commit_publish"):
            outbox = create_outbox(fixture)
        frappe.db.set_value(outbox.doctype, outbox.name, {"status": "Dead Letter", "attempt_count": 3, "max_attempts": 3})
        self.assertEqual(video_monitoring_snapshot()["abandoned_active"], baseline["abandoned_active"] + 1)
        frappe.db.set_value(fixture.doctype, fixture.job.name, "status", "Failed")
        self.assertEqual(video_monitoring_snapshot()["abandoned_active"], baseline["abandoned_active"])
        frappe.db.set_value(fixture.domain_doctype, fixture.domain_name, "modified", add_to_date(now_datetime(), minutes=-10), update_modified=False)
        self.assertEqual(video_monitoring_snapshot()["orphan_publications"], baseline["orphan_publications"] + 1)

    def test_compatibility_block_and_callback_deadline_use_database_evidence(self):
        baseline = video_monitoring_snapshot()
        fixture = create_durable_job("video_processing", status="Queued")
        with patch("aos.services.transactional_outbox.register_after_commit_publish"):
            outbox = create_outbox(fixture)
        frappe.db.set_value(outbox.doctype, outbox.name, {"status": "Queued", "last_error": "VIDEO_COMPATIBILITY_MISMATCH"})
        self.assertEqual(video_monitoring_snapshot()["compatibility_blocked"], baseline["compatibility_blocked"] + 1)
        frappe.db.set_value(outbox.doctype, outbox.name, {"status": "Published", "callback_deadline_at": add_to_date(now_datetime(), minutes=-10)})
        snapshot = video_monitoring_snapshot()
        self.assertEqual(snapshot["compatibility_blocked"], baseline["compatibility_blocked"])
        self.assertEqual(snapshot["callback_overdue"], baseline["callback_overdue"] + 1)
