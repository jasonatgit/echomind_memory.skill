"""Pure policy tests for the deterministic injection gate."""

from pathlib import Path
from types import SimpleNamespace

import yaml

from core.config_manager import FALLBACK_CONFIG
from core.injection_gate import decide_injection


def _rec(source, content="content"):
    return SimpleNamespace(source=source, content=content, trust_score=0.8)


def _result(records, evidence):
    return {"retrieved_memories": records, "evidence": evidence}


def _ev(abstain, reason, suff=0.2):
    return {
        "sufficiency": suff,
        "abstain_recommended": abstain,
        "reason": reason,
        "support_ids": [],
    }


def test_off_preserves_legacy_injection():
    records = [_rec("knowledge"), _rec("user")]
    out = decide_injection(_result(records, _ev(True, "no_match")),
                           config={"mode": "off"})
    assert out.action == "inject"
    assert out.reason == "gate_off"
    assert out.inject_records == records


def test_no_candidates_skips():
    out = decide_injection(_result([], _ev(True, "no_match")),
                           config={"mode": "enforce"})
    assert out.action == "skip"
    assert out.reason == "no_candidates"


def test_no_candidates_keeps_legacy_for_off_and_shadow():
    for mode in ("off", "shadow"):
        out = decide_injection(_result([], _ev(True, "no_match")),
                               config={"mode": mode})
        assert out.action == "inject"
        assert out.reason == "no_candidates"


def test_missing_evidence_injects_for_compatibility():
    records = [_rec("knowledge")]
    out = decide_injection({"retrieved_memories": records},
                           config={"mode": "enforce"})
    assert out.action == "inject"
    assert out.reason == "evidence_unavailable"
    assert out.inject_records == records


def test_strong_evidence_injects():
    records = [_rec("knowledge")]
    out = decide_injection(_result(records, _ev(False, "strong", 0.8)),
                           config={"mode": "enforce"})
    assert out.action == "inject"
    assert out.would_skip is False
    assert out.inject_records == records


def test_enforce_skips_gated_sources_on_no_match():
    records = [_rec("knowledge"), _rec("experience")]
    out = decide_injection(_result(records, _ev(True, "no_match")),
                           config={"mode": "enforce"})
    assert out.action == "skip"
    assert out.inject_records == []
    assert out.would_skip is True


def test_enforce_keeps_user_and_context_pass_through():
    user = _rec("user")
    context = _rec("context")
    knowledge = _rec("knowledge")
    out = decide_injection(
        _result([knowledge, user, context], _ev(True, "low_coverage")),
        config={"mode": "enforce"})
    assert out.action == "inject"
    assert out.would_skip is True
    assert knowledge not in out.inject_records
    assert out.inject_records == [user, context]


def test_shadow_keeps_all_but_reports_would_skip():
    records = [_rec("knowledge"), _rec("experience")]
    out = decide_injection(_result(records, _ev(True, "low_coverage")),
                           config={"mode": "shadow"})
    assert out.action == "inject"
    assert out.would_skip is True
    assert out.inject_records == records
    assert out.would_keep_count == 0


def test_reason_outside_skip_reasons_is_not_gated():
    records = [_rec("knowledge")]
    out = decide_injection(
        _result(records, _ev(True, "custom_reason")),
        config={"mode": "enforce", "skip_reasons": ["no_match"]})
    assert out.action == "inject"
    assert out.would_skip is False
    assert out.inject_records == records


def test_custom_gate_sources_can_include_context():
    context = _rec("context")
    out = decide_injection(
        _result([context], _ev(True, "no_match")),
        config={"mode": "enforce", "gate_sources": ["context"]})
    assert out.action == "skip"


def test_invalid_mode_falls_back_to_shadow():
    records = [_rec("knowledge")]
    out = decide_injection(_result(records, _ev(True, "no_match")),
                           config={"mode": "typo"})
    assert out.mode == "shadow"
    assert out.action == "inject"
    assert out.would_skip is True


def test_fallback_config_defaults_to_shadow_gate():
    gate = FALLBACK_CONFIG["retrieval"]["injection_gate"]
    assert gate["mode"] == "shadow"
    assert "no_match" in gate["skip_reasons"]
    assert gate["gate_sources"] == ["knowledge", "experience", "research"]


def test_sample_configs_expose_injection_gate():
    for name in ("echomind_config.yaml", "config.example.yaml"):
        data = yaml.safe_load(Path(name).read_text(encoding="utf-8"))
        gate = data["retrieval"]["injection_gate"]
        assert gate["mode"] == "shadow"
        assert "low_coverage" in gate["skip_reasons"]
