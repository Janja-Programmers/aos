"""Historical usernames remain reserved to prevent handle impersonation."""

from __future__ import annotations

import frappe
from frappe.model.document import Document

from aos.services.accounts.identity import normalize_public_account_id
from aos.services.accounts.username import normalize_username


class AOSUsernameReservation(Document):
    def autoname(self):
        self.name = normalize_username(self.username)

    def validate(self):
        username = normalize_username(self.username)
        if username != self.name:
            frappe.throw("Username reservation identity is immutable.", frappe.ValidationError)
        self.username = username
        if self.account_id:
            if not normalize_public_account_id(self.account_id):
                frappe.throw("Invalid account reference.", frappe.ValidationError)
        elif self.is_current:
            frappe.throw("Active username requires an account reference.", frappe.ValidationError)
        if not self.is_new():
            original = self.get_doc_before_save()
            if original and (original.username != username or (original.account_id and self.account_id and original.account_id != self.account_id)):
                frappe.throw("Username reservation ownership is immutable.", frappe.ValidationError)
