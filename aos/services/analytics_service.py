from __future__ import annotations

from datetime import timedelta

import frappe

from aos.api.shared.db import is_duplicate_entry_error
from frappe.utils import getdate



class AnalyticsService:
    """Durable daily Shorts aggregates built from bounded semantic events.

    All playback signals are durable events. Daily aggregates can be rebuilt
    for any date without Redis expiry or double-applying counter deltas.
    """

    @classmethod
    def aggregate_short_metrics(cls, short_id: str, date=None):
        day = getdate(date) if date else getdate()
        views = cls._event_count(short_id, day, "qualified_view")
        completions = cls._event_count(short_id, day, "complete")
        rewatches = cls._event_count(short_id, day, "rewatch")
        early_skips = cls._event_count(short_id, day, "early_skip")
        shares = cls._event_count(short_id, day, "share")
        downloads = cls._event_count(short_id, day, "download")
        likes = cls._table_count("AOS Short Like", short_id, day)
        comments = cls._table_count("AOS Short Comment", short_id, day, extra="AND status='active'")
        saves = cls._table_count("AOS Short Save", short_id, day)
        reposts = cls._table_count("AOS Short Repost", short_id, day)
        unique_viewers = cls._unique_viewers(short_id, day)
        watch_time_ms = cls._event_watch_ms(short_id, day)
        impressions = cls._event_count(short_id, day, "impression")
        avg_watch = (watch_time_ms / views) if views else 0
        completion_rate = (completions / views) if views else 0
        cls._upsert_metrics(
            short_id=short_id, date=day, impressions=impressions, views=views,
            unique_viewers=unique_viewers, watch_time_ms=watch_time_ms,
            avg_watch_time=avg_watch, completion_rate=completion_rate,
            rewatches=rewatches, early_skips=early_skips, likes=likes,
            comments=comments, shares=shares, saves=saves, downloads=downloads,
            reposts=reposts,
        )
        cls.refresh_short_totals(short_id)
        try:
            frappe.enqueue(
                "aos.tasks.shorts.update_single_short_ranking", short_id=short_id,
                queue="short", enqueue_after_commit=True,
            )
        except Exception:
            frappe.log_error(frappe.get_traceback(), "AnalyticsService ranking enqueue failed")

    @classmethod
    def reconcile_pending_events(cls, *, limit: int = 2000) -> dict[str, int]:
        """Replay durable event offsets and checkpoint them atomically with rollups.

        Pending markers, unlike timestamp watermarks, cannot skip a late-
        committing transaction. A crash rolls back both the daily upsert and
        the marker update. Reprocessing is safe because snapshots use SQL
        event counts/sums instead of applying event deltas twice.
        """
        size = max(1, min(int(limit), 5000))
        rows = frappe.db.sql(
            """SELECT name,short,DATE(creation) AS event_day
               FROM `tabAOS Short Event` WHERE rollup_pending=1
               ORDER BY creation ASC,name ASC LIMIT %s FOR UPDATE""",
            (size,), as_dict=True,
        )
        if not rows:
            return {"events_reconciled": 0, "days_rebuilt": 0}
        grouped = sorted({(str(row.short), str(row.event_day)) for row in rows})
        for short_id, day in grouped:
            if frappe.db.exists("AOS Short", short_id):
                cls.aggregate_short_metrics(short_id, date=day)
        frappe.db.sql(
            "UPDATE `tabAOS Short Event` SET rollup_pending=0 WHERE name IN %(ids)s",
            {"ids": tuple(str(row.name) for row in rows)},
        )
        return {"events_reconciled": len(rows), "days_rebuilt": len(grouped)}

    @classmethod
    def rebuild_short_history(cls, short_id: str) -> int:
        """Explicit exact historical backfill from committed SQL events."""
        days = frappe.db.sql(
            "SELECT DISTINCT DATE(creation) AS day FROM `tabAOS Short Event` WHERE short=%s ORDER BY day",
            (short_id,), as_dict=True,
        )
        for row in days:
            cls.aggregate_short_metrics(short_id, date=row.day)
        return len(days)

    @classmethod
    def refresh_short_totals(cls, short_id: str):
        # Derived Short counters are materialized from the durable event ledger.
        values = {
            "like_count": cls._total_table_count("AOS Short Like", short_id),
            "comment_count": cls._total_table_count("AOS Short Comment", short_id, extra="AND status='active'"),
            "save_count": cls._total_table_count("AOS Short Save", short_id),
            "repost_count": cls._total_table_count("AOS Short Repost", short_id),
            "impression_count": cls._total_event_count(short_id, "impression"),
            "view_count": cls._total_event_count(short_id, "qualified_view"),
            "unique_viewer_count": frappe.db.count("AOS Short View", {"short": short_id, "qualified": 1}),
            "watch_time_ms": cls._total_watch_ms(short_id),
            "completion_count": cls._total_event_count(short_id, "complete"),
            "rewatch_count": cls._total_event_count(short_id, "rewatch"),
            "early_skip_count": cls._total_event_count(short_id, "early_skip"),
            "share_count": cls._total_event_count(short_id, "share"),
            "download_count": cls._total_event_count(short_id, "download"),
        }
        frappe.db.set_value("AOS Short", short_id, values, update_modified=False)

    @staticmethod
    def _day_bounds(day):
        # Half-open ranges preserve the MariaDB creation-index access path.
        return f"{day} 00:00:00", f"{day + timedelta(days=1)} 00:00:00"

    @classmethod
    def _event_count(cls, short_id, day, event_type):
        start, end = cls._day_bounds(day)
        row = frappe.db.sql(
            """SELECT COUNT(*) FROM `tabAOS Short Event`
               WHERE short=%s AND event_type=%s AND creation >= %s AND creation < %s""",
            (short_id, event_type, start, end),
        )
        return int(row[0][0] or 0)

    @classmethod
    def _event_watch_ms(cls, short_id, day):
        start, end = cls._day_bounds(day)
        row = frappe.db.sql(
            """SELECT COALESCE(SUM(watch_ms),0) FROM `tabAOS Short Event`
               WHERE short=%s AND event_type='watch' AND creation >= %s AND creation < %s""",
            (short_id, start, end),
        )
        return int(row[0][0] or 0)

    @staticmethod
    def fresh_playback_metrics(short_id: str) -> dict[str, int]:
        """Real-time, durable creator projection; no Redis/cron freshness dependency."""
        rows = frappe.db.sql(
            """SELECT event_type, COUNT(*) AS total,
                      COALESCE(SUM(CASE WHEN event_type='watch' THEN watch_ms ELSE 0 END),0) AS watch_ms
               FROM `tabAOS Short Event` WHERE short=%s GROUP BY event_type""",
            (short_id,), as_dict=True,
        )
        counts = {str(row.event_type): int(row.total or 0) for row in rows}
        watched = sum(int(row.watch_ms or 0) for row in rows)
        unique = frappe.db.count("AOS Short View", {"short": short_id, "qualified": 1})
        return {
            "impressions": counts.get("impression", 0),
            "views": counts.get("qualified_view", 0),
            "unique_viewers": int(unique),
            "watch_time_ms": watched,
            "completion_count": counts.get("complete", 0),
            "rewatch_count": counts.get("rewatch", 0),
            "early_skip_count": counts.get("early_skip", 0),
        }

    @classmethod
    def _unique_viewers(cls, short_id, day):
        start, end = cls._day_bounds(day)
        row = frappe.db.sql(
            """SELECT COUNT(DISTINCT CASE WHEN user IS NOT NULL AND user!='' THEN CONCAT('u:',user) ELSE CONCAT('s:',session_id) END)
               FROM `tabAOS Short Event`
               WHERE short=%s AND event_type='qualified_view' AND creation >= %s AND creation < %s""",
            (short_id, start, end),
        )
        return int(row[0][0] or 0)

    @classmethod
    def _table_count(cls, doctype, short_id, day, *, extra=""):
        if doctype not in {"AOS Short Like", "AOS Short Comment", "AOS Short Save", "AOS Short Repost"}:
            raise ValueError("Unsupported Short metrics source")
        if extra not in {"", "AND status='active'"} or (extra and doctype != "AOS Short Comment"):
            raise ValueError("Unsupported Short metrics predicate")
        start, end = cls._day_bounds(day)
        row = frappe.db.sql(
            f"SELECT COUNT(*) FROM `tab{doctype}` WHERE short=%s AND creation >= %s AND creation < %s {extra}",
            (short_id, start, end),
        )
        return int(row[0][0] or 0)

    @staticmethod
    def _total_table_count(doctype, short_id, *, extra=""):
        if doctype not in {"AOS Short Like", "AOS Short Comment", "AOS Short Save", "AOS Short Repost"}:
            raise ValueError("Unsupported Short metrics source")
        if extra not in {"", "AND status='active'"} or (extra and doctype != "AOS Short Comment"):
            raise ValueError("Unsupported Short metrics predicate")
        row = frappe.db.sql(f"SELECT COUNT(*) FROM `tab{doctype}` WHERE short=%s {extra}", (short_id,))
        return int(row[0][0] or 0)

    @staticmethod
    def _total_event_count(short_id, event_type):
        row = frappe.db.sql("SELECT COUNT(*) FROM `tabAOS Short Event` WHERE short=%s AND event_type=%s", (short_id, event_type))
        return int(row[0][0] or 0)

    @staticmethod
    def _total_watch_ms(short_id):
        result = frappe.db.sql(
            "SELECT COALESCE(SUM(watch_ms),0) FROM `tabAOS Short Event` WHERE short=%s AND event_type='watch'",
            (short_id,),
        )
        return int(result[0][0] or 0)

    @classmethod
    def _upsert_metrics(
        cls, *, short_id, date, impressions, views, unique_viewers, watch_time_ms,
        avg_watch_time, completion_rate, rewatches, early_skips, likes, comments,
        shares, saves, downloads, reposts,
    ):
        values = {
            "impressions": impressions, "views": views, "unique_viewers": unique_viewers,
            "watch_time_ms": watch_time_ms, "avg_watch_time_ms": int(avg_watch_time),
            "completion_rate": float(completion_rate), "rewatches": rewatches,
            "early_skips": early_skips, "likes": likes, "comments": comments,
            "shares": shares, "saves": saves, "downloads": downloads, "reposts": reposts,
        }
        key = {"short": short_id, "date": date}
        existing = frappe.db.get_value("AOS Short Metrics Daily", key, "name")
        if existing:
            frappe.db.set_value("AOS Short Metrics Daily", existing, values, update_modified=False)
            return
        try:
            frappe.get_doc({"doctype": "AOS Short Metrics Daily", **key, **values}).insert(ignore_permissions=True)
        except Exception as exc:
            if not is_duplicate_entry_error(exc):
                raise
            # Another worker inserted the same (short, date) after our lookup.
            # The unique index owns correctness; retry only the exact day row.
            existing = frappe.db.get_value("AOS Short Metrics Daily", key, "name")
            if not existing:
                raise
            frappe.db.set_value("AOS Short Metrics Daily", existing, values, update_modified=False)
