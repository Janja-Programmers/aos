"""Bounded background recovery and translation-cache retention."""
from __future__ import annotations

from datetime import timedelta
import frappe
from frappe.utils import now_datetime

from . import repository

def maintain_translation_cache():
    """Idempotent bounded sweep: stale jobs and old Live translations.

    A missing worker or provider is never converted to a successful result.
    Viewer-specific permissions are evaluated again at all public reads.
    """
    now = now_datetime()
    old = now - timedelta(minutes=10)
    live_cutoff = now - timedelta(days=7)
    failed_cutoff = now - timedelta(hours=2)
    # Retain valid public translations, garbage-collect ephemeral and failed cache.
    rows = frappe.db.sql("""SELECT name FROM `tabAOS Content Translation`
        WHERE (retention_class='LIVE_EPHEMERAL' AND creation < %s)
           OR (status='FAILED' AND modified < %s)
        ORDER BY creation ASC LIMIT 250""", (live_cutoff, failed_cutoff), as_dict=True)
    for row in rows:
        frappe.delete_doc(repository.DOCTYPE, row.name, ignore_permissions=True, force=True)
    # A lost-queue delivery becomes retriable FAILED, rather than PENDING forever.
    frappe.db.sql("""UPDATE `tabAOS Content Translation` SET status='FAILED',
        error_class='TRANSLATION_UNAVAILABLE' WHERE status='PENDING' AND creation < %s""", (old,))


def purge_orphan_translations():
    """Reconcile hard-deleted sources removed by SQL, which bypasses Frappe hooks.

    All SQL table/column names are static code-controlled identifiers. Values
    remain parameterized. Only 100 rows per domain are removed per invocation.
    """
    sources = (
        ("ad", "AOS Ad", "public_id"),
        ("review", "AOS Review", "public_id"),
        ("short", "AOS Short", "name"),
        ("short_comment", "AOS Short Comment", "name"),
        ("live_stream", "AOS Live Stream", "name"),
        ("live_message", "AOS Live Message", "name"),
        ("chat_message", "AOS Message", "name"),
        ("profile", "AOS Profile", "name"),
        ("ad_attribute_value", "AOS Ad Attribute Value", "name"),
    )
    for kind, doctype, id_column in sources:
        names = frappe.db.sql(
            f"""SELECT t.name FROM `tabAOS Content Translation` t
             LEFT JOIN `tab{doctype}` d ON d.`{id_column}` = t.content_id
             WHERE t.content_type = %s AND d.name IS NULL
             LIMIT 100""", (kind,), pluck=True)
        if names:
            frappe.db.sql("DELETE FROM `tabAOS Content Translation` WHERE name IN %s", (tuple(names),))
