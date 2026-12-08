"""Pure source and real decoder checks for the shared Media contract."""
from __future__ import annotations

import io
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest import TestCase, skipUnless

from PIL import Image, features

from aos.services.media.content_validation import MediaContentValidationError, sniff_content_type, validate_magic_type
from aos.services.media.image_ingest import normalize_extended_image
from aos.services.media.media_capabilities import describe_media_purpose
from aos.services.media.media_formats import CLIENT_IMAGE_EXTENSIONS, CLIENT_IMAGE_TYPES, CLIENT_VIDEO_EXTENSIONS, CLIENT_VIDEO_TYPES
from aos.services.media.media_purposes import MEDIA_PURPOSES
from aos.services.media.video_container_probe import InvalidVideo
from aos.services.media.video_ingest import normalize_video_file

ROOT = Path(__file__).resolve().parents[4]
TOOLS = all(shutil.which(tool) for tool in ("ffmpeg", "ffprobe", "prlimit"))


class TestUnifiedFormats(TestCase):
    def test_all_ordinary_client_purposes_inherit_formats(self):
        for policy in MEDIA_PURPOSES.values():
            if not policy.client_upload_allowed:
                continue
            if policy.media_kind == "image":
                self.assertEqual(policy.allowed_extensions, CLIENT_IMAGE_EXTENSIONS)
                self.assertEqual(policy.allowed_content_types, CLIENT_IMAGE_TYPES)
            elif policy.media_kind == "video":
                self.assertEqual(policy.allowed_extensions, CLIENT_VIDEO_EXTENSIONS)
                self.assertEqual(policy.allowed_content_types, CLIENT_VIDEO_TYPES)
        chat = MEDIA_PURPOSES["chat_attachment"]
        self.assertTrue(CLIENT_IMAGE_EXTENSIONS | CLIENT_VIDEO_EXTENSIONS <= chat.allowed_extensions)
        self.assertTrue(CLIENT_IMAGE_TYPES | CLIENT_VIDEO_TYPES <= chat.allowed_content_types)
        self.assertTrue(chat.is_private)
        self.assertTrue(chat.normalize_video_on_confirm)
        self.assertTrue(MEDIA_PURPOSES["ad_video"].normalize_video_on_confirm)
        self.assertFalse(MEDIA_PURPOSES["short_video_raw"].normalize_video_on_confirm)
        self.assertTrue(MEDIA_PURPOSES["short_video_raw"].processing_required)
        self.assertEqual(MEDIA_PURPOSES["verification_document"].allowed_extensions,
                         frozenset({".jpg", ".jpeg", ".png", ".webp", ".pdf"}))
        self.assertEqual(MEDIA_PURPOSES["short_video_playback"].allowed_extensions, frozenset({".mp4"}))

    def test_projection_uses_policy_and_keeps_purpose_constraints(self):
        ads = describe_media_purpose(MEDIA_PURPOSES["ad_video"])
        shorts = describe_media_purpose(MEDIA_PURPOSES["short_video_raw"])
        self.assertEqual(ads["allowed_extensions"], shorts["allowed_extensions"])
        self.assertEqual(ads["mime_by_extension"], shorts["mime_by_extension"])
        self.assertEqual(ads["video_processing_mode"], "normalize_on_confirm")
        self.assertEqual(shorts["video_processing_mode"], "feature_async")
        self.assertFalse(ads["duration_required"])
        self.assertTrue(shorts["duration_required"])
        self.assertEqual(ads["max_duration_seconds"], 300)
        self.assertEqual(shorts["max_duration_seconds"], 600)
        self.assertIsNone(ads["multipart_required_above_bytes"])
        self.assertEqual(shorts["multipart_required_above_bytes"], 16 * 1024 * 1024)
        self.assertNotIn(".heic", describe_media_purpose(MEDIA_PURPOSES["verification_document"])["mime_by_extension"])

    def test_category_capabilities_expose_authoritative_image_policy(self):
        policy = MEDIA_PURPOSES["category_icon"]
        capabilities = describe_media_purpose(policy)
        self.assertEqual(capabilities["purpose"], "category_icon")
        self.assertEqual(capabilities["max_size_bytes"], policy.max_size_bytes)
        self.assertEqual(set(capabilities["allowed_extensions"]), CLIENT_IMAGE_EXTENSIONS)
        self.assertEqual(set(capabilities["mime_by_extension"]), CLIENT_IMAGE_EXTENSIONS)
        self.assertEqual(set(capabilities["mime_by_extension"].values()), CLIENT_IMAGE_TYPES)
        self.assertEqual(capabilities["mime_by_extension"][".heic"], "image/heic")
        self.assertNotIn(".mp4", capabilities["mime_by_extension"])

    def test_companion_contract_cannot_drift(self):
        subprocess.run([sys.executable, str(ROOT / "scripts/sync_media_formats.py"), "--check"], check=True)

    def test_icon_and_jpeg2000_normalize(self):
        cases = [("ICO", "image/vnd.microsoft.icon", {})]
        if features.check("jpg_2000"):
            cases += [("JPEG2000", "image/jp2", {}), ("JPEG2000", "image/jp2", {"no_jp2": True})]
        for fmt, mime, options in cases:
            with self.subTest(fmt=fmt, options=options):
                buffer = io.BytesIO()
                Image.new("RGB", (128, 128), "blue").save(buffer, format=fmt, **options)
                data = buffer.getvalue()
                self.assertEqual(sniff_content_type(data), mime)
                normalized, width, height = normalize_extended_image(data, content_type=mime, max_size_bytes=1024 * 1024)
                self.assertEqual((width, height), (128, 128))
                self.assertEqual(sniff_content_type(normalized), "image/webp")

    @skipUnless(TOOLS, "ffmpeg and ffprobe required")
    def test_real_video_sources_normalize_to_mp4(self):
        cases = [
            ("mp4", "libx264", "video/mp4"), ("mov", "prores", "video/quicktime"),
            ("mkv", "mpeg4", "video/x-matroska"), ("avi", "mpeg4", "video/x-msvideo"),
            ("3gp", "mpeg4", "video/3gpp"), ("3g2", "mpeg4", "video/3gpp2"),
            ("wmv", "wmv2", "video/x-ms-wmv"), ("mpg", "mpeg2video", "video/mpeg"),
            ("ts", "mpeg2video", "video/mp2t"), ("flv", "flv", "video/x-flv"),
        ]
        with tempfile.TemporaryDirectory() as directory:
            for extension, codec, mime in cases:
                with self.subTest(extension=extension, codec=codec):
                    source = Path(directory) / f"source.{extension}"
                    destination = Path(directory) / f"output-{extension}.mp4"
                    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i",
                                    "color=blue:s=176x144:r=25:d=1.2", "-c:v", codec, "-threads", "1",
                                    str(source)], check=True, timeout=30)
                    self.assertEqual(sniff_content_type(source.read_bytes()), mime)
                    result = normalize_video_file(source, destination, max_size_bytes=10 * 1024 * 1024,
                                                  max_duration_seconds=300)
                    self.assertEqual(result["codec"], "h264")
                    self.assertEqual(sniff_content_type(destination.read_bytes()), "video/mp4")
                    self.assertGreater(result["duration"], 0)

    @skipUnless(TOOLS, "ffmpeg and ffprobe required")
    def test_audio_only_and_spoofed_video_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "audio.mp4"
            destination = Path(directory) / "out.mp4"
            subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i",
                            "sine=frequency=440:duration=1", "-c:a", "aac", str(source)], check=True, timeout=30)
            with self.assertRaises(InvalidVideo):
                normalize_video_file(source, destination, max_size_bytes=10 * 1024 * 1024, max_duration_seconds=300)
            self.assertFalse(destination.exists())
        with self.assertRaises(MediaContentValidationError):
            validate_magic_type(head=b"MZ" + b"\0" * 256, claimed_content_type="video/x-ms-wmv",
                                allowed_content_types=CLIENT_VIDEO_TYPES)
