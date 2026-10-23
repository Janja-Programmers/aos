"""Content-neutral durable cache. Unique cache_key is the DB concurrency authority."""
from __future__ import annotations

import frappe

DOCTYPE = "AOS Content Translation"

FIELDS = ["name", "cache_key", "content_type", "content_id", "field_key", "source_hash", "source_language", "target_language",
          "model_build", "translated_text", "status", "retention_class", "error_class", "creation", "modified"]


def get(key: str):
    return frappe.db.get_value(DOCTYPE, {"cache_key": key}, FIELDS, as_dict=True)


def claim(key: str, *, source, src: str, target: str, build: str):
    row = get(key)
    if row:
        return row, False
    doc = frappe.new_doc(DOCTYPE)
    doc.cache_key = key
    doc.content_type = source.ref.kind
    doc.content_id = source.ref.content_id
    doc.field_key = source.ref.field
    doc.source_hash = source.source_hash
    doc.source_language = src
    doc.target_language = target
    doc.model_build = build
    doc.retention_class = source.retention
    doc.status = "PENDING"
    try:
        doc.insert(ignore_permissions=True)
        return doc, True
    except frappe.DuplicateEntryError:
        return get(key), False


def purge(content_type: str, content_id: str, *, field: str | None = None) -> int:
    from .content_registry import FIELDS
    if content_type not in FIELDS:
        raise ValueError("Unsupported translation content kind")
    filters = {"content_type": content_type, "content_id": content_id}
    if field:
        if field not in FIELDS[content_type]:
            raise ValueError("Unsupported translation content field")
        filters["field_key"] = field
    total = 0
    while True:
        rows = frappe.get_all(DOCTYPE, filters=filters, fields=["name"], limit=250)
        if not rows:
            return total
        for row in rows:
            frappe.delete_doc(DOCTYPE, row.name, ignore_permissions=True, force=True)
            total += 1
