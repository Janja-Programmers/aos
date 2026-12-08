"""Public-safe projection of the canonical purpose/format policies."""
from __future__ import annotations

from aos.services.media.media_formats import (
    IMAGE_MIME_BY_EXTENSION, MIME_ALIASES, POLICY_VERSION, VIDEO_CODECS, VIDEO_MIME_BY_EXTENSION,
)
from aos.services.media.media_purposes import CHAT_DOCUMENT_MIME_BY_EXTENSION, MediaPurpose


def describe_media_purpose(policy: MediaPurpose) -> dict:
    extension_types = {**IMAGE_MIME_BY_EXTENSION, **VIDEO_MIME_BY_EXTENSION,
                       **CHAT_DOCUMENT_MIME_BY_EXTENSION,
                       ".mp3": "audio/mpeg", ".m4a": "audio/mp4", ".aac": "audio/aac",
                       ".wav": "audio/wav", ".ogg": "audio/ogg"}
    accepts_video = any(mime.startswith("video/") for mime in policy.allowed_content_types)
    video_mode = "none"
    if policy.normalize_video_on_confirm:
        video_mode = "normalize_on_confirm"
    elif policy.processing_required and accepts_video:
        video_mode = "feature_async"
    return {
        "policy_version": POLICY_VERSION,
        "purpose": policy.key,
        "media_kind": policy.media_kind,
        "allowed_extensions": sorted(policy.allowed_extensions),
        "allowed_content_types": sorted(policy.allowed_content_types),
        "mime_by_extension": {ext: mime for ext, mime in sorted(extension_types.items())
                              if ext in policy.allowed_extensions and mime in policy.allowed_content_types},
        "mime_aliases": {alias: mime for alias, mime in sorted(MIME_ALIASES.items())
                         if mime in policy.allowed_content_types},
        "max_size_bytes": policy.max_size_bytes,
        "max_duration_seconds": policy.max_duration_seconds,
        "max_items_per_resource": policy.max_items_per_resource,
        "min_width": policy.min_width, "min_height": policy.min_height,
        "max_width": policy.max_width, "max_height": policy.max_height,
        "visibility": policy.visibility.lower(),
        "processing_required": policy.processing_required,
        "video_normalization_required": policy.normalize_video_on_confirm or (policy.processing_required and accepts_video),
        "duration_required": bool(policy.processing_required and policy.max_duration_seconds),
        "video_processing_mode": video_mode,
        "video_input_codecs": sorted(VIDEO_CODECS) if accepts_video else [],
        "video_output": {"container": "mp4", "video_codec": "h264", "audio_codec": "aac"}
        if video_mode != "none" else None,
        "multipart_supported": bool(policy.multipart_threshold_bytes and policy.multipart_part_size_bytes),
        "multipart_required_above_bytes": policy.multipart_threshold_bytes if policy.multipart_required_above_threshold else None,
        "multipart_recommended_above_bytes": policy.multipart_threshold_bytes,
        "multipart_part_size_bytes": policy.multipart_part_size_bytes,
    }
