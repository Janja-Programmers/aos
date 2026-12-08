"""Normalize additional static raster uploads to safe browser-readable WebP."""
from __future__ import annotations

import io
import re
import shutil
import subprocess
import tempfile
import warnings
from pathlib import Path

from aos.services.media.content_validation import (
    MAX_IMAGE_PIXELS, Image, ImageOps, MediaContentValidationError, validate_image_bytes,
)
from aos.services.media.video_container_probe import ProbeUnavailable
from aos.services.media.ingest_capacity import format_ingest_slot

_FORMATS = {"image/avif": "AVIF", "image/bmp": "BMP", "image/tiff": "TIFF", "image/gif": "GIF", "image/jp2": "JPEG2000", "image/vnd.microsoft.icon": "ICO"}


def _heif_command(source: Path, dest: Path | None = None, *, output_limit: int) -> str:
    # Only these system-installed tools and server-generated local paths are allowed.
    executable = "/usr/bin/heif-info" if dest is None else "/usr/bin/heif-convert"
    args = [str(source.resolve())]
    if dest is not None:
        args.append(str(dest.resolve()))
    if not shutil.which(executable) or not shutil.which("/usr/bin/prlimit"):
        raise ProbeUnavailable("HEIF verification tools are unavailable.")
    with tempfile.TemporaryFile() as output:
        try:
            result = subprocess.run(
                ["/usr/bin/prlimit", "--as=1610612736", "--cpu=25", f"--fsize={output_limit}", "--nofile=64", "--",
                 executable, *args], stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.DEVNULL,
                timeout=35, check=False, shell=False,
            )
        except FileNotFoundError as exc:
            raise ProbeUnavailable("HEIF verification tools are unavailable.") from exc
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise MediaContentValidationError("HEIF decoding did not complete within resource limits.") from exc
        if result.returncode != 0:
            raise MediaContentValidationError("HEIF image could not be decoded.")
        output.seek(0)
        return output.read(65536).decode("utf-8", errors="replace")


def _decode_heif(payload: bytes) -> bytes:
    # Reject explicit sequence brands. Still HEIC may have auxiliary thumbnails
    # or depth data; libheif's normal conversion excludes those by default.
    box_size = int.from_bytes(payload[:4], "big")
    if box_size < 16 or box_size > min(len(payload), 65536):
        raise MediaContentValidationError("Malformed HEIF image.")
    brands = {payload[8:12]} | {payload[i:i+4] for i in range(16, box_size - 3, 4)}
    if brands & {b"msf1", b"hevc", b"hevx", b"hevs", b"avis"}:
        raise MediaContentValidationError("Animated or sequence images are not supported.")
    with tempfile.TemporaryDirectory(prefix="aos-heif-") as directory:
        source = Path(directory) / "source.heic"
        dest = Path(directory) / "decoded.png"
        source.write_bytes(payload)
        info = _heif_command(source, output_limit=65536)
        counts = re.findall(r"File contains (\d+) image(?:s)?", info)
        # Older libheif reports the top-level images as individual image lines
        # without a count summary. Require exactly one such image in that case.
        dimensions = re.findall(r"^image:\s*(\d+)x(\d+)(?:\s|$)", info, re.MULTILINE)
        if (counts and counts != ["1"]) or len(dimensions) != 1:
            raise MediaContentValidationError("Only single still HEIF images are supported.")
        width, height = map(int, dimensions[0])
        if width <= 0 or height <= 0 or width * height > MAX_IMAGE_PIXELS:
            raise MediaContentValidationError("Image dimensions exceed configured limits.")
        cap = MAX_IMAGE_PIXELS * 4 + 1024 * 1024
        _heif_command(source, dest, output_limit=cap)
        if not dest.is_file() or not 0 < dest.stat().st_size <= cap:
            raise MediaContentValidationError("HEIF decoder returned an invalid image.")
        if set(Path(directory).iterdir()) != {source, dest}:
            raise MediaContentValidationError("Only single still HEIF images are supported.")
        return dest.read_bytes()


def _normalize_extended_image(payload: bytes, *, content_type: str, min_width=None, min_height=None,
                             max_width=None, max_height=None, max_size_bytes: int) -> tuple[bytes, int, int]:
    if Image is None or ImageOps is None:
        raise ProbeUnavailable("Image verification tools are unavailable.")
    if content_type in {"image/heic", "image/heif"}:
        payload, format_name = _decode_heif(payload), "PNG"
    else:
        format_name = _FORMATS.get(content_type)
        if not format_name:
            raise MediaContentValidationError("Unsupported image format.", code="UNSUPPORTED_MEDIA_TYPE")
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(io.BytesIO(payload), formats=[format_name]) as image:
                if image.width <= 0 or image.height <= 0 or image.width * image.height > MAX_IMAGE_PIXELS:
                    raise MediaContentValidationError("Image dimensions exceed configured limits.")
                if getattr(image, "n_frames", 1) != 1 or getattr(image, "is_animated", False):
                    raise MediaContentValidationError("Animated or multi-page images are not supported.")
                image.verify()
            with Image.open(io.BytesIO(payload), formats=[format_name]) as image:
                oriented = ImageOps.exif_transpose(image)
                width, height = oriented.size
                if (min_width and width < min_width) or (min_height and height < min_height):
                    raise MediaContentValidationError("Image dimensions are too small.")
                if (max_width and width > max_width) or (max_height and height > max_height):
                    raise MediaContentValidationError("Image dimensions are too large.")
                # Create a new image to strip all source metadata, retaining alpha.
                mode = "RGBA" if "A" in oriented.getbands() or "transparency" in oriented.info else "RGB"
                pixels = Image.new(mode, oriented.size)
                pixels.paste(oriented.convert(mode))
                output = io.BytesIO()
                pixels.save(output, format="WEBP", quality=90, method=4)
                normalized = output.getvalue()
    except MediaContentValidationError:
        raise
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError, Image.DecompressionBombWarning) as exc:
        raise MediaContentValidationError("Image could not be safely normalized.") from exc
    if not 0 < len(normalized) <= max_size_bytes:
        raise MediaContentValidationError("Normalized image exceeds the allowed size.", code="FILE_TOO_LARGE")
    actual = validate_image_bytes(normalized, expected_content_type="image/webp", min_width=min_width,
                                  min_height=min_height, max_width=max_width, max_height=max_height)
    if actual != (width, height):
        raise MediaContentValidationError("Image dimensions changed unexpectedly.")
    return normalized, width, height


def normalize_extended_image(payload: bytes, *, content_type: str, min_width=None, min_height=None,
                             max_width=None, max_height=None, max_size_bytes: int) -> tuple[bytes, int, int]:
    with format_ingest_slot():
        return _normalize_extended_image(
            payload, content_type=content_type, min_width=min_width, min_height=min_height,
            max_width=max_width, max_height=max_height, max_size_bytes=max_size_bytes,
        )
