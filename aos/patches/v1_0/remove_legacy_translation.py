"""Pre-production schema migration: permanently retire the Chat translation DocType."""
from __future__ import annotations
import frappe

def execute():
    if frappe.db.exists("DocType", "AOS Message Translation"):
        frappe.delete_doc("DocType", "AOS Message Translation", force=True, ignore_permissions=True)
