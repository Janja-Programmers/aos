"""M2M100 verified language subset; no ambiguous Chinese script coercion."""
from __future__ import annotations
from dataclasses import dataclass

@dataclass(frozen=True)
class LanguageInfo:
    code: str
    label: str

_LANGUAGES = {
    "en": "English", "sw": "Swahili", "fr": "French", "es": "Spanish",
    "ar": "Arabic", "pt": "Portuguese", "de": "German", "it": "Italian",
    "hi": "Hindi", "so": "Somali", "am": "Amharic", "yo": "Yoruba",
    "ha": "Hausa", "zu": "Zulu",
    "ja": "Japanese", "ru": "Russian", "nl": "Dutch",
    "zh": "Chinese (script not specified)",
    "zh-Hans": "Chinese (Simplified)",
    "zh-Hant": "Chinese (Traditional)",
}
_ALIASES = {
    "eng": "en", "eng_latn": "en", "swh": "sw", "swh_latn": "sw",
    "fra": "fr", "fra_latn": "fr", "arb": "ar", "arb_arab": "ar",
    "som": "so", "som_latn": "so", "amh": "am", "amh_ethi": "am",
    "yor": "yo", "yor_latn": "yo", "hau": "ha", "hau_latn": "ha",
    "zul": "zu", "zul_latn": "zu", "deu": "de", "deu_latn": "de",
    "spa": "es", "spa_latn": "es", "por": "pt", "por_latn": "pt",
    "ita": "it", "ita_latn": "it", "hin": "hi", "hin_deva": "hi",
    "jpn": "ja", "jpn_jpan": "ja",
    "rus": "ru", "rus_cyrl": "ru",
    "nld": "nl", "nld_latn": "nl",
    "cmn": "zh", "cmn_hani": "zh",
    "zh_hans": "zh-Hans", "zh_cn": "zh-Hans", "zh_sg": "zh-Hans",
    "zh_hant": "zh-Hant", "zh_tw": "zh-Hant",
}

def normalize_language_code(value: str | None) -> LanguageInfo | None:
    raw = str(value or "").strip().lower().replace("-", "_")
    key = _ALIASES.get(raw, raw)
    return LanguageInfo(key, _LANGUAGES[key]) if key in _LANGUAGES else None

def supported_languages() -> list[dict[str,str]]:
    return sorted(({"code": code, "label": label} for code, label in _LANGUAGES.items()), key=lambda x: x["label"])
