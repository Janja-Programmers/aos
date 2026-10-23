"""Offline CTranslate2 M2M100 translator with explicit source tags and pinned build.

Model is prepared externally using the official CTranslate2 Transformers converter.
No non-commercial NLLB checkpoint or implicit English-source fallback exists.
"""
from __future__ import annotations

import os
import re
import threading
import unicodedata
from dataclasses import dataclass
from typing import Any

from .languages import normalize_language_code

class TranslationError(Exception): pass
class ValidationError(TranslationError): pass
class BusyError(TranslationError): pass

@dataclass(frozen=True)
class TranslationConfig:
    model_path: str
    model_name: str
    device: str
    compute_type: str
    max_chars: int
    max_source_tokens: int = 512
    max_decoding_length: int = 512
    beam_size: int = 4
    max_concurrent_requests: int = 2
    inter_threads: int = 2
    intra_threads: int = 0
    model_build: str = ""

@dataclass(frozen=True)
class TranslationResult:
    source_language: str
    target_language: str
    source_language_label: str
    target_language_label: str
    translated_content: str
    provider: str
    model_name: str
    model_build: str

def _env_int(name, default, low, high):
    try: val = int(os.getenv(name, str(default)))
    except (ValueError, TypeError): val = default
    return max(low, min(high, val))

class TranslatorRuntime:
    def __init__(self, config: TranslationConfig):
        self.config = config
        self._translator: Any | None = None
        self._lock = threading.Lock()
        self._local = threading.local()
        self._slots = threading.BoundedSemaphore(config.max_concurrent_requests)

    @property
    def is_loaded(self) -> bool:
        return self._translator is not None

    def load(self):
        if self.is_loaded:
            return
        with self._lock:
            if self.is_loaded:
                return
            if not os.path.isdir(self.config.model_path):
                raise TranslationError("Converted M2M100 checkpoint missing.")
            import ctranslate2
            from transformers import AutoTokenizer
            kwargs = {"device": self.config.device, "compute_type": self.config.compute_type,
                      "inter_threads": self.config.inter_threads}
            if self.config.intra_threads:
                kwargs["intra_threads"] = self.config.intra_threads
            AutoTokenizer.from_pretrained(self.config.model_path, local_files_only=True)
            self._translator = ctranslate2.Translator(self.config.model_path, **kwargs)

    def _tokenizer(self):
        tokenizer = getattr(self._local, "tokenizer", None)
        if tokenizer is None:
            from transformers import AutoTokenizer
            tokenizer = AutoTokenizer.from_pretrained(self.config.model_path, local_files_only=True)
            self._local.tokenizer = tokenizer
        return tokenizer

    def translate(self, *, text: str, target_language: str, source_language: str | None):
        src, target = normalize_language_code(source_language), normalize_language_code(target_language)
        if src is None or target is None:
            raise ValidationError("Unsupported source or target language.")
        clean = unicodedata.normalize("NFC", str(text or "")).strip()
        if not clean: raise ValidationError("Text is required.")
        if len(clean) > self.config.max_chars or "\x00" in clean:
            raise ValidationError("Text exceeds the translation limit or contains invalid characters.")
        if not self.config.model_build:
            raise TranslationError("An immutable model build identifier is required.")
        if src.code == target.code:
            return TranslationResult(src.code, target.code, src.label, target.label,
                                     clean, "m2m100", self.config.model_name, self.config.model_build)
        if not self._slots.acquire(blocking=False):
            raise BusyError("Translator busy.")
        try:
            self.load()
            tokenizer = self._tokenizer()
            tokenizer.src_lang = src.code  # thread-local tokenizer is mandatory
            # Bound every provider call by input token budget. Keep plain-text
            # separators between segments; no user-authored text is truncated.
            # Model tokenizers run on thread-local instances (mutable src_lang).
            parts = re.split(r"(\s+)", clean)
            segments: list[tuple[str, str]] = []
            current = ""
            pending_space = ""
            for part in parts:
                if not part:
                    continue
                if part.isspace():
                    pending_space += part
                    continue
                word = pending_space + part
                if len(tokenizer.encode(current + word)) <= self.config.max_source_tokens:
                    current += word
                    pending_space = ""
                    continue
                if not current or len(tokenizer.encode(part)) > self.config.max_source_tokens:
                    raise ValidationError("A segment exceeds the model token budget.")
                segments.append((current.strip(), pending_space))
                current = part
                pending_space = ""
            if current.strip():
                segments.append((current.strip(), pending_space))
            if not segments:
                raise ValidationError("No translatable text.")
            prefix = tokenizer.lang_code_to_token[target.code]
            output_parts: list[str] = []
            for segment, separator in segments:
                source_tokens = tokenizer.convert_ids_to_tokens(tokenizer.encode(segment))
                results = self._translator.translate_batch([source_tokens], target_prefix=[[prefix]],
                          beam_size=self.config.beam_size, max_decoding_length=self.config.max_decoding_length)
                output = list(results[0].hypotheses[0])
                if output and output[0] == prefix:
                    output = output[1:]
                fragment = tokenizer.decode(tokenizer.convert_tokens_to_ids(output),
                         skip_special_tokens=True, clean_up_tokenization_spaces=True).strip()
                if not fragment:
                    raise TranslationError("Model returned an empty segment.")
                output_parts.append(fragment + separator)
            translated = "".join(output_parts).strip()
            if not translated: raise TranslationError("Model returned no translated text.")
            return TranslationResult(src.code, target.code, src.label, target.label,
                                     translated, "m2m100", self.config.model_name, self.config.model_build)
        finally:
            self._slots.release()

_runtime: TranslatorRuntime | None = None
_runtime_lock = threading.Lock()

def get_config() -> TranslationConfig:
    return TranslationConfig(
        model_path=os.getenv("TRANSLATION_MODEL_PATH", "/models/translation"),
        model_name=os.getenv("TRANSLATION_MODEL_NAME", "m2m100-418m-ct2"),
        model_build=os.getenv("TRANSLATION_MODEL_BUILD", ""),
        device=os.getenv("TRANSLATION_DEVICE", "cpu"),
        compute_type=os.getenv("TRANSLATION_COMPUTE_TYPE", "int8"),
        max_chars=_env_int("TRANSLATION_MAX_CHARS", 5000, 1, 5000),
        max_source_tokens=_env_int("TRANSLATION_MAX_SOURCE_TOKENS", 512, 32, 2048),
        max_decoding_length=_env_int("TRANSLATION_MAX_DECODING_LENGTH", 512, 32, 2048),
        beam_size=_env_int("TRANSLATION_BEAM_SIZE", 4, 1, 8),
        max_concurrent_requests=_env_int("TRANSLATION_MAX_CONCURRENT_REQUESTS", 2, 1, 16),
        inter_threads=_env_int("TRANSLATION_INTER_THREADS", 2, 1, 16),
        intra_threads=_env_int("TRANSLATION_INTRA_THREADS", 0, 0, 64),
    )

def get_runtime() -> TranslatorRuntime:
    global _runtime
    if _runtime is None:
        with _runtime_lock:
            if _runtime is None:
                _runtime = TranslatorRuntime(get_config())
    return _runtime
