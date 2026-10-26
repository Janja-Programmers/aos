from __future__ import annotations
import frappe
from frappe.model.document import Document
from aos.services.shorts.identity import generate_comment_id
from aos.services.shorts.policy import can_comment

class AOSShortComment(Document):
    def autoname(self):
        self.name = generate_comment_id()

    def before_insert(self):
        if not self.user:
            self.user = frappe.session.user
        self.status = self.status or "active"
        if not self.parent_comment:
            return
        parent = frappe.db.get_value(
            "AOS Short Comment", self.parent_comment,
            ["short", "root_comment", "status"], as_dict=True,
        )
        if not parent or parent.short != self.short or parent.status != "active":
            frappe.throw("Invalid parent comment")
        root_id = str(parent.root_comment or self.parent_comment)
        # Synchronize creation with full-thread deletion.
        frappe.db.sql("SELECT name FROM `tabAOS Short Comment` WHERE name=%s FOR UPDATE", (root_id,))
        if frappe.db.get_value("AOS Short Comment", root_id, "status") != "active":
            frappe.throw("Comment thread is unavailable")
        self.root_comment = root_id

    def validate(self):
        if not self.user or self.user == "Guest":
            frappe.throw("Login required to comment")
        body = str(self.comment or "").strip()
        if not body or len(body) > 500:
            frappe.throw("Invalid comment")
        self.comment = body
        short = frappe.db.get_value(
            "AOS Short", self.short,
            ["name", "owner", "lifecycle_status", "processing_status", "moderation_status", "audience", "allow_comments"],
            as_dict=True,
        )
        if not short or not can_comment(short, viewer=self.user):
            frappe.throw("Commenting is not allowed")

    def after_insert(self):
        if not self.parent_comment:
            frappe.db.set_value(self.doctype, self.name, "root_comment", self.name, update_modified=False)
        frappe.db.sql(
            "UPDATE `tabAOS Short` SET comment_count=COALESCE(comment_count,0)+1,last_engagement_at=NOW() WHERE name=%s",
            (self.short,),
        )
        if self.parent_comment:
            frappe.db.sql(
                "UPDATE `tabAOS Short Comment` SET reply_count=COALESCE(reply_count,0)+1 WHERE name=%s",
                (self.root_comment,),
            )

    def soft_delete(self):
        """Soft-delete the comment and all descendants within one transaction."""
        root = str(self.root_comment or self.name)
        frappe.db.sql("SELECT name FROM `tabAOS Short Comment` WHERE name=%s FOR UPDATE", (root,))
        if self.status == "deleted":
            return
        if self.parent_comment:
            descendants = frappe.db.sql(
                """WITH RECURSIVE tree AS (
                       SELECT name FROM `tabAOS Short Comment` WHERE name=%s
                       UNION ALL
                       SELECT c.name FROM `tabAOS Short Comment` c
                       INNER JOIN tree ON c.parent_comment=tree.name
                       WHERE c.short=%s
                   ) SELECT name FROM tree""",
                (self.name, self.short),
            )
            ids = tuple(row[0] for row in descendants)
            if not ids:
                return
            frappe.db.sql(
                "UPDATE `tabAOS Short Comment` SET status='deleted' WHERE name IN %s AND status='active'",
                (ids,),
            )
        else:
            frappe.db.sql(
                """UPDATE `tabAOS Short Comment` SET status='deleted', reply_count=0
                   WHERE short=%s AND (name=%s OR root_comment=%s) AND status='active'""",
                (self.short, root, root),
            )
        affected = int(frappe.db.sql("SELECT ROW_COUNT()")[0][0] or 0)
        if affected:
            frappe.db.sql(
                """UPDATE `tabAOS Short` SET comment_count=GREATEST(COALESCE(comment_count,0)-%s,0)
                   WHERE name=%s""", (affected, self.short),
            )
            if self.parent_comment:
                frappe.db.sql(
                    """UPDATE `tabAOS Short Comment` SET reply_count=GREATEST(COALESCE(reply_count,0)-%s,0)
                       WHERE name=%s""", (affected, root),
                )
        self.status = "deleted"
