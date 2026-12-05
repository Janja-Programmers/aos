"""Signed attachment delivery and cache verification (no real storage access)."""
from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import MagicMock, patch

from aos.services.media import media_service as media
from aos.services.storage.base import (
    ObjectStat,
    StorageConfigurationError,
    StorageNotFoundError,
    StorageUnavailableError,
    StorageValidationError,
    attachment_response_headers,
)
from aos.services.storage.minio_storage import MinioStorage
from aos.services.storage.s3_compatible import S3CompatibleStorage


class TestShortDownloadDelivery(TestCase):
    def setUp(self):
        self.short_id = "SHR-ABCDEFGHIJKLMNOPQRST"
        self.owner = "creator@example.test"
        self.short = SimpleNamespace(name=self.short_id, owner=self.owner, download_media="MEDIA-test", playback_media="MEDIA-playback")
        self.key = f"shorts/downloads/{self.short_id}/brand-v2/version/AOS.mp4"
        self.doc = SimpleNamespace(
            purpose="short_download", visibility="Private", owner_user=self.owner,
            attached_doctype="AOS Short", attached_name=self.short_id, status="Attached",
            bucket="aos-private", object_key=self.key, size_bytes=2048,
            content_type="video/mp4", etag="etag", derived_from_media=self.short.playback_media,
        )
        self.storage = MagicMock()
        self.storage.stat_object.return_value = ObjectStat(self.doc.bucket, self.key, 2048, '"etag"', "video/mp4")
        self.storage.presigned_get_url.return_value = "https://media.example.test/signed"
        self.service = media.MediaService(storage=self.storage)
        patches = (
            patch.object(media.frappe.db, "exists", return_value=True),
            patch.object(media.frappe, "get_doc", return_value=self.short),
            patch("aos.services.shorts.policy.can_download", return_value=True),
            patch.object(self.service, "get_media_doc", return_value=self.doc),
            patch.object(self.service, "_normalize_download_expiry", return_value=60),
        )
        for replacement in patches:
            replacement.start()
            self.addCleanup(replacement.stop)

    def sign(self):
        return self.service.get_authorized_short_download_url(short_id=self.short_id, user=self.owner, expiry_minutes=60)

    def test_cached_mp4_verified_then_signed_as_attachment(self):
        self.assertEqual(self.sign(), "https://media.example.test/signed")
        self.storage.stat_object.assert_called_once_with(self.doc.bucket, self.key)
        self.storage.presigned_get_url.assert_called_once_with(self.doc.bucket, self.key, expiry_minutes=10, attachment_filename=f"AOS-{self.short_id}.mp4")

    def test_missing_cached_object_is_regenerable(self):
        self.storage.stat_object.side_effect = StorageNotFoundError("missing")
        with self.assertRaises(media.DownloadRenditionUnavailable):
            self.sign()
        self.storage.presigned_get_url.assert_not_called()

    def test_storage_failure_is_not_missing(self):
        for exc in (StorageUnavailableError("timeout"), StorageConfigurationError("denied")):
            with self.subTest(error=type(exc).__name__):
                self.storage.stat_object.side_effect = exc
                with self.assertRaises(media.MediaStorageError):
                    self.sign()
        self.storage.presigned_get_url.assert_not_called()

    def test_mismatched_object_size_type_or_etag_is_not_signed(self):
        for size, etag, kind in ((0, "etag", "video/mp4"), (2049, "etag", "video/mp4"), (2048, "changed", "video/mp4"), (2048, "etag", "image/png")):
            with self.subTest(size=size, etag=etag, kind=kind):
                self.storage.stat_object.return_value = ObjectStat(self.doc.bucket, self.key, size, etag, kind)
                with self.assertRaises(media.DownloadRenditionUnavailable):
                    self.sign()
        self.storage.presigned_get_url.assert_not_called()

    def test_old_version_or_replaced_source_regenerates_without_storage_access(self):
        self.doc.object_key = self.key.replace("brand-v2", "brand-v1")
        with self.assertRaises(media.DownloadRenditionUnavailable):
            self.sign()
        self.doc.object_key = self.key
        self.doc.derived_from_media = "MEDIA-old"
        with self.assertRaises(media.DownloadRenditionUnavailable):
            self.sign()
        self.storage.stat_object.assert_not_called()

    def test_wrong_attachment_or_owner_is_never_signed_or_regenerated(self):
        self.doc.attached_name = "SHR-OTHER"
        with self.assertRaises(media.MediaPermissionError):
            self.sign()
        self.doc.attached_name = self.short_id
        self.doc.owner_user = "other@example.test"
        with self.assertRaises(media.MediaPermissionError):
            self.sign()
        self.storage.stat_object.assert_not_called()

    def test_owned_detached_terminal_rendition_can_be_replaced(self):
        self.doc.status = "Replaced"
        self.doc.attached_doctype = self.doc.attached_name = ""
        with self.assertRaises(media.DownloadRenditionUnavailable):
            self.sign()
        self.storage.stat_object.assert_not_called()

    def test_guest_and_denied_viewer_cannot_trigger_storage(self):
        with self.assertRaises(media.MediaPermissionError):
            self.service.get_authorized_short_download_url(short_id=self.short_id, user="Guest")
        with patch("aos.services.shorts.policy.can_download", return_value=False):
            with self.assertRaises(media.MediaPermissionError):
                self.sign()
        self.storage.stat_object.assert_not_called()


class TestStorageAttachmentSignature(TestCase):
    def test_both_adapters_pass_disposition_to_sdk_before_signing(self):
        for adapter_type in (S3CompatibleStorage, MinioStorage):
            with self.subTest(adapter=adapter_type.__name__):
                adapter = object.__new__(adapter_type)
                adapter.presign_client = MagicMock()
                adapter.presign_client.presigned_get_object.return_value = "https://media.example.test/signed"
                self.assertEqual(adapter.presigned_get_url("private", "video.mp4", expiry_minutes=10, attachment_filename="AOS-SHR-ABCDEFGHIJKLMNOPQRST.mp4"), "https://media.example.test/signed")
                adapter.presign_client.presigned_get_object.assert_called_once_with(
                    bucket_name="private", object_name="video.mp4", expires=timedelta(minutes=10),
                    response_headers={"response-content-disposition": 'attachment; filename="AOS-SHR-ABCDEFGHIJKLMNOPQRST.mp4"'},
                )
                adapter.presign_client.reset_mock()
                adapter.presigned_get_url("private", "video.mp4", expiry_minutes=10)
                adapter.presign_client.presigned_get_object.assert_called_once_with(bucket_name="private", object_name="video.mp4", expires=timedelta(minutes=10))

    def test_disposition_rejects_header_injection_and_unsafe_names(self):
        for filename in ('evil\r\nX-Injected: yes.mp4', '../file.mp4', '"name".mp4', 'name.jpg', 'é.mp4', 'a' * 101 + '.mp4'):
            with self.subTest(filename=filename), self.assertRaises(StorageValidationError):
                attachment_response_headers(filename)
