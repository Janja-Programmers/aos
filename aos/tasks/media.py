"""Bounded, retry-safe cleanup for AOS Media Object lifecycle records."""

from __future__ import annotations

import frappe

from aos.services.media.media_service import MediaService
from aos.services.storage.base import StorageNotFoundError
from aos.services.media.background_processing import MediaProcessingService
from aos.utils.aos_config import get_env_int


def finalize_media_deletion(media_id: str) -> str:
    """Finalize one committed Delete Pending row from the Media worker queue."""
    try:
        if not frappe.db.exists("DocType", "AOS Media Object"):
            return "missing_doctype"
        doc = MediaService().finalize_delete_as_system(media_id=media_id)
        return str(getattr(doc, "status", ""))
    except Exception:
        # Raising lets the queue record the failure; the durable Delete Pending
        # state remains eligible for the scheduled reconciliation pass.
        frappe.log_error(frappe.get_traceback(), "AOS Media Deletion Job Failed")
        raise


def process_media_processing_job(media_processing_job_id: str) -> str:
    """Execute one durable Media processing job on the long Frappe queue."""
    return MediaProcessingService().process(job_id=media_processing_job_id)


def recover_media_processing_jobs() -> int:
    """Re-enqueue due/retryable/stale Media processing jobs in bounded batches."""
    limit = get_env_int("AOS_MEDIA_PROCESSING_RECOVERY_LIMIT", 100, min_value=10, max_value=500)
    try:
        return MediaProcessingService().recover_due_jobs(limit=limit)
    except Exception:
        frappe.log_error(frappe.get_traceback(), "AOS Media Processing Recovery Failed")
        return 0


def cleanup_media_objects() -> int:
    """Delete only unreferenced/expired media through privileged service paths."""
    try:
        if not frappe.db.exists("DocType", "AOS Media Object"):
            return 0

        unattached_days = get_env_int(
            "AOS_MEDIA_UNATTACHED_RETENTION_DAYS", 7, min_value=1, max_value=90
        )
        delete_retry_hours = get_env_int(
            "AOS_MEDIA_DELETE_RETRY_HOURS", 1, min_value=1, max_value=24
        )
        batch_limit = get_env_int(
            "AOS_MEDIA_CLEANUP_BATCH_LIMIT", 100, min_value=10, max_value=1000
        )

        service = MediaService()
        counters = {
            "expired": service.cleanup_expired_upload_sessions(limit=batch_limit),
            "unattached": service.cleanup_unattached_uploaded(
                older_than_days=unattached_days,
                limit=batch_limit,
            ),
            "delete_pending": service.cleanup_delete_pending(
                older_than_hours=delete_retry_hours,
                limit=batch_limit,
            ),
            "staging": service.cleanup_staging_objects(limit=batch_limit),
        }
        total = sum(counters.values())
        frappe.logger("aos.media", allow_site=True).info(
            "media_cleanup_complete expired=%s unattached=%s delete_pending=%s staging=%s total=%s",
            counters["expired"],
            counters["unattached"],
            counters["delete_pending"],
            counters["staging"],
            total,
        )
        return total
    except Exception:
        frappe.log_error(frappe.get_traceback(), "AOS Media Cleanup Failed")
        return 0


def generate_chat_video_thumbnail(media_id: str) -> str:
    """Best-effort idempotent thumbnail derivation for private Chat videos.

    The derivative is never public and is only signed after checking permission
    on the parent message. FFmpeg receives a local file, never a remote URL.
    """
    import os
    import subprocess
    import tempfile

    service = MediaService()
    doc = service.get_media_doc(media_id)
    if str(doc.purpose) != "chat_attachment" or not str(doc.content_type).startswith("video/"):
        return "not_video"
    if str(doc.status) not in {"Uploaded", "Attached"}:
        return "not_ready"
    derived_key = f"{doc.object_key}.thumbnail.jpg"
    try:
        service.storage.stat_object(doc.bucket, derived_key)
        return "exists"
    except StorageNotFoundError:
        pass
    with tempfile.TemporaryDirectory(prefix="aos-chat-thumb-") as workdir:
        source = os.path.join(workdir, "source.video")
        dest = os.path.join(workdir, "thumbnail.jpg")
        # Chat video policy enforces a 50 MiB bound before this task is queued.
        payload = service.storage.get_bytes(doc.bucket, doc.object_key, max_bytes=50 * 1024 * 1024)
        with open(source, "wb") as stream:
            stream.write(payload)
        subprocess.run(
            ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
             "-i", source, "-frames:v", "1", "-vf", "scale=640:640:force_original_aspect_ratio=decrease",
             "-q:v", "4", dest],
            check=True, timeout=90, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
        )
        with open(dest, "rb") as stream:
            thumbnail = stream.read(1024 * 1024 + 1)
        if not thumbnail or len(thumbnail) > 1024 * 1024:
            raise ValueError("Chat thumbnail exceeds output size limits")
        service.storage.put_bytes(
            bucket=doc.bucket, object_key=derived_key, data=thumbnail, content_type="image/jpeg"
        )
    return "generated"
