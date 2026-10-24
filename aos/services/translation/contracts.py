"""Translation identities, immutable input contracts and typed failures."""
from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from dataclasses import dataclass

IDENTIFIER = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,139}$")
LANGUAGE = re.compile(r"^[A-Za-z]{2,3}(?:-[A-Za-z]{4})?(?:-[A-Za-z]{2})?$")
MAX_CHARS = 5000
PIPELINE_VERSION = "text-v1"


class TranslationError(Exception):
    def __init__(self, code: str, message: str = "Translation unavailable.", status: int = 422):
        self.code, self.message, self.status = code, message, status
        super().__init__(message)


@dataclass(frozen=True)
class ContentRef:
    kind: str
    content_id: str
    field: str

    def __post_init__(self):
        if not IDENTIFIER.fullmatch(self.content_id):
            raise TranslationError("TRANSLATION_INVALID_REQUEST", "Invalid content identifier.")


@dataclass(frozen=True)
class AuthorizedContent:
    ref: ContentRef
    text: str
    retention: str = "PUBLIC_DURABLE"

    @property
    def source_hash(self) -> str:
        return hashlib.sha256(self.text.encode("utf-8")).hexdigest()


def canonical_text(value: str) -> str:
    text = unicodedata.normalize("NFC", str(value or "")).strip()
    if not text or "\x00" in text or any(ord(c) < 32 and c not in "\n\r\t" for c in text):
        raise TranslationError("TRANSLATION_INVALID_REQUEST", "Content cannot be translated.")
    if len(text) > MAX_CHARS:
        raise TranslationError("TRANSLATION_CONTENT_TOO_LONG", "Text exceeds the translation limit.")
    return text


def short_text_needs_source_confirmation(source: AuthorizedContent) -> bool:
    """Require a human source choice for ambiguous Chat/Short-comment snippets.

    A confident LID label is not reliable evidence for very short, low-context
    user text. Other content kinds retain their established auto-detection
    policy because clients cannot supply a source-language override there.
    """
    if source.ref.kind not in {"chat_message", "short_comment"}:
        return False
    text = source.text.strip()
    return bool(text and len(text) <= 16 and len(text.split()) <= 2)


def cache_identity(source: AuthorizedContent, *, src: str, target: str, build: str) -> str:
    identity = (PIPELINE_VERSION, source.ref.kind, source.ref.content_id, source.ref.field,
                source.source_hash, src, target, build)
    return hashlib.sha256(json.dumps(identity, separators=(",", ":"), ensure_ascii=False).encode()).hexdigest()
