"""Pure translation-contract tests runnable by the Frappe unittest collector."""
from __future__ import annotations

import unittest

from aos.services.translation.contracts import (
	AuthorizedContent,
	ContentRef,
	TranslationError,
	cache_identity,
	canonical_text,
	short_text_needs_source_confirmation,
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

	def test_short_chat_source_confirmation_fail_closed(self):
		# An apparently confident LID result is unreliable for these snippets.
		for text in ("Hi", "Sawa", "Habari", "Asante sana", "Hello world", "你好"):
			with self.subTest(text=text):
				content = AuthorizedContent(ContentRef("chat_message", "MSG-test", "content"), text)
				self.assertTrue(short_text_needs_source_confirmation(content))
		# Short comments share the explicit source-language recovery contract.
		comment = AuthorizedContent(ContentRef("short_comment", "COM-test", "comment"), "Habari")
		self.assertTrue(short_text_needs_source_confirmation(comment))
		# Messages with more context retain the original detector behavior.
		longer = AuthorizedContent(ContentRef("chat_message", "MSG-test", "content"), "Habari za asubuhi")
		self.assertFalse(short_text_needs_source_confirmation(longer))
		three_words = AuthorizedContent(ContentRef("short_comment", "COM-test", "comment"), "I love you")
		self.assertFalse(short_text_needs_source_confirmation(three_words))
		# Other domains must not lose automatic translation because their clients
		# currently have no explicit source-language override contract.
		for kind, field in (("ad", "title"), ("review", "comment"), ("short", "caption")):
			content = AuthorizedContent(ContentRef(kind, "TEST-123", field), "Habari")
			self.assertFalse(short_text_needs_source_confirmation(content))

	def test_manual_source_override_remains_cache_isolated(self):
		content = AuthorizedContent(ContentRef("chat_message", "MSG-test", "content"), "Habari")
		self.assertNotEqual(
			cache_identity(content, src="sw", target="en", build="model-v1"),
			cache_identity(content, src="en", target="en", build="model-v1"),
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
