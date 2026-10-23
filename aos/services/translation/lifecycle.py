"""Translation lifecycle hooks (source DocTypes retain original data and policy)."""
from __future__ import annotations

from . import repository

KINDS = {
    "AOS Ad": ("ad", "public_id"),
    "AOS Review": ("review", "public_id"),
    "AOS Short": ("short", "name"),
    "AOS Short Comment": ("short_comment", "name"),
    "AOS Live Stream": ("live_stream", "name"),
    "AOS Live Message": ("live_message", "name"),
    "AOS Message": ("chat_message", "name"),
    "AOS Profile": ("profile", "name"),
    "AOS Ad Attribute Value": ("ad_attribute_value", "name"),
}

def purge_on_trash(doc, method=None):
    mapping = KINDS.get(doc.doctype)
    if mapping is None:
        return
    kind, field = mapping
    identifier = str(doc.get(field) or "").strip()
    if identifier:
        repository.purge(kind, identifier)

def purge_profile_bio_on_update(doc, method=None):
    """No stale biography survives an edit/anonymization save."""
    previous = doc.get_doc_before_save()
    if previous is not None and previous.bio != doc.bio:
        repository.purge("profile", doc.name, field="bio")
