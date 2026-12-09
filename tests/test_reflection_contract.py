"""Reflection prompt/model contract regressions."""

from core.lang_utils import get_prompt
from core.models.reflection import ReflectionOutput


def test_reflect_prompts_require_confidence():
    for lang in ("en", "zh"):
        prompt = get_prompt(
            "reflect", lang, keywords="test", records="record")
        assert prompt
        assert "confidence" in prompt


def test_reflection_output_confidence_has_safe_default():
    parsed = ReflectionOutput(key_insights=["one"])
    assert parsed.confidence == 0.7
