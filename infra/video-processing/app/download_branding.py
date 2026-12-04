"""Render trusted, resolution-aware AOS download branding as raster assets.

Creator labels are only drawn by Pillow, never interpolated into FFmpeg filters.
"""
from __future__ import annotations

import unicodedata
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

RENDITION_VERSION = "brand-v2"
OUTRO_SECONDS = 2.4
FONT_PATH = "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"
LOGO_PATH = Path(__file__).resolve().parent / "assets" / "aos-logo.png"


def _label(value: str) -> str:
    # Remove controls (including directional overrides) and collapse whitespace.
    return " ".join("".join(c for c in str(value)[:140] if not unicodedata.category(c).startswith("C")).split()) or "AOS Creator"


def _fit_text(draw, value: str, size: int, max_width: int):
    font = ImageFont.truetype(FONT_PATH, max(6, size))
    while font.size > 6 and draw.textlength(value, font=font) > max_width:
        font = ImageFont.truetype(FONT_PATH, font.size - 1)
    if draw.textlength(value, font=font) > max_width:
        while value and draw.textlength(value + "…", font=font) > max_width:
            value = value[:-1]
        value += "…"
    return value, font


def _logo(height: int) -> Image.Image:
    with Image.open(LOGO_PATH) as source:
        return source.convert("RGBA").resize((max(1, round(source.width * height / source.height)), height), Image.Resampling.LANCZOS)


def render_branding(directory: Path, width: int, height: int, creator_label: str) -> tuple[Path, Path, int]:
    edge = min(width, height)
    margin = max(2, round(edge * 0.035))
    label = _label(creator_label)
    # Compact transparent corner overlay. Outline preserves white text over light content.
    logo = _logo(max(10, round(edge * 0.16)))
    label_size = max(7, round(edge * 0.028))
    canvas_width = max(logo.width + 4, round(edge * 0.40))
    gap = max(2, round(edge * 0.008))
    mark = Image.new("RGBA", (canvas_width, logo.height + label_size * 2 + gap + 4))
    draw = ImageDraw.Draw(mark)
    text, font = _fit_text(draw, label, label_size, canvas_width - 4)
    mark.alpha_composite(logo, ((mark.width - logo.width) // 2, 0))
    draw.text((mark.width // 2, logo.height + gap), text, font=font, fill="white", anchor="mt", stroke_width=max(1, round(edge * 0.0015)), stroke_fill=(0, 0, 0, 220))
    bbox = mark.getbbox()
    if bbox:
        mark = mark.crop(bbox)
    mark_path = directory / "download-brand.png"
    mark.save(mark_path)

    # Black closing card, centred on the original canvas, with search-style attribution.
    outro = Image.new("RGB", (width, height), "black")
    logo = _logo(max(10, round(edge * 0.40)))
    draw = ImageDraw.Draw(outro)
    bar_w = max(12, round(edge * 0.56))
    bar_h = max(9, round(edge * 0.09))
    gap = max(3, round(edge * 0.032))
    y = (height - logo.height - gap - bar_h) // 2
    outro.paste(logo, ((width - logo.width) // 2, y), logo)
    x = (width - bar_w) // 2
    top = y + logo.height + gap
    border = max(1, round(edge * 0.003))
    radius = max(2, bar_h // 4)
    draw.rounded_rectangle((x, top, x + bar_w, top + bar_h), radius=radius, outline=(210, 215, 210), width=border)
    draw.arc((x, top, x + bar_h, top + bar_h), 90, 270, fill=(225, 35, 45), width=border)
    draw.arc((x + bar_w - bar_h, top, x + bar_w, top + bar_h), -90, 90, fill=(35, 155, 85), width=border)
    cx, cy = x + bar_h // 2, top + bar_h // 2
    r = max(1, bar_h // 7)
    draw.ellipse((cx-r, cy-r, cx+r, cy+r), outline="white", width=border)
    draw.line((cx+r, cy+r, cx+2*r, cy+2*r), fill="white", width=border)
    text, font = _fit_text(draw, label, max(7, round(edge * 0.032)), max(5, bar_w - bar_h - 6))
    draw.text((x + bar_h + (bar_w - bar_h) // 2, cy), text, font=font, fill="white", anchor="mm")
    outro_path = directory / "download-outro.png"
    outro.save(outro_path)
    return mark_path, outro_path, margin
