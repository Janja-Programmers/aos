"""Viewer-specific wording for durable Chat-owned group lifecycle messages."""

import json
import unittest

from aos.services.chat.system_event_text import render_system_event


DANIEL = {"user": "daniel@example.com", "name": "Daniel"}
JANE = {"user": "jane@example.com", "name": "Jane"}
PETER = {"user": "peter@example.com", "name": "Peter"}
MARY = {"user": "mary@example.com", "name": "Mary"}


def event(kind, *, targets=(), title=None):
    return json.dumps({
        "version": 1,
        "kind": kind,
        "actor": DANIEL,
        "targets": list(targets),
        "title": title,
    })


def shown(data, viewer, fallback="Daniel did something."):
    return render_system_event(data, viewer=viewer["user"], fallback=fallback)


class GroupSystemEventWordingTest(unittest.TestCase):
    def test_added_single_person_views(self):
        data = event("members_added", targets=[JANE])
        self.assertEqual(shown(data, DANIEL), "You added Jane.")
        self.assertEqual(shown(data, JANE), "Daniel added you.")
        self.assertEqual(shown(data, MARY), "Daniel added Jane.")

    def test_multiple_people_preserve_order_and_personalize_only_target(self):
        data = event("members_added", targets=[JANE, PETER])
        self.assertEqual(shown(data, DANIEL), "You added Jane and Peter.")
        self.assertEqual(shown(data, JANE), "Daniel added you and Peter.")
        self.assertEqual(shown(data, PETER), "Daniel added Jane and you.")
        self.assertEqual(shown(data, MARY), "Daniel added Jane and Peter.")

    def test_large_group_list(self):
        data = event("members_added", targets=[JANE, PETER, MARY])
        self.assertEqual(shown(data, DANIEL), "You added Jane, Peter, and Mary.")
        self.assertEqual(shown(data, MARY), "Daniel added Jane, Peter, and you.")

    def test_group_metadata_and_creation(self):
        for kind, actor_text, other_text in [
            ("created", "You created the group.", "Daniel created the group."),
            ("avatar_changed", "You changed the group photo.", "Daniel changed the group photo."),
            ("avatar_removed", "You removed the group photo.", "Daniel removed the group photo."),
            ("left", "You left the group.", "Daniel left the group."),
        ]:
            with self.subTest(kind=kind):
                self.assertEqual(shown(event(kind), DANIEL), actor_text)
                self.assertEqual(shown(event(kind), MARY), other_text)
        self.assertEqual(shown(event("title_changed", title="Sales"), DANIEL), "You changed the group name to “Sales”.")
        self.assertEqual(shown(event("title_changed", title="Sales"), JANE), "Daniel changed the group name to “Sales”.")

    def test_role_transfer_and_removal(self):
        cases = (
            ("member_removed", "You removed Jane.", "Daniel removed you.", "Daniel removed Jane."),
            ("made_admin", "You made Jane a group admin.", "Daniel made you a group admin.", "Daniel made Jane a group admin."),
            ("removed_admin", "You removed Jane as a group admin.", "Daniel removed you as a group admin.", "Daniel removed Jane as a group admin."),
            ("owner_transferred", "You made Jane the group owner.", "Daniel made you the group owner.", "Daniel made Jane the group owner."),
        )
        for kind, actor_text, target_text, other_text in cases:
            with self.subTest(kind=kind):
                data = event(kind, targets=[JANE])
                self.assertEqual(shown(data, DANIEL), actor_text)
                self.assertEqual(shown(data, JANE), target_text)
                self.assertEqual(shown(data, MARY), other_text)

    def test_same_display_name_uses_identity_not_text_replacement(self):
        other_daniel = {"user": "other@example.com", "name": "Daniel"}
        data = event("members_added", targets=[other_daniel])
        self.assertEqual(shown(data, other_daniel), "Daniel added you.")
        self.assertEqual(shown(data, DANIEL), "You added Daniel.")

    def test_text_only_and_call_text_and_invalid_events_are_unchanged(self):
        fallback = "📞 Call ended (12s)"
        for data in (None, "", "{", "[]", "{}", '{"version": 2}', event("invalid"),
                     '{"version":1,"kind":"members_added","actor":[],"targets":[]}'):
            with self.subTest(data=data):
                self.assertEqual(render_system_event(data, viewer=JANE["user"], fallback=fallback), fallback)
        self.assertIsNone(render_system_event(None, viewer=JANE["user"], fallback=None))


if __name__ == "__main__":
    unittest.main()
