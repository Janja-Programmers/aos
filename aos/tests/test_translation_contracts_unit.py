"""Pure contract tests; use Frappe bench integration suite for access controls."""
from __future__ import annotations

import pytest
from aos.services.translation.contracts import (
    AuthorizedContent, ContentRef, TranslationError, cache_identity, canonical_text,
)


def test_cache_key_scopes_field_version_languages_and_model():
    a = AuthorizedContent(ContentRef("ad", "AD-123", "description"), "Hello")
    key = cache_identity(a, src="en", target="sw", build="m2m100-r1")
    assert len(key) == 64
    assert key == cache_identity(a, src="en", target="sw", build="m2m100-r1")
    assert key != cache_identity(a, src="en", target="fr", build="m2m100-r1")
    assert key != cache_identity(a, src="en", target="sw", build="m2m100-r2")
    assert key != cache_identity(AuthorizedContent(a.ref, "Hello again"), src="en", target="sw", build="m2m100-r1")
    assert key != cache_identity(AuthorizedContent(ContentRef("ad", "AD-123", "title"), "Hello"),
                                 src="en", target="sw", build="m2m100-r1")


def test_text_limits_and_invalid_references():
    assert canonical_text("  Hello  ") == "Hello"
    assert canonical_text("e\u0301") == "é"
    with pytest.raises(TranslationError):
        canonical_text(" ")
    with pytest.raises(TranslationError):
        canonical_text("x" * 5001)
    with pytest.raises(TranslationError):
        ContentRef("chat_message", "../../../etc", "content")
