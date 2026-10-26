"""Transactional per-playback checkpoint for exactly-once watch credit."""
from __future__ import annotations

import frappe
from frappe.model.document import Document


class AOSShortPlayback(Document):
    def validate(self):
        if not self.playback_key or not self.short or not self.playback_id:
            frappe.throw("Playback must have an identity and Short")
        if int(self.credited_watch_ms or 0) < 0:
            frappe.throw("Credited watch time cannot be negative")
