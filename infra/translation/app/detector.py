"""Fail-closed commercial language identification adapter.

GlotLID model is deployed as local fastText binary; never auto-download at runtime.
Model weights, license and notices must be approved before operational readiness.
"""
from __future__ import annotations

import os
import threading
from .languages import normalize_language_code

class DetectionError(Exception):
    pass

class LanguageDetector:
    def __init__(self):
        self._model = None
        self._lock = threading.Lock()

    def load(self):
        with self._lock:
            if self._model is not None:
                return
            path = os.getenv("TRANSLATION_LID_MODEL_PATH", "/models/lid/model.bin")
            if not os.path.isfile(path):
                raise DetectionError("Language identification model is unavailable.")
            try:
                import fasttext  # GlotLID inference runtime, installed in deployment image
                self._model = fasttext.load_model(path)
            except Exception as exc:
                raise DetectionError("Language identification could not initialize.") from exc

    def detect(self, text: str) -> dict:
        if len(text.strip()) < 6:
            return {"language": None, "confidence": 0.0, "uncertain": True}
        self.load()
        try:
            batch_labels, batch_scores = self._model.predict([text.replace("\n", " ")], k=2)
            labels, scores = batch_labels[0], batch_scores[0]
        except Exception as exc:
            raise DetectionError("Language identification failed.") from exc
        raw_label = str(labels[0]).removeprefix("__label__") if labels else ""

        # Route GlotLID Congo Swahili predictions to the supported
        # Swahili translation code. Keep this mapping detector-specific.
        if raw_label.lower().replace("-", "_") in {"swc", "swc_latn"}:
            raw_label = "sw"

        best = normalize_language_code(raw_label) if raw_label else None
        threshold = float(os.getenv("TRANSLATION_LID_MIN_CONFIDENCE", "0.80"))
        confidence = float(scores[0]) if len(scores) else 0.0
        return {"language": best.code if best else None, "confidence": round(confidence, 5),
                "uncertain": best is None or confidence < threshold}

_detector = LanguageDetector()
def get_detector():
    return _detector
