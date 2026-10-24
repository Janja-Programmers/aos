"""Pure unit checks for Chinese script routing (no checkpoint or inference required)."""
from __future__ import annotations

import pytest

from app.languages import normalize_language_code
from app import translator as translation


def _configuration():
    return translation.TranslationConfig(
        model_path="/no-model-needed-for-script-conversion",
        model_name="m2m100-test",
        device="cpu",
        compute_type="int8",
        max_chars=5000,
        model_build="chinese-script-test-build",
    )


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("zh", "zh"),
        ("zh-TW", "zh-Hant"),
        ("zh-Hans", "zh-Hans"),
        ("zh-Hant", "zh-Hant"),
        ("cmn_Hani", "zh"),
        ("jpn_Jpan", "ja"),
        ("rus_Cyrl", "ru"),
        ("nld_Latn", "nl"),
    ],
)
def test_inference_language_mapping(value, expected):
    assert normalize_language_code(value).code == expected


def test_chinese_variant_to_variant_does_not_require_model(monkeypatch):
    runtime = translation.TranslatorRuntime(_configuration())

    def should_not_load():
        raise AssertionError("A script-only change must not load the 418M model")

    monkeypatch.setattr(runtime, "load", should_not_load)
    monkeypatch.setattr(
        translation,
        "_chinese_script_convert",
        lambda text, target: text.replace("订单", "訂單").replace("价格", "價格"),
    )
    result = runtime.translate(
        text="订单AOS-123价格为KES500。",
        source_language="zh-Hans",
        target_language="zh-Hant",
    )
    assert result.source_language == "zh-Hans"
    assert result.target_language == "zh-Hant"
    assert "訂單" in result.translated_content
    assert "價格" in result.translated_content
    assert "KES500" in result.translated_content
    assert "AOS-123" in result.translated_content
    assert not runtime.is_loaded


def test_unspecified_chinese_source_still_converts(monkeypatch):
    runtime = translation.TranslatorRuntime(_configuration())
    monkeypatch.setattr(translation, "_chinese_script_convert", lambda text, target: "訂單KES500")
    result = runtime.translate(text="订单KES500", source_language="zh", target_language="zh-Hant")
    assert result.translated_content == "訂單KES500"


def test_commercial_guard_accepts_identifier_spacing_change():
    translation._check_chinese_commercial_tokens(
        "Item AOS-123 is KES 500.", "商品 AOS-123 为KES500。"
    )


@pytest.mark.parametrize(
    "changed",
    [
        "商品 AOS-123 为KES600。",
        "商品 AOS-124 为KES500。",
        "商品 AOS-123 为USD500。",
    ],
)
def test_commercial_guard_rejects_changed_values(changed):
    with pytest.raises(translation.TranslationError):
        translation._check_chinese_commercial_tokens("Item AOS-123 is KES 500.", changed)


def test_conversion_binary_invocation_is_bounded(monkeypatch):
    calls = []

    class Completed:
        stdout = "訂單KES500\n"

    def fake_run(args, **kwargs):
        calls.append((args, kwargs))
        return Completed()

    monkeypatch.setattr(translation.subprocess, "run", fake_run)
    assert translation._chinese_script_convert("订单KES500", "zh-Hant") == "訂單KES500"
    assert calls[0][0] == ["opencc", "-c", "s2tw.json"]
    assert calls[0][1]["timeout"] == 10
    assert calls[0][1]["check"] is True
