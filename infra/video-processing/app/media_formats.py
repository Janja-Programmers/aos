"""Authoritative client input formats and bounded video decoder contract.

The companion receives a generated copy (scripts/sync_media_formats.py).
Feature limits and authorization belong to media_purposes, not here.
"""
from __future__ import annotations

from types import MappingProxyType

IMAGE_TYPES = frozenset({"image/jpeg", "image/png", "image/webp"})
IMAGE_EXTENSIONS = frozenset({".jpg", ".jpeg", ".png", ".webp"})
VIDEO_MIME_BY_EXTENSION = MappingProxyType({
    ".mp4": "video/mp4", ".m4v": "video/mp4", ".mov": "video/quicktime", ".qt": "video/quicktime",
    ".webm": "video/webm", ".mkv": "video/x-matroska", ".avi": "video/x-msvideo",
    ".3gp": "video/3gpp", ".3g2": "video/3gpp2", ".wmv": "video/x-ms-wmv", ".asf": "video/x-ms-wmv",
    ".mpg": "video/mpeg", ".mpeg": "video/mpeg", ".mpe": "video/mpeg", ".vob": "video/mpeg",
    ".ts": "video/mp2t", ".mts": "video/mp2t", ".m2ts": "video/mp2t",
    ".flv": "video/x-flv",
})
CLIENT_VIDEO_TYPES = frozenset(VIDEO_MIME_BY_EXTENSION.values())
CLIENT_VIDEO_EXTENSIONS = frozenset(VIDEO_MIME_BY_EXTENSION)
# Backwards-compatible imports; all ordinary client video purposes use the same set.
VIDEO_TYPES = CLIENT_VIDEO_TYPES
VIDEO_EXTENSIONS = CLIENT_VIDEO_EXTENSIONS
SHORT_RAW_VIDEO_TYPES = CLIENT_VIDEO_TYPES
SHORT_RAW_VIDEO_EXTENSIONS = CLIENT_VIDEO_EXTENSIONS
AUDIO_TYPES = frozenset({"audio/mpeg", "audio/mp4", "audio/aac", "audio/wav", "audio/ogg"})
AUDIO_EXTENSIONS = frozenset({".mp3", ".m4a", ".aac", ".wav", ".ogg"})
DOCUMENT_TYPES = frozenset({"application/pdf"})
DOCUMENT_EXTENSIONS = frozenset({".pdf"})

VIDEO_CODECS = frozenset({"h264", "hevc", "vp8", "vp9", "av1", "mpeg4", "h263", "mjpeg", "mpeg2video", "mpeg1video", "prores", "dnxhd", "wmv1", "wmv2", "wmv3", "vc1", "flv1", "vp6f", "dvvideo"})
VIDEO_DEMUXERS = "mov,mp4,m4a,3gp,3g2,mj2,matroska,webm,avi,asf,mpeg,mpegts,flv"
VIDEO_CODEC_DEFAULT = ",".join(sorted(VIDEO_CODECS))
POLICY_VERSION = "2.0"

MIME_ALIASES = MappingProxyType({
    "image/jpg": "image/jpeg", "image/x-ms-bmp": "image/bmp", "image/x-tiff": "image/tiff",
    "image/x-icon": "image/vnd.microsoft.icon",
    "image/j2k": "image/jp2",
    "video/avi": "video/x-msvideo", "video/msvideo": "video/x-msvideo", "video/matroska": "video/x-matroska",
    "video/3gp": "video/3gpp", "audio/mp3": "audio/mpeg", "audio/x-wav": "audio/wav", "video/x-m4v": "video/mp4",
    "video/x-ms-asf": "video/x-ms-wmv", "video/mpegts": "video/mp2t", "video/flv": "video/x-flv",
})
IMAGE_MIME_BY_EXTENSION = MappingProxyType({
    **dict.fromkeys((".jpg", ".jpeg", ".jfif", ".jpe"), "image/jpeg"),
    ".png": "image/png", ".webp": "image/webp", ".heic": "image/heic", ".heif": "image/heif", ".hif": "image/heif",
    ".avif": "image/avif", ".bmp": "image/bmp", ".tif": "image/tiff", ".tiff": "image/tiff",
    ".gif": "image/gif", ".jp2": "image/jp2", ".j2k": "image/jp2",
    ".ico": "image/vnd.microsoft.icon",
})

CLIENT_IMAGE_TYPES = frozenset(IMAGE_MIME_BY_EXTENSION.values())
CLIENT_IMAGE_EXTENSIONS = frozenset(IMAGE_MIME_BY_EXTENSION)
EXTENDED_IMAGE_TYPES = CLIENT_IMAGE_TYPES - IMAGE_TYPES
EXTENDED_IMAGE_EXTENSIONS = CLIENT_IMAGE_EXTENSIONS - IMAGE_EXTENSIONS
