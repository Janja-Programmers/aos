"""Create cache identity and operational indexes after DocType synchronization."""
from __future__ import annotations
from aos.patches.v1_0.install_chat_indexes import _ensure_index

def execute():
    _ensure_index("AOS Content Translation", "uniq_translation_key", ("cache_key",), unique=True)
    _ensure_index("AOS Content Translation", "idx_translation_content", ("content_type", "content_id", "field_key"), unique=False)
    _ensure_index("AOS Content Translation", "idx_translation_status", ("status", "modified"), unique=False)
