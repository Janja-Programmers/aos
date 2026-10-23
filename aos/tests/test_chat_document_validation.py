"""Pure validation regressions for the Chat-specific document policy."""

import io
import unittest
import zipfile

from pypdf import PdfWriter

from aos.services.media.content_validation import (
    MediaContentValidationError,
    validate_chat_document_bytes,
)
from aos.services.media.media_purposes import (
    CHAT_DOCUMENT_TYPES,
    DOCUMENT_TYPES,
    get_media_purpose,
)


class TestChatDocumentValidation(unittest.TestCase):
    def test_verification_remains_pdf_only(self):
        self.assertEqual(DOCUMENT_TYPES, frozenset({"application/pdf"}))
        self.assertNotIn("text/plain", get_media_purpose("verification_document").allowed_content_types)
        self.assertIn("text/plain", get_media_purpose("chat_attachment").allowed_content_types)

    def test_text_accepts_utf8(self):
        self.assertEqual(validate_chat_document_bytes(data=b"hello\n", filename="a.txt", claimed_content_type="text/plain"), "text/plain")

    def test_non_utf8_text_rejected(self):
        with self.assertRaises(MediaContentValidationError):
            validate_chat_document_bytes(data=b"\xff\xfe", filename="a.txt", claimed_content_type="text/plain")

    def test_pdf_accepts_valid_document_and_rejects_wrong_content(self):
        writer = PdfWriter()
        writer.add_blank_page(width=200, height=200)
        output = io.BytesIO()
        writer.write(output)
        self.assertEqual(validate_chat_document_bytes(data=output.getvalue(), filename="a.pdf", claimed_content_type="application/pdf"), "application/pdf")
        with self.assertRaises(MediaContentValidationError):
            validate_chat_document_bytes(data=b"not pdf", filename="a.pdf", claimed_content_type="application/pdf")

    def test_fake_office_zip_rejected(self):
        stream = io.BytesIO()
        with zipfile.ZipFile(stream, "w") as z:
            z.writestr("fake", "data")
        with self.assertRaises(MediaContentValidationError):
            validate_chat_document_bytes(data=stream.getvalue(), filename="a.docx", claimed_content_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document")

    def test_valid_docx_package(self):
        stream = io.BytesIO()
        with zipfile.ZipFile(stream, "w") as z:
            z.writestr("[Content_Types].xml", "<Types />")
            z.writestr("word/document.xml", "<document />")
        value = validate_chat_document_bytes(data=stream.getvalue(), filename="a.docx", claimed_content_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document")
        self.assertIn(value, CHAT_DOCUMENT_TYPES)

    def test_extension_mime_mismatch(self):
        with self.assertRaises(MediaContentValidationError):
            validate_chat_document_bytes(data=b"hello", filename="a.csv", claimed_content_type="application/pdf")
