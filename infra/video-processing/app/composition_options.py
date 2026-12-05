"""Canonical reuse composition options; no arbitrary filter expressions."""
from __future__ import annotations

DUET_LAYOUTS = ("side_by_side", "top_bottom", "picture_in_picture", "reverse_picture_in_picture")
FRAMINGS = ("fit", "fill", "blur")


def composition_options(operation, layout=None, source_framing=None, creator_framing=None):
    if operation not in ("Side By Side", "Segment"):
        raise ValueError("Unsupported reuse operation")
    default = "side_by_side" if operation == "Side By Side" else "sequential"
    allowed = DUET_LAYOUTS if operation == "Side By Side" else ("sequential",)
    layout = default if layout is None or layout == "" else layout
    source_framing = "fit" if source_framing is None or source_framing == "" else source_framing
    creator_framing = "fit" if creator_framing is None or creator_framing == "" else creator_framing
    if layout not in allowed or source_framing not in FRAMINGS or creator_framing not in FRAMINGS:
        raise ValueError("Invalid composition layout or framing")
    return {"composition_layout": layout, "source_framing": source_framing, "creator_framing": creator_framing}
