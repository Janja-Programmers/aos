from __future__ import annotations

import hashlib
import io
from pathlib import Path
from unittest import TestCase

from PIL import Image
from pypdf import PdfReader, PdfWriter
from pypdf.generic import ArrayObject, DecodedStreamObject, DictionaryObject, NameObject, TextStringObject

from aos.services.media.content_validation import (
	MediaContentValidationError,
	validate_chat_document_bytes,
	validate_pdf_active_content,
	_pdf_name,
	extract_iso_bmff_duration_seconds,
	normalize_checksum,
	normalize_filename,
	sha256_chunks,
	sniff_content_type,
	validate_filename_extension,
	validate_image_bytes,
	validate_magic_type,
	sanitize_public_image_bytes,
)

PNG_64 = (Path(__file__).parent / "fixtures" / "valid_64x64.png").read_bytes()



def _box(box_type: bytes, payload: bytes) -> bytes:
	return (8 + len(payload)).to_bytes(4, "big") + box_type + payload


def _movie_bytes(*, duration_units: int = 12500, timescale: int = 1000, version: int = 0) -> bytes:
	ftyp = _box(b"ftyp", b"isom" + b"\x00" * 12)
	if version == 0:
		mvhd_payload = (
			b"\x00\x00\x00\x00"
			+ b"\x00" * 8
			+ int(timescale).to_bytes(4, "big")
			+ int(duration_units).to_bytes(4, "big")
			+ b"\x00" * 12
		)
	else:
		mvhd_payload = (
			b"\x01\x00\x00\x00"
			+ b"\x00" * 16
			+ int(timescale).to_bytes(4, "big")
			+ int(duration_units).to_bytes(8, "big")
			+ b"\x00" * 12
		)
	return ftyp + _box(b"moov", _box(b"mvhd", mvhd_payload))


def _pdf_bytes(*, page_content: bytes = b"BT (Normal /AA /JS /OpenAction text) Tj ET", action: str | None = None) -> bytes:
    writer = PdfWriter()
    page = writer.add_blank_page(width=600, height=800)
    stream = DecodedStreamObject()
    stream.set_data(page_content)
    page[NameObject("/Contents")] = writer._add_object(stream)
    writer.add_metadata({"/Title": "Harmless literal /AA and /JS in metadata"})
    if action == "js":
        action_obj = DictionaryObject({
            NameObject("/S"): NameObject("/JavaScript"),
            NameObject("/JS"): TextStringObject("app.alert('unsafe')"),
        })
        writer._root_object[NameObject("/OpenAction")] = writer._add_object(action_obj)
    elif action == "uri":
        writer._root_object[NameObject("/OpenAction")] = DictionaryObject({
            NameObject("/S"): NameObject("/URI"), NameObject("/URI"): TextStringObject("https://example.test")
        })
    elif action == "aa":
        page[NameObject("/AA")] = DictionaryObject({})
    elif action == "embedded":
        writer._root_object[NameObject("/Names")] = DictionaryObject({
            NameObject("/EmbeddedFiles"): DictionaryObject({})
        })
    elif action == "goto":
        writer._root_object[NameObject("/OpenAction")] = ArrayObject([
            page.indirect_reference, NameObject("/Fit"),
        ])
    output = io.BytesIO()
    writer.write(output)
    return output.getvalue()


class TestMediaContentValidation(TestCase):
	def test_normalize_filename_nfkc_and_sanitizes_display_metadata(self):
		self.assertEqual(normalize_filename("  café photo (1).PNG  "), "café photo (1).PNG")
		self.assertEqual(normalize_filename("Ｆｏｏ.png"), "Foo.png")  # noqa: RUF001

	def test_rejects_path_traversal_null_and_hidden_filenames(self):
		filenames = [
			"../avatar.jpg",
			"folder/avatar.jpg",
			"folder\\avatar.jpg",
			"bad\x00.jpg",
			".hidden.jpg",
		]
		for filename in filenames:
			with self.subTest(filename=filename):
				with self.assertRaises(MediaContentValidationError) as context:
					normalize_filename(filename)
				self.assertEqual(context.exception.code, "INVALID_FILENAME")

	def test_rejects_dangerous_double_extensions(self):
		for filename in ["invoice.pdf.exe", "photo.php.jpg", "avatar.jpg.js"]:
			with self.subTest(filename=filename):
				with self.assertRaises(MediaContentValidationError):
					normalize_filename(filename)

	def test_extension_allowlist_is_exact(self):
		self.assertEqual(
			validate_filename_extension("avatar.JPEG", frozenset({".jpg", ".jpeg"})),
			".jpeg",
		)
		with self.assertRaises(MediaContentValidationError) as context:
			validate_filename_extension("avatar.gif", frozenset({".jpg", ".jpeg"}))
		self.assertEqual(context.exception.code, "UNSUPPORTED_MEDIA_TYPE")

	def test_magic_validation_accepts_real_png_and_rejects_spoofing(self):
		self.assertEqual(sniff_content_type(PNG_64), "image/png")
		self.assertEqual(
			validate_magic_type(
				head=PNG_64,
				claimed_content_type="image/png",
				allowed_content_types=frozenset({"image/png"}),
			),
			"image/png",
		)
		with self.assertRaises(MediaContentValidationError) as context:
			validate_magic_type(
				head=PNG_64,
				claimed_content_type="image/jpeg",
				allowed_content_types=frozenset({"image/jpeg", "image/png"}),
			)
		self.assertEqual(context.exception.code, "INVALID_FILE")

	def test_magic_validation_rejects_executable_and_unknown_content(self):
		with self.assertRaises(MediaContentValidationError):
			validate_magic_type(
				head=b"MZ" + b"\x00" * 100,
				claimed_content_type="image/jpeg",
				allowed_content_types=frozenset({"image/jpeg"}),
			)
		with self.assertRaises(MediaContentValidationError):
			validate_magic_type(
				head=b"not media",
				claimed_content_type="image/jpeg",
				allowed_content_types=frozenset({"image/jpeg"}),
			)

	def test_real_image_metadata_is_verified(self):
		self.assertEqual(
			validate_image_bytes(PNG_64, expected_content_type="image/png"),
			(64, 64),
		)
		with self.assertRaises(MediaContentValidationError):
			validate_image_bytes(
				b"\x89PNG\r\n\x1a\nmalformed",
				expected_content_type="image/png",
			)
		with self.assertRaises(MediaContentValidationError):
			validate_image_bytes(
				PNG_64,
				expected_content_type="image/png",
				min_width=65,
			)

	def test_pdf_stream_rejects_actual_javascript_actions_across_chunk_boundaries(self):
		pdf = _pdf_bytes(action="js")
		index = pdf.index(b"/JavaScript")
		chunks = [pdf[:index+5], pdf[index+5:index+30], pdf[index+30:]]
		with self.assertRaises(MediaContentValidationError) as context:
			sha256_chunks(chunks, content_type="application/pdf")
		self.assertEqual(context.exception.code, "INVALID_FILE")

	def test_pdf_stream_hashes_valid_safe_pdf_with_literal_action_strings(self):
		pdf = _pdf_bytes(page_content=b"BT (Harmless text /AA /JS /Launch /OpenAction) Tj ET")
		checksum, size = sha256_chunks(
			[pdf[:11], pdf[11:291], pdf[291:]], content_type="application/pdf"
		)
		self.assertEqual(checksum, hashlib.sha256(pdf).hexdigest())
		self.assertEqual(size, len(pdf))
		self.assertEqual(len(PdfReader(io.BytesIO(pdf)).pages), 1)

	def test_pdf_name_escape_cannot_hide_action_keys(self):
		self.assertEqual(_pdf_name("/J#53"), "/JS")
		self.assertEqual(_pdf_name("/Open#41ction"), "/OpenAction")
		self.assertEqual(_pdf_name("/Java#53cript"), "/JavaScript")

	def test_pdf_safe_page_navigation_action_is_allowed(self):
		pdf = _pdf_bytes(action="goto")
		validate_pdf_active_content(pdf)

	def test_pdf_rejects_active_additional_actions_and_embedded_files(self):
		for kind in ("aa", "embedded", "js"):
			with self.subTest(kind=kind):
				pdf = _pdf_bytes(action=kind)
				with self.assertRaises(MediaContentValidationError) as context:
					validate_pdf_active_content(pdf)
				self.assertEqual(context.exception.code, "INVALID_FILE")

	def test_chat_pdf_document_bytes_inspected_structurally(self):
		pdf = _pdf_bytes()
		self.assertEqual(
			validate_chat_document_bytes(
				data=pdf, filename="a.pdf", claimed_content_type="application/pdf"
			),
			"application/pdf",
		)
		with self.assertRaises(MediaContentValidationError):
			validate_chat_document_bytes(
				data=_pdf_bytes(action="js"), filename="a.pdf", claimed_content_type="application/pdf"
			)

	def test_unreadable_pdf_rejected_instead_of_bypassing_scan(self):
		with self.assertRaises(MediaContentValidationError) as context:
			sha256_chunks([b"%PDF-1.4\n1 0 obj << /Type /Catalog >>\nendobj\n%%EOF"], content_type="application/pdf")
		self.assertEqual(context.exception.code, "INVALID_FILE")

	def test_checksum_normalization_accepts_only_sha256(self):
		digest = "a" * 64
		self.assertEqual(normalize_checksum(f"sha256:{digest}"), digest)
		with self.assertRaises(MediaContentValidationError) as context:
			normalize_checksum("deadbeef")
		self.assertEqual(context.exception.code, "INVALID_CHECKSUM")

	def test_public_image_sanitization_strips_exif_metadata(self):
		image = Image.new("RGB", (32, 24), (120, 80, 40))
		exif = Image.Exif()
		exif[274] = 1
		exif[315] = "sensitive-camera-owner"
		output = io.BytesIO()
		image.save(output, format="JPEG", quality=95, exif=exif)
		source = output.getvalue()

		with Image.open(io.BytesIO(source)) as original:
			self.assertEqual(original.getexif().get(315), "sensitive-camera-owner")

		sanitized, width, height = sanitize_public_image_bytes(
			source, expected_content_type="image/jpeg"
		)
		self.assertEqual((width, height), (32, 24))
		self.assertNotEqual(sanitized, source)
		with Image.open(io.BytesIO(sanitized)) as result:
			self.assertFalse(result.getexif())
			self.assertEqual(result.size, (32, 24))

	def test_image_pixel_limit_is_enforced_as_a_hard_failure(self):
		import aos.services.media.content_validation as validation

		output = io.BytesIO()
		Image.new("RGB", (20, 20), (0, 0, 0)).save(output, format="PNG")
		previous = validation.MAX_IMAGE_PIXELS
		validation.MAX_IMAGE_PIXELS = 100
		try:
			with self.assertRaises(MediaContentValidationError):
				validate_image_bytes(output.getvalue(), expected_content_type="image/png")
		finally:
			validation.MAX_IMAGE_PIXELS = previous

	def test_iso_bmff_duration_is_read_from_authoritative_container_metadata(self):
		payload = _movie_bytes(duration_units=12500, timescale=1000)
		duration = extract_iso_bmff_duration_seconds(
			read_range=lambda offset, length: payload[offset : offset + length],
			size_bytes=len(payload),
			max_duration_seconds=20,
		)
		self.assertAlmostEqual(duration, 12.5)

	def test_iso_bmff_duration_supports_version_one_movie_header(self):
		payload = _movie_bytes(duration_units=90_000, timescale=30_000, version=1)
		duration = extract_iso_bmff_duration_seconds(
			read_range=lambda offset, length: payload[offset : offset + length],
			size_bytes=len(payload),
			max_duration_seconds=10,
		)
		self.assertAlmostEqual(duration, 3.0)

	def test_iso_bmff_duration_rejects_oversized_or_missing_metadata(self):
		payload = _movie_bytes(duration_units=601_000, timescale=1000)
		with self.assertRaises(MediaContentValidationError) as context:
			extract_iso_bmff_duration_seconds(
				read_range=lambda offset, length: payload[offset : offset + length],
				size_bytes=len(payload),
				max_duration_seconds=600,
			)
		self.assertEqual(context.exception.code, "DURATION_EXCEEDED")

		invalid = _box(b"ftyp", b"isom" + b"\x00" * 12)
		with self.assertRaises(MediaContentValidationError):
			extract_iso_bmff_duration_seconds(
				read_range=lambda offset, length: invalid[offset : offset + length],
				size_bytes=len(invalid),
			)
