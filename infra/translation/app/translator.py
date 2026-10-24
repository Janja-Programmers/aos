"""Offline CTranslate2 M2M100 translator with explicit source tags and pinned build.

Model is prepared externally using the official CTranslate2 Transformers converter.
No non-commercial NLLB checkpoint or implicit English-source fallback exists.
"""
from __future__ import annotations

import os
import re
import subprocess
import threading
from collections import Counter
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

# The M2M100 checkpoint has one Chinese model code. Public requests keep the
# script selection throughout the API and cache; only tokenizer routing uses zh.
_CHINESE_CODES = frozenset({"zh", "zh-Hans", "zh-Hant"})
_CURRENCY_CODES = frozenset({"KES", "USD", "EUR", "GBP", "CNY", "JPY", "UGX", "TZS", "NGN", "ZAR"})


def _model_language(code: str) -> str:
    return "zh" if code in _CHINESE_CODES else code


def _chinese_script_convert(text: str, target: str) -> str:
    """Convert to the requested script without inventing a translation."""
    if target not in _CHINESE_CODES:
        raise ValidationError("Unsupported Chinese target script.")
    configuration = "s2tw.json" if target == "zh-Hant" else "t2s.json"
    try:
        process = subprocess.run(
            ["opencc", "-c", configuration], input=text, text=True,
            capture_output=True, timeout=10, check=True,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise TranslationError("Chinese script conversion unavailable.") from exc
    converted = process.stdout.strip()
    if not converted:
        raise TranslationError("Chinese script conversion returned no text.")
    return converted


def _check_chinese_commercial_tokens(original: str, output: str) -> None:
    """Fail closed on changed Arabic-digit quantities, currency codes or AOS IDs.

    This is a guard, NOT a general semantic-translation guarantee. Structured
    price/currency fields must continue to come from canonical AOS records.
    """
    numeric_pattern = r"[0-9]+(?:[.,][0-9]+)*"
    if Counter(re.findall(numeric_pattern, original)) != Counter(re.findall(numeric_pattern, output)):
        raise TranslationError("Translation changed a numeric value.")
    identifier_pattern = r"(?<![A-Za-z0-9])AOS-[A-Za-z0-9_-]+(?![A-Za-z0-9_-])"
    if Counter(re.findall(identifier_pattern, original)) != Counter(re.findall(identifier_pattern, output)):
        raise TranslationError("Translation changed a commerce identifier.")
    for currency in _CURRENCY_CODES:
        expression = rf"(?<![A-Za-z]){currency}(?![A-Za-z])"
        if len(re.findall(expression, original)) != len(re.findall(expression, output)):
            raise TranslationError("Translation changed a currency code.")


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
            from transformers import M2M100Tokenizer
            kwargs = {"device": self.config.device, "compute_type": self.config.compute_type,
                      "inter_threads": self.config.inter_threads}
            if self.config.intra_threads:
                kwargs["intra_threads"] = self.config.intra_threads
            M2M100Tokenizer.from_pretrained(self.config.model_path, local_files_only=True)
            self._translator = ctranslate2.Translator(self.config.model_path, **kwargs)

    def _tokenizer(self):
        tokenizer = getattr(self._local, "tokenizer", None)
        if tokenizer is None:
            from transformers import M2M100Tokenizer
            tokenizer = M2M100Tokenizer.from_pretrained(self.config.model_path, local_files_only=True)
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
            # Script-to-script operations need no model inference. The generic
            # 'zh' source means script unknown, so apply the target conversion
            # rather than incorrectly returning ORIGINAL.
            if src.code in _CHINESE_CODES and target.code in _CHINESE_CODES:
                converted = _chinese_script_convert(clean, target.code)
                _check_chinese_commercial_tokens(clean, converted)
                return TranslationResult(src.code, target.code, src.label, target.label,
                                         converted, "m2m100+opencc", self.config.model_name,
                                         self.config.model_build)
            self.load()
            tokenizer = self._tokenizer()
            tokenizer.src_lang = _model_language(src.code)  # thread-local tokenizer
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
            prefix = tokenizer.lang_code_to_token[_model_language(target.code)]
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
            if target.code in _CHINESE_CODES:
                translated = _chinese_script_convert(translated, target.code)
            if src.code in _CHINESE_CODES or target.code in _CHINESE_CODES:
                _check_chinese_commercial_tokens(clean, translated)
            return TranslationResult(src.code, target.code, src.label, target.label,
                                     translated, "m2m100+opencc" if target.code in _CHINESE_CODES else "m2m100",
                                     self.config.model_name, self.config.model_build)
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
