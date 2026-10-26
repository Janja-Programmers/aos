"""Static checks that Shorts analytics remains safe on large daily event tables."""
from __future__ import annotations

import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


class TestAnalyticsRollupSourceGuards(unittest.TestCase):
    def test_daily_counts_use_sargable_half_open_ranges(self):
        source = (ROOT / "aos/services/analytics_service.py").read_text()
        # Date projection/grouping is permitted; only wrapping indexed WHERE columns is forbidden.
        self.assertNotRegex(source, r"(?i)WHERE\s+DATE\s*\(\s*creation\s*\)")
        self.assertIn("creation >= %s AND creation < %s", source)
        self.assertIn("day + timedelta(days=1)", source)
        self.assertIn('raise ValueError("Unsupported Short metrics source")', source)

    def test_source_indexes_match_bounded_daily_rollup_filters(self):
        indexes = (ROOT / "aos/patches/v1_0/install_shorts_indexes.py").read_text()
        for name in (
            "idx_short_event_rollup", "idx_short_like_rollup",
            "idx_short_save_rollup", "idx_short_repost_rollup",
            "idx_short_comment_rollup",
        ):
            with self.subTest(index=name):
                self.assertIn(f'"{name}"', indexes)

    def test_per_day_insert_races_use_database_uniqueness(self):
        service = (ROOT / "aos/services/analytics_service.py").read_text()
        indexes = (ROOT / "aos/patches/v1_0/install_shorts_indexes.py").read_text()
        self.assertIn('"uq_short_metrics_day", ("short", "date"), True', indexes)
        self.assertIn("is_duplicate_entry_error(exc)", service)
        self.assertIn('frappe.db.get_value("AOS Short Metrics Daily", key, "name")', service)

    def test_pending_event_replay_is_transactional_and_bounded(self):
        analytics = (ROOT / "aos/services/analytics_service.py").read_text()
        tasks = (ROOT / "aos/tasks/shorts.py").read_text()
        self.assertIn("rollup_pending=1", analytics)
        self.assertIn("rollup_pending=0", analytics)
        self.assertIn("LIMIT %s FOR UPDATE", analytics)
        self.assertIn("AnalyticsService.reconcile_pending_events", tasks)
        self.assertNotIn("hot_metrics", analytics)


if __name__ == "__main__":
    unittest.main()
