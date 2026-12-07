from __future__ import annotations

import frappe
from frappe.model.document import Document

from aos.services.shorts.comment_reactions import LIKE, validate_insert


class AOSShortCommentDislike(Document):
    def before_insert(self):
        if not self.user:
            self.user = frappe.session.user
        if not self.user or self.user == "Guest":
            frappe.throw("Authentication required")

    def validate(self):
        if self.is_new():
            validate_insert(self, opposite=LIKE)
        else:
            old = self.get_doc_before_save()
            if old and (old.comment != self.comment or old.user != self.user):
                frappe.throw("Comment reactions are immutable")

    def after_insert(self):
        frappe.db.sql("UPDATE `tabAOS Short Comment` SET dislike_count=COALESCE(dislike_count,0)+1 WHERE name=%s", (self.comment,))

    def on_trash(self):
        frappe.db.sql("UPDATE `tabAOS Short Comment` SET dislike_count=GREATEST(COALESCE(dislike_count,0)-1,0) WHERE name=%s", (self.comment,))
