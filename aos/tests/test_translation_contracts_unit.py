"""Pure translation-contract tests runnable by the Frappe unittest collector."""
from __future__ import annotations

import unittest

from aos.services.translation.contracts import (
	AuthorizedContent,
	ContentRef,
	TranslationError,
	cache_identity,
	canonical_text,
)


class TestTranslationContracts(unittest.TestCase):
	def test_cache_key_scopes_field_version_languages_and_model(self):
		item = AuthorizedContent(ContentRef("ad", "AD-123", "description"), "Hello")
		key = cache_identity(item, src="en", target="sw", build="m2m100-r1")
		self.assertEqual(len(key), 64)
		self.assertEqual(key, cache_identity(item, src="en", target="sw", build="m2m100-r1"))
		self.assertNotEqual(key, cache_identity(item, src="en", target="fr", build="m2m100-r1"))
		self.assertNotEqual(key, cache_identity(item, src="en", target="sw", build="m2m100-r2"))
		self.assertNotEqual(
			key,
			cache_identity(AuthorizedContent(item.ref, "Hello again"), src="en", target="sw", build="m2m100-r1"),
		)
		self.assertNotEqual(
			key,
			cache_identity(
				AuthorizedContent(ContentRef("ad", "AD-123", "title"), "Hello"),
				src="en", target="sw", build="m2m100-r1",
			),
		)

	def test_text_limits_and_invalid_references(self):
		self.assertEqual(canonical_text("  Hello  "), "Hello")
		self.assertEqual(canonical_text("e\u0301"), "é")
		with self.assertRaises(TranslationError):
			canonical_text(" ")
		with self.assertRaises(TranslationError):
			canonical_text("x" * 5001)
		with self.assertRaises(TranslationError):
			ContentRef("chat_message", "../../../etc", "content")
