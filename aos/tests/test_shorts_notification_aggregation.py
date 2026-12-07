"""Grouped inbox projection, signed cursors and mutation boundaries."""
from datetime import datetime, timedelta
from unittest import TestCase
from unittest.mock import MagicMock, patch

from aos.services.notifications import aggregation as agg
from aos.services.shorts import cursor as signed_cursor

NOW = datetime(2026, 12, 7, 10, 30)
SHORT = "SHR-" + "A" * 20
OTHER = "SHR-" + "B" * 20
COMMENT = "SHC-" + "C" * 20
OWNER = "owner@example.invalid"


def row(name, actor, *, minutes=0, kind="short_like", short=SHORT, comment=None, read=False):
    return {"name": name, "type": kind, "actor": actor, "title": "Title", "body": "Body",
            "payload": {"short_id": short, **({"comment_id": comment} if comment else {})},
            "creation": NOW - timedelta(minutes=minutes), "is_read": int(read)}


class TestShortsNotificationAggregation(TestCase):
    def test_group_scope_and_unique_actors(self):
        rows = [row("n7", "a", read=True), row("n6", "a", minutes=1),
                row("n5", "b", minutes=2, read=True), row("n4", "a", minutes=3, kind="short_repost"),
                row("n3", "a", minutes=4, short=OTHER),
                row("n2", "a", minutes=5, kind="short_comment_like", comment=COMMENT),
                row("n1", "a", minutes=31)]
        groups = list(agg.project(rows))
        self.assertEqual([g["head"]["name"] for g in groups], ["n7", "n4", "n3", "n2", "n1"])
        self.assertEqual(groups[0]["actors"], {"a", "b"})
        self.assertEqual([r["name"] for r in groups[0]["samples"]], ["n7", "n5"])
        self.assertTrue(groups[0]["unread"])

    def test_other_types_and_distinct_comments_never_group(self):
        rows = [row("a", "a", kind="short_comment"), row("b", "b", kind="short_comment"),
                row("c", "a", kind="short_comment_like", comment=COMMENT),
                row("d", "b", kind="short_comment_like", comment="SHC-" + "D" * 20)]
        groups = list(agg.project(rows))
        self.assertEqual(len(groups), 4)
        self.assertIsNone(groups[0]["key"])
        self.assertIsNone(groups[1]["key"])

    def test_iter_rows_filters_before_grouping_and_keyset(self):
        first = row("z", "hidden")
        second = row("y", "visible", minutes=1)
        third = row("x", "visible", minutes=2)
        with patch.object(agg, "BATCH_SIZE", 2), patch.object(agg.frappe, "db", new_callable=MagicMock) as db, patch.object(
            agg, "inbox_row_visible", side_effect=lambda user, r: r["actor"] != "hidden"
        ):
            db.sql.side_effect = [[first, second], [third]]
            groups = list(agg.project(agg.iter_rows(OWNER, agg.GROUP_TYPES, snapshot=NOW)))
            self.assertEqual(len(groups), 1)
            self.assertEqual(groups[0]["actors"], {"visible"})
            self.assertEqual(groups[0]["head"]["name"], "y")
            params = db.sql.call_args.args[1]
            self.assertEqual(params["created"], second["creation"])
            self.assertEqual(params["name"], "y")
            self.assertEqual(params["snapshot"], NOW)

    def test_scan_budget_fails_without_partial_count(self):
        with patch.object(agg, "SCAN_LIMIT", 1), patch.object(agg.frappe, "db", new_callable=MagicMock) as db, patch.object(
            agg, "inbox_row_visible", return_value=True
        ), patch.object(agg, "count_visible_notifications", return_value=0):
            db.sql.return_value = [row("b", "a"), row("a", "b")]
            with self.assertRaises(agg.AggregationUnavailable):
                agg.grouped_count(OWNER, unread_only=True)

    def test_group_count_includes_other_types_and_any_unread(self):
        rows = [row("c", "a", read=True), row("b", "b", minutes=1), row("a", "a", minutes=31, read=True)]
        with patch.object(agg, "iter_rows", return_value=iter(rows)), patch.object(
            agg, "count_visible_notifications", return_value=3
        ):
            self.assertEqual(agg.grouped_count(OWNER, unread_only=True), 4)

    def test_public_serialization_caps_actor_samples(self):
        groups = list(agg.project([row("c", "alice@private.invalid"), row("b", "bob@private.invalid"),
                                   row("a", "carol@private.invalid")]))
        with patch.object(agg, "serialize_notifications", side_effect=lambda rows: [
            {"id": r["name"], "type": r["type"], "body": "Original", "actor": f"ACC-{r['name']}",
             "actor_display_name": {"c": "Alice", "b": "Bob"}[r["name"]], "actor_avatar": None}
            for r in rows
        ]):
            item = agg.serialize_groups(groups)[0]
            self.assertEqual(item["aggregation"]["actor_count"], 3)
            self.assertEqual(len(item["aggregation"]["actors"]), 2)
            self.assertEqual(item["body"], "Alice, Bob and 1 other liked your short.")
            self.assertNotIn("@private.invalid", repr(item))
            self.assertFalse(item["is_read"])

    def test_signed_pagination_snapshot_and_scope(self):
        rows = [row("d", "a"), row("c", "b", minutes=1), row("b", "a", minutes=2, short=OTHER),
                row("a", "a", minutes=31)]
        with patch.object(signed_cursor, "_secret", return_value=b"unit-test-key"), patch.object(
            agg, "now_datetime", return_value=NOW
        ), patch.object(agg, "iter_rows", side_effect=lambda *a, **kw: iter(rows)) as scan, patch.object(
            agg, "serialize_groups", side_effect=lambda entries: [e["head"]["name"] for e in entries]
        ):
            first, token = agg.grouped_page(OWNER, "activity", agg.GROUP_TYPES, before=None, limit=1)
            self.assertEqual(first, ["d"])
            self.assertTrue(token)
            second, token2 = agg.grouped_page(OWNER, "activity", agg.GROUP_TYPES, before=token, limit=1)
            self.assertEqual(second, ["b"])
            self.assertEqual(scan.call_args.kwargs["snapshot"], NOW)
            third, last = agg.grouped_page(OWNER, "activity", agg.GROUP_TYPES, before=token2, limit=1)
            self.assertEqual(third, ["a"])
            self.assertIsNone(last)
            for user, category, invalid in [("another@example.invalid", "activity", token),
                                           (OWNER, "all", token), (OWNER, "activity", "!" + token),
                                           (OWNER, "activity", "d")]:
                with self.assertRaises(agg.InvalidAggregationCursor):
                    agg.grouped_page(user, category, agg.GROUP_TYPES, before=invalid, limit=1)
            with patch.object(agg, "now_datetime", return_value=NOW + timedelta(minutes=31)):
                with self.assertRaises(agg.InvalidAggregationCursor):
                    agg.grouped_page(OWNER, "activity", agg.GROUP_TYPES, before=token, limit=1)

    def test_group_mutation_filters_other_targets_and_hidden_members(self):
        head = row("z", "a", minutes=1)
        hidden = row("y", "hidden", minutes=2)
        other = row("x", "a", minutes=3, short=OTHER)
        visible = row("w", "b", minutes=4)
        with patch.object(agg.frappe, "db", new_callable=MagicMock) as db, patch.object(
            agg, "inbox_row_visible", side_effect=lambda u, r: r["actor"] != "hidden"
        ):
            db.sql.return_value = [visible, other, hidden, head]
            self.assertEqual(agg.locked_group_members(OWNER, head), [visible, head])
            sql, params = db.sql.call_args.args
            self.assertIn("name <= %(name)s", sql)
            self.assertIn("FOR UPDATE", sql)
            self.assertEqual(params["user"], OWNER)
            self.assertEqual(params["created"], head["creation"])
            self.assertEqual(params["name"], "z")
            self.assertEqual(params["hour"], NOW.replace(minute=0))

    def test_individual_projection_locks_one_owned_row(self):
        anchor = row("z", "a", kind="short_comment")
        with patch.object(agg.frappe, "db", new_callable=MagicMock) as db, patch.object(agg, "inbox_row_visible", return_value=True):
            db.sql.return_value = [anchor]
            self.assertEqual(agg.locked_group_members(OWNER, anchor), [anchor])
            self.assertEqual(db.sql.call_args.args[1], (OWNER, "z"))
            self.assertIn("FOR UPDATE", db.sql.call_args.args[0])

    def test_mutation_budget_fails_before_returning_members(self):
        anchor = row("z", "a")
        with patch.object(agg, "SCAN_LIMIT", 1), patch.object(agg.frappe, "db", new_callable=MagicMock) as db:
            db.sql.return_value = [anchor, row("y", "b")]
            with self.assertRaises(agg.AggregationUnavailable):
                agg.locked_group_members(OWNER, anchor)
