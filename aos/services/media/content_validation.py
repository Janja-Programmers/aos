"""Defensive media filename, extension, signature, and metadata validation."""

from __future__ import annotations

import hashlib
import io
import zipfile
import os
import re
import unicodedata
import warnings
from collections.abc import Callable, Iterable
from pathlib import PurePath

from aos.services.media.media_formats import MIME_ALIASES

try:
    from PIL import Image, ImageOps, UnidentifiedImageError
except Exception:  # pragma: no cover - Frappe runtime installs Pillow through dependencies
    Image = None
    ImageOps = None

    class UnidentifiedImageError(Exception):
        pass


MAX_DISPLAY_FILENAME_LENGTH = 140
MAX_IMAGE_PIXELS = 80_000_000
SNIFF_BYTES = 64 * 1024
CHUNK_SIZE = 1024 * 1024
MAX_PDF_OBJECTS_TO_INSPECT = 30_000

_DANGEROUS_EXTENSIONS = {
    ".apk",
    ".app",
    ".bat",
    ".bin",
    ".cgi",
    ".cmd",
    ".com",
    ".dll",
    ".dmg",
    ".exe",
    ".hta",
    ".htm",
    ".html",
    ".jar",
    ".js",
    ".jsp",
    ".lnk",
    ".msi",
    ".php",
    ".pl",
    ".ps1",
    ".py",
    ".rb",
    ".scr",
    ".sh",
    ".svg",
    ".vbs",
    ".wasm",
}
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")
_SAFE_FILENAME_RE = re.compile(r"[^\w.()\- ]+", re.UNICODE)
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


class MediaContentValidationError(ValueError):
    """Raised for public-safe content validation failures."""

    def __init__(self, message: str, *, code: str = "INVALID_FILE"):
        super().__init__(message)
        self.code = code


def normalize_filename(filename: object) -> str:
    raw = unicodedata.normalize("NFKC", str(filename or "").strip())
    if not raw:
        raise MediaContentValidationError("Filename is required.", code="INVALID_FILENAME")
    if _CONTROL_RE.search(raw) or "\x00" in raw:
        raise MediaContentValidationError("Filename contains invalid characters.", code="INVALID_FILENAME")
    if raw.startswith("."):
        raise MediaContentValidationError("Hidden filenames are not allowed.", code="INVALID_FILENAME")
    if "/" in raw or "\\" in raw or raw in {".", ".."}:
        raise MediaContentValidationError("Filename must not contain a path.", code="INVALID_FILENAME")

    clean = _SAFE_FILENAME_RE.sub("_", raw).strip(" .")
    clean = re.sub(r"\s+", " ", clean)
    if not clean or clean in {".", ".."}:
        raise MediaContentValidationError("Filename is invalid.", code="INVALID_FILENAME")
    if clean.startswith("."):
        raise MediaContentValidationError("Hidden filenames are not allowed.", code="INVALID_FILENAME")

    suffixes = [suffix.lower() for suffix in PurePath(clean).suffixes]
    if any(suffix in _DANGEROUS_EXTENSIONS for suffix in suffixes[:-1]):
        raise MediaContentValidationError("Filename uses an unsafe double extension.", code="INVALID_FILENAME")
    if suffixes and suffixes[-1] in _DANGEROUS_EXTENSIONS:
        raise MediaContentValidationError("Filename extension is not allowed.", code="UNSUPPORTED_MEDIA_TYPE")

    if len(clean) > MAX_DISPLAY_FILENAME_LENGTH:
        stem, extension = os.path.splitext(clean)
        if len(extension) >= MAX_DISPLAY_FILENAME_LENGTH:
            raise MediaContentValidationError("Filename extension is invalid.", code="INVALID_FILENAME")
        clean = stem[:MAX_DISPLAY_FILENAME_LENGTH - len(extension)].rstrip(" .") + extension
    return clean


def normalize_content_type(value: object) -> str:
    content_type = str(value or "").split(";", 1)[0].strip().lower()
    return MIME_ALIASES.get(content_type, content_type)


def normalize_checksum(value: object) -> str:
    checksum = str(value or "").strip().lower()
    if not checksum:
        return ""
    if checksum.startswith("sha256:"):
        checksum = checksum.removeprefix("sha256:")
    if not _SHA256_RE.fullmatch(checksum):
        raise MediaContentValidationError("Checksum must be a SHA-256 hex digest.", code="INVALID_CHECKSUM")
    return checksum


def validate_filename_extension(filename: str, allowed_extensions: frozenset[str]) -> str:
    suffix = os.path.splitext(filename)[1].lower()
    if not suffix or suffix not in allowed_extensions:
        raise MediaContentValidationError("File extension is not allowed.", code="UNSUPPORTED_MEDIA_TYPE")
    return suffix


def _ebml_content_type(data: bytes) -> str | None:
    # Parse the bounded EBML header rather than looking for a string anywhere
    # in a user-controlled Matroska payload.
    def vint(offset: int, *, strip_marker: bool) -> tuple[int, int]:
        if offset >= len(data) or data[offset] == 0:
            raise ValueError
        length = 9 - data[offset].bit_length()
        if length > 8 or offset + length > len(data):
            raise ValueError
        value = int.from_bytes(data[offset:offset + length], "big")
        if strip_marker:
            value ^= 1 << (7 * length)
        return value, offset + length
    try:
        size, pos = vint(4, strip_marker=True)
        end = pos + size
        if end > len(data) or size > 4096:
            return None
        while pos < end:
            kind, pos = vint(pos, strip_marker=False)
            length, pos = vint(pos, strip_marker=True)
            if pos + length > end:
                return None
            if kind == 0x4282:
                return {b"webm": "video/webm", b"matroska": "video/x-matroska"}.get(data[pos:pos+length])
            pos += length
    except ValueError:
        pass
    return None


def sniff_content_type(head: bytes) -> str | None:
    data = bytes(head or b"")
    if len(data) >= 3 and data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if data.startswith((b"\x00\x00\x00\x0cjP  \r\n\x87\n", b"\xff\x4f\xff\x51")):
        return "image/jp2"
    if data.startswith(b"\x00\x00\x01\x00"):
        return "image/vnd.microsoft.icon"
    if data.startswith(b"\x30\x26\xb2\x75\x8e\x66\xcf\x11\xa6\xd9\x00\xaa\x00\x62\xce\x6c"):
        return "video/x-ms-wmv"
    if data.startswith((b"\x00\x00\x01\xba", b"\x00\x00\x01\xb3")):
        return "video/mpeg"
    if len(data) >= 576 and any(all(data[offset + packet * stride] == 0x47 for packet in range(3)) for stride, offset in ((188, 0), (192, 4), (204, 0))):
        return "video/mp2t"
    if data.startswith(b"FLV\x01"):
        return "video/x-flv"
    if data.startswith(b"BM"):
        return "image/bmp"
    if data.startswith((b"II*\x00", b"MM\x00*", b"II+\x00", b"MM\x00+")):
        return "image/tiff"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"AVI ":
        return "video/x-msvideo"
    if data.startswith(b"\x1a\x45\xdf\xa3"):
        return _ebml_content_type(data)
    if b"%PDF-" in data[:1024] and data[:1024].split(b"%PDF-", 1)[0].strip(b"\x00\r\n\t ") == b"":
        return "application/pdf"
    if data.startswith(b"{\\rtf"):
        return "application/rtf"
    if data.startswith(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"):
        return "application/x-ole-storage"
    if data.startswith(b"PK\x03\x04"):
        return "application/zip"
    if len(data) >= 12 and data[4:8] == b"ftyp":
        brand = data[8:12]
        box_size = int.from_bytes(data[:4], "big")
        brands = {brand}
        if 16 <= box_size <= len(data):
            brands.update(data[i:i+4] for i in range(16, box_size - 3, 4))
        if brands & {b"avif", b"avis"}:
            return "image/avif"
        if brands & {b"heic", b"heix", b"hevc", b"hevx", b"heim", b"heis", b"hevm", b"hevs"}:
            return "image/heic"
        if brands & {b"mif1", b"msf1"}:
            return "image/heif"
        if brand.startswith(b"3gp"):
            return "video/3gpp"
        if brand.startswith(b"3g2"):
            return "video/3gpp2"
        if brand == b"qt  ":
            return "video/quicktime"
        if brand in {b"M4A ", b"M4B ", b"M4P ", b"F4A "}:
            return "audio/mp4"
        return "video/mp4"
    if len(data) >= 2 and data[0] == 0xFF and data[1] & 0xF6 == 0xF0:
        return "audio/aac"
    if data.startswith(b"ID3") or (len(data) >= 2 and data[0] == 0xFF and data[1] & 0xE0 == 0xE0):
        return "audio/mpeg"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WAVE":
        return "audio/wav"
    if data.startswith(b"OggS"):
        return "audio/ogg"
    # Server-generated Shorts manifests are registered as canonical Media too.
    # These purposes are not client-uploadable, so a small deterministic text
    # signature is sufficient at the Media registration boundary.
    stripped = data.lstrip()
    if stripped.startswith(b"#EXTM3U"):
        return "application/vnd.apple.mpegurl"
    if stripped.startswith((b"{", b"[")):
        return "application/json"
    if data.startswith(b"#!") or data.startswith(b"MZ") or data.startswith(b"\x7fELF"):
        return "application/x-executable"
    return None


def validate_chat_document_bytes(*, data: bytes, filename: str, claimed_content_type: str) -> str:
    """Verify chat documents with bounded archive inspection, not an extension-only decision.

    ZIP-based Office/OpenDocument formats must contain the format's expected
    package markers. Reject encrypted entries, macros, ZIP bombs and path traversal.
    """
    from aos.services.media.media_purposes import CHAT_DOCUMENT_MIME_BY_EXTENSION

    extension = os.path.splitext(filename)[1].lower()
    expected = CHAT_DOCUMENT_MIME_BY_EXTENSION.get(extension)
    if not expected:
        raise MediaContentValidationError("Document extension is not supported.", code="UNSUPPORTED_MEDIA_TYPE")
    claimed = normalize_content_type(claimed_content_type)
    aliases = {"application/x-pdf": "application/pdf", "application/x-rtf": "application/rtf",
               "text/rtf": "application/rtf", "application/vnd.ms-office": "application/x-ole-storage"}
    claimed = aliases.get(claimed, claimed)
    # Generic binary uploads occur on some browsers, but specific conflicting
    # MIME claims are never silently accepted.
    if claimed not in {expected, "application/octet-stream", "application/zip", "application/x-ole-storage"}:
        raise MediaContentValidationError("Document MIME type and extension differ.", code="CONTENT_TYPE_MISMATCH")
    if expected == "application/pdf":
        if b"%PDF-" not in data[:1024]:
            raise MediaContentValidationError("Invalid PDF header.", code="INVALID_FILE")
        validate_pdf_active_content(data)
        return expected
    if expected in {"application/msword", "application/vnd.ms-excel", "application/vnd.ms-powerpoint"}:
        if not data.startswith(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"):
            raise MediaContentValidationError("Invalid binary Office document header.", code="INVALID_FILE")
        return expected
    if expected == "application/rtf":
        if not data.startswith(b"{\\rtf"):
            raise MediaContentValidationError("Invalid RTF document.", code="INVALID_FILE")
        return expected
    if expected in {"text/plain", "text/csv"}:
        if b"\x00" in data or any(c in data for c in (b"<script", b"<?php")):
            raise MediaContentValidationError("Unsafe text document content.", code="INVALID_FILE")
        try:
            data.decode("utf-8-sig")
        except UnicodeDecodeError as exc:
            raise MediaContentValidationError("Text documents must be UTF-8.", code="INVALID_FILE") from exc
        return expected
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            entries = archive.infolist()
            if not entries or len(entries) > 2048:
                raise ValueError("Invalid package structure")
            names = set()
            total = 0
            for entry in entries:
                name = entry.filename
                if name.startswith("/") or "\\" in name or ".." in name.split("/") or entry.flag_bits & 1:
                    raise ValueError("Unsafe package entry")
                if any(part.lower() in {"vbaproject.bin", "activex"} for part in name.split("/")):
                    raise ValueError("Active content is not allowed")
                total += entry.file_size
                if total > 200 * 1024 * 1024 or (entry.file_size > 1048576 and entry.file_size > 100 * max(entry.compress_size, 1)):
                    raise ValueError("Excessive uncompressed size")
                names.add(name)
            if expected.startswith("application/vnd.openxmlformats-"):
                folder = {".docx": "word/document.xml", ".xlsx": "xl/workbook.xml", ".pptx": "ppt/presentation.xml"}[extension]
                if "[Content_Types].xml" not in names or folder not in names:
                    raise ValueError("Office package structure does not match extension")
            else:
                if "mimetype" not in names or archive.read("mimetype") != expected.encode("ascii"):
                    raise ValueError("OpenDocument package type does not match extension")
    except (zipfile.BadZipFile, RuntimeError, ValueError, OSError) as exc:
        raise MediaContentValidationError("Invalid or unsafe document package.", code="INVALID_FILE") from exc
    return expected


def validate_magic_type(
    *,
    head: bytes,
    claimed_content_type: str,
    allowed_content_types: frozenset[str],
) -> str:
    claimed = normalize_content_type(claimed_content_type)
    detected = normalize_content_type(sniff_content_type(head) or "")
    if detected == "application/x-executable":
        raise MediaContentValidationError("Executable content is not allowed.", code="INVALID_FILE")
    if not detected:
        raise MediaContentValidationError("File content could not be verified.", code="INVALID_FILE")
    if detected not in allowed_content_types:
        raise MediaContentValidationError("File content type is not allowed.", code="UNSUPPORTED_MEDIA_TYPE")
    if claimed and claimed != detected:
        compatible = (
            {claimed, detected} <= {"video/mp4", "video/quicktime"}
            or {claimed, detected} <= {"audio/mp4", "video/mp4"}
            or {claimed, detected} <= {"image/heic", "image/heif"}
        )
        if not compatible:
            raise MediaContentValidationError("File content does not match its declared type.", code="INVALID_FILE")
    return detected



def extract_iso_bmff_duration_seconds(
    *,
    read_range: Callable[[int, int], bytes],
    size_bytes: int,
    max_duration_seconds: float | None = None,
) -> float:
    """Read authoritative MP4/MOV container duration with bounded range I/O.

    The parser intentionally understands only the ISO-BMFF box structure needed
    for ``moov/mvhd``. It does not invoke a shell, trust client metadata, or load
    a large video into worker memory. Containers without a usable movie-header
    duration require the separate bounded local-probe path.
    """

    total = int(size_bytes or 0)
    if total < 16:
        raise MediaContentValidationError("Video container is malformed.", code="INVALID_FILE")

    def read_exact(offset: int, length: int) -> bytes:
        if offset < 0 or length <= 0 or offset + length > total:
            raise MediaContentValidationError("Video container is malformed.", code="INVALID_FILE")
        data = bytes(read_range(offset, length) or b"")
        if len(data) != length:
            raise MediaContentValidationError("Video container is incomplete.", code="UPLOAD_INCOMPLETE")
        return data

    def box_header(offset: int, parent_end: int) -> tuple[bytes, int, int]:
        if parent_end - offset < 8:
            raise MediaContentValidationError("Video container is malformed.", code="INVALID_FILE")
        header = read_exact(offset, 8)
        box_size = int.from_bytes(header[:4], "big")
        box_type = header[4:8]
        header_size = 8
        if box_size == 1:
            if parent_end - offset < 16:
                raise MediaContentValidationError("Video container is malformed.", code="INVALID_FILE")
            box_size = int.from_bytes(read_exact(offset + 8, 8), "big")
            header_size = 16
        elif box_size == 0:
            box_size = parent_end - offset
        if box_size < header_size or offset + box_size > parent_end:
            raise MediaContentValidationError("Video container is malformed.", code="INVALID_FILE")
        return box_type, int(box_size), header_size

    moov_start = None
    moov_end = None
    offset = 0
    for _ in range(128):
        if offset >= total:
            break
        box_type, box_size, header_size = box_header(offset, total)
        if box_type == b"moov":
            moov_start = offset + header_size
            moov_end = offset + box_size
            break
        offset += box_size
    if moov_start is None or moov_end is None:
        raise MediaContentValidationError("Video metadata could not be verified.", code="INVALID_FILE")

    offset = moov_start
    for _ in range(256):
        if offset >= moov_end:
            break
        box_type, box_size, header_size = box_header(offset, moov_end)
        if box_type != b"mvhd":
            offset += box_size
            continue
        payload_offset = offset + header_size
        payload_size = box_size - header_size
        if payload_size < 20:
            raise MediaContentValidationError("Video metadata is malformed.", code="INVALID_FILE")
        version_and_flags = read_exact(payload_offset, 4)
        version = version_and_flags[0]
        if version == 0:
            if payload_size < 20:
                raise MediaContentValidationError("Video metadata is malformed.", code="INVALID_FILE")
            values = read_exact(payload_offset + 12, 8)
            timescale = int.from_bytes(values[:4], "big")
            duration_units = int.from_bytes(values[4:8], "big")
        elif version == 1:
            if payload_size < 32:
                raise MediaContentValidationError("Video metadata is malformed.", code="INVALID_FILE")
            values = read_exact(payload_offset + 20, 12)
            timescale = int.from_bytes(values[:4], "big")
            duration_units = int.from_bytes(values[4:12], "big")
        else:
            raise MediaContentValidationError("Video metadata version is unsupported.", code="INVALID_FILE")
        if timescale <= 0 or duration_units <= 0:
            raise MediaContentValidationError("Video duration is invalid.", code="INVALID_FILE")
        duration = float(duration_units) / float(timescale)
        if duration <= 0 or duration > 24 * 60 * 60:
            raise MediaContentValidationError("Video duration is invalid.", code="INVALID_FILE")
        if max_duration_seconds and duration > float(max_duration_seconds) + 0.05:
            raise MediaContentValidationError("Video duration exceeds the allowed limit.", code="DURATION_EXCEEDED")
        return duration

    raise MediaContentValidationError("Video duration metadata is missing.", code="INVALID_FILE")

def validate_image_bytes(
    payload: bytes,
    *,
    expected_content_type: str,
    min_width: int | None = None,
    min_height: int | None = None,
    max_width: int | None = None,
    max_height: int | None = None,
) -> tuple[int, int]:
    if Image is None:
        raise MediaContentValidationError(
            "Image content validation is unavailable.",
            code="INVALID_FILE",
        )
    if not payload:
        raise MediaContentValidationError("Image is empty.", code="INVALID_FILE")

    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            image = Image.open(io.BytesIO(payload))
            width, height = image.size
            # Check our hard decoded-pixel budget before verification or any full
            # pixel decode. Avoid mutating Pillow's process-global MAX_IMAGE_PIXELS
            # so concurrent Frappe requests cannot race on a security setting.
            if width <= 0 or height <= 0 or width * height > MAX_IMAGE_PIXELS:
                raise MediaContentValidationError("Image dimensions are too large.", code="INVALID_FILE")
            if bool(getattr(image, "is_animated", False)):
                raise MediaContentValidationError(
                    "Animated images are not supported.",
                    code="INVALID_FILE",
                )
            format_name = str(image.format or "").upper()
            image.verify()
            image = Image.open(io.BytesIO(payload))
            if ImageOps is not None:
                image = ImageOps.exif_transpose(image)
            width, height = image.size
    except MediaContentValidationError:
        raise
    except (
        UnidentifiedImageError,
        OSError,
        SyntaxError,
        ValueError,
        Image.DecompressionBombError,
        Image.DecompressionBombWarning,
    ) as exc:
        raise MediaContentValidationError("Image content is malformed.", code="INVALID_FILE") from exc

    format_types = {"JPEG": "image/jpeg", "PNG": "image/png", "WEBP": "image/webp"}
    detected = format_types.get(format_name)
    if detected is None or normalize_content_type(expected_content_type) != detected:
        raise MediaContentValidationError("Image format does not match its declared type.", code="INVALID_FILE")
    if width <= 0 or height <= 0:
        raise MediaContentValidationError("Image dimensions are invalid.", code="INVALID_FILE")
    if width * height > MAX_IMAGE_PIXELS:
        raise MediaContentValidationError("Image dimensions are too large.", code="INVALID_FILE")
    if (min_width and width < min_width) or (min_height and height < min_height):
        raise MediaContentValidationError("Image dimensions are too small.", code="INVALID_FILE")
    if (max_width and width > max_width) or (max_height and height > max_height):
        raise MediaContentValidationError("Image dimensions are too large.", code="INVALID_FILE")
    return int(width), int(height)


def sanitize_public_image_bytes(
    payload: bytes,
    *,
    expected_content_type: str,
    min_width: int | None = None,
    min_height: int | None = None,
    max_width: int | None = None,
    max_height: int | None = None,
) -> tuple[bytes, int, int]:
    """Re-encode a public marketplace image without EXIF/GPS/user metadata.

    Public uploads are intentionally canonicalized before entering the public
    bucket. Re-encoding also applies EXIF orientation to pixels, so callers can
    safely expose immutable CDN URLs without retaining GPS/camera metadata or
    browser-interpretable ancillary payloads.
    """
    width, height = validate_image_bytes(
        payload,
        expected_content_type=expected_content_type,
        min_width=min_width,
        min_height=min_height,
        max_width=max_width,
        max_height=max_height,
    )
    if Image is None:
        raise MediaContentValidationError("Image processing is unavailable.", code="INVALID_FILE")

    content_type = normalize_content_type(expected_content_type)
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            image = Image.open(io.BytesIO(payload))
            if bool(getattr(image, "is_animated", False)):
                raise MediaContentValidationError("Animated images are not supported.", code="INVALID_FILE")
            if ImageOps is not None:
                image = ImageOps.exif_transpose(image)
            image.load()
            output = io.BytesIO()
            if content_type == "image/jpeg":
                if image.mode not in {"RGB", "L"}:
                    image = image.convert("RGB")
                image.save(
                    output,
                    format="JPEG",
                    quality=90,
                    optimize=True,
                    progressive=True,
                )
            elif content_type == "image/png":
                if image.mode not in {"1", "L", "LA", "P", "RGB", "RGBA"}:
                    image = image.convert("RGBA" if "A" in image.getbands() else "RGB")
                image.save(output, format="PNG", optimize=True)
            elif content_type == "image/webp":
                if image.mode not in {"RGB", "RGBA"}:
                    image = image.convert("RGBA" if "A" in image.getbands() else "RGB")
                image.save(output, format="WEBP", quality=88, method=4)
            else:
                raise MediaContentValidationError("Unsupported public image type.", code="UNSUPPORTED_MEDIA_TYPE")
            sanitized = output.getvalue()
    except MediaContentValidationError:
        raise
    except (OSError, ValueError, Image.DecompressionBombError, Image.DecompressionBombWarning) as exc:
        raise MediaContentValidationError("Image could not be safely normalized.", code="INVALID_FILE") from exc

    clean_width, clean_height = validate_image_bytes(
        sanitized,
        expected_content_type=content_type,
        min_width=min_width,
        min_height=min_height,
        max_width=max_width,
        max_height=max_height,
    )
    if (clean_width, clean_height) != (width, height):
        raise MediaContentValidationError("Image dimensions changed unexpectedly.", code="INVALID_FILE")
    return sanitized, clean_width, clean_height


def _pdf_name(value: object) -> str:
    """Decode PDF #hex name escapes before enforcing the action-key denylist."""
    return re.sub(
        r"#([0-9a-fA-F]{2})",
        lambda match: chr(int(match.group(1), 16)),
        str(value),
    )


def validate_pdf_active_content(payload: bytes) -> None:
    """Inspect parsed PDF objects, never substring-match arbitrary document bytes.

    PDF streams and literal strings may contain text like ``/AA`` or ``/JS``.
    Those sequences are not executable actions. The trusted Frappe PDF parser
    resolves indirect objects (including objects stored in compressed streams)
    so this check looks at actual dictionary keys and action types instead.
    Fail closed on unreadable, encrypted, or excessively complex documents.
    """
    from pypdf import PdfReader
    from pypdf.generic import ArrayObject, DictionaryObject, IndirectObject, NameObject

    try:
        reader = PdfReader(io.BytesIO(payload), strict=False)
        if reader.is_encrypted:
            raise ValueError("Encrypted PDFs cannot be inspected")
        root = reader.trailer.raw_get("/Root")
        if not root or len(reader.pages) == 0:
            raise ValueError("PDF has no readable pages")

        # Traverse only references reachable from the catalog: unreferenced
        # objects cannot run when the PDF is opened. Track both indirect IDs
        # and direct container identities to handle cyclic page trees safely.
        stack = [root]
        seen_indirect: set[tuple[int, int]] = set()
        seen_direct: set[int] = set()
        inspected = 0
        while stack:
            entry = stack.pop()
            if isinstance(entry, IndirectObject):
                reference = (entry.idnum, entry.generation)
                if reference in seen_indirect:
                    continue
                seen_indirect.add(reference)
                entry = entry.get_object()
            if not isinstance(entry, (DictionaryObject, ArrayObject)):
                continue
            identity = id(entry)
            if identity in seen_direct:
                continue
            seen_direct.add(identity)
            inspected += 1
            if inspected > MAX_PDF_OBJECTS_TO_INSPECT:
                raise ValueError("PDF inspection limit exceeded")
            if isinstance(entry, ArrayObject):
                stack.extend(entry)
                continue

            for key, value in entry.items():
                key_name = _pdf_name(key)
                # These are PDF *dictionary entries*, not tokens inside
                # streams, file content, metadata strings or page text.
                if key_name in {"/AA", "/JS", "/JavaScript", "/EmbeddedFiles", "/EF", "/XFA"}:
                    raise MediaContentValidationError("PDF contains unsupported active content.")
                if key_name in {"/S", "/Type"} and isinstance(value, NameObject) and _pdf_name(value) in {
                    "/JavaScript", "/Launch", "/EmbeddedFile", "/RichMedia", "/RichMediaExecute",
                    "/SubmitForm", "/ImportData", "/GoToR", "/GoToE", "/Movie", "/Sound", "/Rendition",
                }:
                    raise MediaContentValidationError("PDF contains unsupported active content.")
                if key_name == "/OpenAction":
                    # Internal page navigation is benign, but automatically
                    # executing any other action on open is not permitted.
                    action = value.get_object() if isinstance(value, IndirectObject) else value
                    if isinstance(action, DictionaryObject) and _pdf_name(action.get("/S")) != "/GoTo":
                        raise MediaContentValidationError("PDF contains unsupported active content.")
                stack.append(value)
    except MediaContentValidationError:
        raise
    except Exception as exc:
        raise MediaContentValidationError("PDF could not be safely inspected.") from exc


def sha256_chunks(
    chunks: Iterable[bytes],
    *,
    content_type: str | None = None,
) -> tuple[str, int]:
    """Hash streamed objects and perform structural validation for PDFs."""
    digest = hashlib.sha256()
    total = 0
    is_pdf = normalize_content_type(content_type) == "application/pdf"
    pdf_content = bytearray() if is_pdf else None
    for chunk in chunks:
        block = bytes(chunk or b"")
        total += len(block)
        digest.update(block)
        if pdf_content is not None:
            pdf_content.extend(block)
    if pdf_content is not None:
        validate_pdf_active_content(pdf_content)
    return digest.hexdigest(), total
