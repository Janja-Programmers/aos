"""Static synthetic fixtures exercise real recorder containers without device data."""
from __future__ import annotations

import io
import os
import shutil
from pathlib import Path
from unittest import TestCase, skipUnless
from unittest.mock import patch

from PIL import Image

from aos.services.media.content_validation import (
    MediaContentValidationError, normalize_filename, sniff_content_type, validate_magic_type,
)
from aos.services.media.image_ingest import normalize_extended_image
from aos.services.media.ingest_capacity import format_ingest_slot
from aos.services.media.media_purposes import MEDIA_PURPOSES
from aos.services.media.video_container_probe import InvalidVideo, ProbeUnavailable, probe_video_file

FIXTURES = Path(__file__).parent / "fixtures"
TOOLS = bool(shutil.which("ffprobe") and shutil.which("prlimit"))
HEIF_TOOLS = bool(shutil.which("heif-convert") and shutil.which("heif-info") and shutil.which("prlimit"))


class TestRecorderIngest(TestCase):
    def test_long_phone_filename_retains_extension(self):
        value = normalize_filename("Recording " + "x" * 180 + ".mov")
        self.assertLessEqual(len(value), 140)
        self.assertTrue(value.endswith(".mov"))

    @skipUnless(TOOLS, "ffprobe and prlimit required")
    def test_live_webm_and_fragmented_mp4_probe(self):
        for filename, mime in (("recorder_live_vp9.webm", "video/webm"),
                               ("recorder_fragmented.mp4", "video/mp4")):
            with self.subTest(filename=filename):
                path = FIXTURES / filename
                self.assertEqual(sniff_content_type(path.read_bytes()), mime)
                result = probe_video_file(path, max_duration=600)
                self.assertAlmostEqual(result["duration"], 1.2, delta=0.08)
                self.assertEqual((result["width"], result["height"]), (160, 120))
                with self.assertRaises(InvalidVideo):
                    probe_video_file(path, max_duration=0.5)

    def test_static_raster_formats_normalize_to_webp(self):
        for fmt, mime in (("BMP", "image/bmp"), ("TIFF", "image/tiff"),
                          ("GIF", "image/gif"), ("AVIF", "image/avif")):
            with self.subTest(format=fmt):
                data = io.BytesIO()
                Image.new("RGB", (128, 96), "blue").save(data, format=fmt)
                self.assertEqual(sniff_content_type(data.getvalue()), mime)
                out, width, height = normalize_extended_image(data.getvalue(), content_type=mime,
                                                               max_size_bytes=1024 * 1024)
                self.assertEqual(sniff_content_type(out), "image/webp")
                self.assertEqual((width, height), (128, 96))

    @skipUnless(HEIF_TOOLS, "libheif tools and prlimit required")
    def test_hevc_still_heic_normalizes(self):
        payload = (FIXTURES / "valid_128x96.heic").read_bytes()
        self.assertEqual(sniff_content_type(payload), "image/heic")
        output, width, height = normalize_extended_image(payload, content_type="image/heic",
                                                          max_size_bytes=1024 * 1024)
        self.assertEqual(sniff_content_type(output), "image/webp")
        self.assertEqual((width, height), (128, 96))

    @skipUnless(TOOLS and HEIF_TOOLS, "system media tools required")
    def test_system_media_tools_do_not_depend_on_process_path(self):
        with patch.dict(os.environ, {"PATH": ""}):
            video = probe_video_file(FIXTURES / "recorder_live_vp9.webm", max_duration=600)
            self.assertGreater(video["duration"], 0)
            payload = (FIXTURES / "valid_128x96.heic").read_bytes()
            output, width, height = normalize_extended_image(
                payload, content_type="image/heic", max_size_bytes=1024 * 1024,
            )
            self.assertEqual((width, height), (128, 96))
            self.assertEqual(sniff_content_type(output), "image/webp")

    def test_animated_gif_and_mislabeled_payload_rejected(self):
        image = io.BytesIO()
        Image.new("RGB", (128, 96), "red").save(image, format="GIF", save_all=True,
                                                append_images=[Image.new("RGB", (128, 96), "blue")], duration=100)
        with self.assertRaises(MediaContentValidationError):
            normalize_extended_image(image.getvalue(), content_type="image/gif", max_size_bytes=1024 * 1024)
        with self.assertRaises(MediaContentValidationError):
            validate_magic_type(head=b"MZ" + b"\0" * 100, claimed_content_type="video/webm",
                                allowed_content_types=MEDIA_PURPOSES["short_video_raw"].allowed_content_types)
        with self.assertRaises(MediaContentValidationError):
            validate_magic_type(head=(FIXTURES / "valid_128x96.heic").read_bytes(), claimed_content_type="video/mp4",
                                allowed_content_types=MEDIA_PURPOSES["short_video_raw"].allowed_content_types)

    def test_evidence_and_internal_output_policies_are_not_widened(self):
        self.assertNotIn("image/heic", MEDIA_PURPOSES["verification_document"].allowed_content_types)
        self.assertNotIn("image/heic", MEDIA_PURPOSES["short_poster"].allowed_content_types)
        self.assertIn("image/heic", MEDIA_PURPOSES["short_photo"].allowed_content_types)
        self.assertIn("video/webm", MEDIA_PURPOSES["ad_video"].allowed_content_types)
        self.assertIn("video/webm", MEDIA_PURPOSES["chat_attachment"].allowed_content_types)

    def test_expensive_ingest_slots_release_and_fail_closed_when_busy(self):
        with format_ingest_slot(), format_ingest_slot():
            with self.assertRaises(ProbeUnavailable), format_ingest_slot():
                self.fail("Unexpected third verification slot")
        with format_ingest_slot():
            pass
