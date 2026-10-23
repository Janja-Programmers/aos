"""Private provider-neutral Translation/LID inference API."""
from __future__ import annotations

import hmac
import logging
import os

from fastapi import Depends, FastAPI, Header, HTTPException
from pydantic import BaseModel, ConfigDict, Field

from .detector import DetectionError, get_detector
from .languages import supported_languages
from .observability import instrument_app, readiness_error
from .translator import BusyError, TranslationError, ValidationError, get_config, get_runtime

app = FastAPI(title="AOS Translation Service", version="3.0.0")
instrument_app(app, "aos-translation")
LOGGER = logging.getLogger(__name__)

class TranslateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    text: str = Field(..., min_length=1, max_length=5000)
    target_language: str = Field(..., min_length=2, max_length=32)
    source_language: str = Field(..., min_length=2, max_length=32)

class DetectRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    text: str = Field(..., min_length=1, max_length=5000)

def _internal_auth(x_aos_internal_token: str | None = Header(default=None)):
    token = os.getenv("TRANSLATION_INTERNAL_TOKEN", "").strip()
    if not token:
        raise HTTPException(status_code=503, detail="Service authentication is not configured.")
    if not hmac.compare_digest(token, str(x_aos_internal_token or "")):
        raise HTTPException(status_code=401, detail="Authentication required.")

@app.get("/health")
def health():
    return {"ok": True, "service": "aos-translation", "model_name": get_config().model_name}

@app.get("/ready")
def ready():
    try:
        config = get_config()
        if not config.model_build:
            raise TranslationError("Pinned model build is missing.")
        get_runtime().load()
        get_detector().load()
        return {"ok": True, "model_loaded": True, "lid_loaded": True, "model_build": config.model_build}
    except Exception as exc:
        return readiness_error("translation_model", exc)

@app.get("/languages")
def languages(_: None = Depends(_internal_auth)):
    config = get_config()
    if not config.model_build:
        raise HTTPException(503, "Translation model is not configured.")
    return {"items": supported_languages(), "model_build": config.model_build}

@app.post("/detect")
def detect(payload: DetectRequest, _: None = Depends(_internal_auth)):
    try:
        return get_detector().detect(payload.text)
    except DetectionError:
        raise HTTPException(status_code=503, detail="Language identification is unavailable.")

@app.post("/translate")
def translate(payload: TranslateRequest, _: None = Depends(_internal_auth)):
    try:
        result = get_runtime().translate(text=payload.text,
                 source_language=payload.source_language, target_language=payload.target_language)
        return vars(result)
    except ValidationError:
        raise HTTPException(status_code=400, detail="Invalid translation request.")
    except BusyError:
        raise HTTPException(status_code=503, detail="Translation service is busy.")
    except TranslationError:
        raise HTTPException(status_code=503, detail="Translation provider unavailable.")
    except Exception:
        LOGGER.error("Translation request failed (details redacted).")
        raise HTTPException(status_code=503, detail="Translation provider unavailable.")
