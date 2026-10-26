"""Atomic relation and event operations, backed by database uniqueness."""
from __future__ import annotations

from typing import Any

import frappe

from aos.api.shared.db import is_duplicate_entry_error


def insert_once(doctype: str, payload: dict[str, Any], unique_filters: dict[str, Any]):
    try:
        doc = frappe.get_doc({"doctype": doctype, **payload})
        doc.insert(ignore_permissions=True)
        return doc, True
    except Exception as exc:
        if not is_duplicate_entry_error(exc):
            raise
        existing = frappe.db.get_value(doctype, unique_filters, "name")
        if not existing:
            raise
        return frappe.get_doc(doctype, existing), False


def delete_once(doctype: str, unique_filters: dict[str, Any]) -> bool:
    existing = frappe.db.get_value(doctype, unique_filters, "name")
    if not existing:
        return False
    try:
        frappe.delete_doc(doctype, existing, ignore_permissions=True)
        return True
    except frappe.DoesNotExistError:
        return False


def insert_short_event_once(payload: dict[str, Any], event_key: str) -> bool:
    _, created = insert_once("AOS Short Event", {**payload, "event_key": event_key}, {"event_key": event_key})
    return created
