"""Server-owned, auditable semantic Shorts classification.

Content Modes describe the subject of a Short, not its linked Ads or user
location. Missing evidence yields no classification instead of a fabricated
fallback. Video-derived visual scores augment text, but do not override the
permission and moderation state machines.
"""
from __future__ import annotations

import re
from typing import Any

import frappe
from frappe.utils import now_datetime

from .constants import CONTENT_MODES

_MODE_TERMS: dict[str, frozenset[str]] = {
    "shop": frozenset({
        "shop", "shopping", "buy", "price", "product", "products", "review",
        "unboxing", "store", "retail", "deal", "sale", "fashion", "beauty",
        "electronics", "nunua", "bei", "duka", "bidhaa", "punguzo",
    }),
    "geo": frozenset({
        "mountain", "mountains", "beach", "ocean", "travel", "tourism",
        "landmark", "city", "street", "road", "route", "map", "park",
        "scenery", "geography", "geographic", "country", "landscape",
        "nature", "safari", "pwani", "mlima", "mji", "bahari",
    }),
    "learn": frozenset({
        "tutorial", "how to", "learn", "lesson", "guide", "explain",
        "education", "recipe", "diy", "tips", "course", "science",
        "technology", "language", "math", "mathematics", "jifunze",
        "mafunzo", "elimu", "somo", "jinsi ya",
    }),
    "vibes": frozenset({
        "music", "dance", "comedy", "fashion", "lifestyle", "trend",
        "fun", "culture", "vibes", "performance", "muziki", "ngoma",
        "burudani", "utamaduni",
    }),
}
_VISUAL_THRESHOLDS = {"shop": 0.50, "geo": 0.50, "learn": 0.55, "vibes": 0.45}


def normalize_scores(value: Any) -> dict[str, float]:
    """Constrain provider scores to the trusted Content Mode vocabulary."""
    provided = value if isinstance(value, dict) else {}
    normalized: dict[str, float] = {}
    for mode in CONTENT_MODES:
        try:
            score = float(provided.get(mode) or 0)
        except (TypeError, ValueError):
            score = 0.0
        normalized[mode] = max(0.0, min(score, 1.0))
    return normalized


def _matched_terms(text: str, terms: frozenset[str]) -> bool:
    """Match complete words and phrases, never arbitrary substrings."""
    words = " ".join(re.findall(r"[^\W_]+", text.casefold(), re.UNICODE))
    return any(
        re.search(r"(?<!\w)" + re.escape(term) + r"(?!\w)", words)
        for term in terms
    )


def classify_short(
    short_id: str,
    *,
    visual_scores: dict[str, float] | None = None,
    model_version: str = "rules-v3",
    source: str = "combined",
) -> list[str]:
    short = frappe.get_doc("AOS Short", short_id)
    tags = frappe.get_all(
        "AOS Short Hashtag", filters={"short": short_id}, fields=["hashtag"],
    )
    text = " ".join([str(short.caption or ""), *(str(row.hashtag or "") for row in tags)])
    scores = normalize_scores(visual_scores)
    matches = {
        mode
        for mode in CONTENT_MODES
        if scores[mode] >= _VISUAL_THRESHOLDS[mode]
        or _matched_terms(text, _MODE_TERMS[mode])
    }

    existing = {
        row.mode: row.name
        for row in frappe.get_all(
            "AOS Short Mode", filters={"short": short_id}, fields=["name", "mode"],
        )
    }
    for mode, name in existing.items():
        if mode not in matches:
            frappe.delete_doc("AOS Short Mode", name, ignore_permissions=True)

    classified_at = now_datetime()
    for mode in sorted(matches):
        values = {
            "classifier_version": model_version,
            "confidence": float(scores[mode] or 0.70),
            "source": source,
            "classified_at": classified_at,
        }
        if mode in existing:
            frappe.db.set_value(
                "AOS Short Mode", existing[mode], values, update_modified=False,
            )
        else:
            frappe.get_doc({
                "doctype": "AOS Short Mode",
                "short": short_id,
                "mode": mode,
                **values,
            }).insert(ignore_permissions=True)
    return sorted(matches)


def apply_visual_result(short_id: str, result: dict[str, Any] | None) -> list[str]:
    response = result if isinstance(result, dict) else {}
    ready = str(response.get("status") or "").lower() == "ready"
    return classify_short(
        short_id,
        visual_scores=normalize_scores(response.get("scores")) if ready else {},
        model_version=str(response.get("model_version") or response.get("model") or "visual-v1")[:140],
        source="video" if ready else "failed",
    )


def reclassify_short(
    short_id: str,
    *,
    visual_scores: dict[str, float] | None = None,
    source: str = "combined",
    model_version: str | None = None,
) -> list[str]:
    return classify_short(
        short_id,
        visual_scores=visual_scores,
        model_version=model_version or "rules-v3",
        source=source,
    )
