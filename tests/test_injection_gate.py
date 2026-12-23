"""Pure policy tests for the deterministic injection gate."""

from pathlib import Path
from types import SimpleNamespace

import yaml

from core.config_manager import FALLBACK_CONFIG
from core.evidence import compute_evidence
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
    assert gate["gate_sources"] == ["knowledge", "experience", "research", "notes"]


def test_sample_configs_expose_injection_gate():
    for name in ("echomind_config.yaml", "config.example.yaml"):
        data = yaml.safe_load(Path(name).read_text(encoding="utf-8"))
        gate = data["retrieval"]["injection_gate"]
        assert gate["mode"] == "shadow"
        assert "low_coverage" in gate["skip_reasons"]
        assert "notes" in gate["gate_sources"]


def test_notes_source_is_evidence_eligible_and_gated():
    note = SimpleNamespace(
        source="notes", content="RAG cache invalidation uses a generation counter",
        importance=0.8, metadata={"id": "n1"})
    ev = compute_evidence("How does the RAG cache invalidate?", [note], threshold=0.3)
    assert ev["sufficiency"] > 0.0
    assert ev["abstain_recommended"] is False
    out = decide_injection(
        _result([note], ev), config={"mode": "enforce"})
    assert out.action == "inject"
    assert out.inject_records == [note]

    low = _result([note], _ev(True, "low_coverage"))
    out2 = decide_injection(low, config={"mode": "enforce"})
    assert out2.action == "skip"
    assert out2.would_skip is True


# ── v1.3.2 follow-up fixes (gate audit H-1 ~ M-8) ──────────────────────────

def test_yaml_off_bool_is_normalized_as_off():
    # YAML 1.1 parses unquoted ``mode: off`` as boolean False.
    assert yaml.safe_load("mode: off") == {"mode": False}
    records = [_rec("knowledge")]
    out = decide_injection(_result(records, _ev(True, "no_match")),
                           config={"mode": yaml.safe_load("mode: off")["mode"]})
    assert out.mode == "off"
    assert out.action == "inject"
    assert out.reason == "gate_off"
    assert out.would_skip is False
    assert out.inject_records == records


def test_invalid_skip_reasons_and_gate_sources_are_filtered():
    records = [_rec("knowledge"), _rec("user")]
    out = decide_injection(
        _result(records, _ev(True, "no_match")),
        config={"mode": "enforce", "skip_reasons": ["bogus", "no_match"]})
    assert out.would_skip is True  # valid no_match still applies
    assert out.inject_records == [records[1]]  # knowledge dropped, user kept

    out2 = decide_injection(
        _result([_rec("knowledge")], _ev(True, "no_match")),
        config={"mode": "enforce", "gate_sources": ["bogus"]})
    # Everything is invalid -> falls back to defaults, so knowledge is gated.
    assert out2.action == "skip"

    out3 = decide_injection(
        _result([_rec("knowledge")], _ev(True, "no_match")),
        config={"mode": "enforce", "gate_sources": ["knowledge", "bogus"]})
    assert out3.action == "skip"


def test_explicit_kwarg_signature_supports_mode_and_sources():
    records = [_rec("context")]
    out = decide_injection(
        _result(records, _ev(True, "no_match")),
        mode="enforce", skip_reasons=("no_match",), gate_sources=("context",))
    assert out.mode == "enforce"
    assert out.action == "skip"
    assert out.inject_records == []


def test_user_only_candidates_do_not_report_would_skip():
    user = _rec("user")
    out = decide_injection(_result([user], _ev(True, "no_match")),
                           config={"mode": "shadow"})
    assert out.action == "inject"
    assert out.would_skip is False
    assert out.would_keep_count == 1
    assert out.inject_records == [user]


def test_stale_conflict_skips_even_without_abstain_flag():
    records = [_rec("knowledge")]
    ev = {"sufficiency": 0.7013, "abstain_recommended": False,
          "reason": "stale_conflict", "support_ids": ["k1"]}
    out = decide_injection(_result(records, ev), config={"mode": "enforce"})
    assert out.action == "skip"
    assert out.would_skip is True
    assert out.reason == "stale_conflict"


def test_log_injection_gate_fields_and_no_content(caplog):
    import logging as _logging
    from core.injection_gate import log_injection_gate
    records = [_rec("knowledge", content="SUPER SECRET MEMORY CONTENT")]
    out = decide_injection(_result(records, _ev(True, "low_coverage")),
                           config={"mode": "shadow"})
    with caplog.at_level(_logging.INFO, logger="InjectionGate"):
        log_injection_gate(out, client="claude-code")
    msg = caplog.records[-1].getMessage()
    assert "event=injection_gate" in msg
    assert "candidate_count=1" in msg
    assert "would_skip=True" in msg
    assert "SUPER SECRET" not in msg


def test_gate_validation_and_runtime_override(tmp_path, monkeypatch):
    import core.config_manager as cm_mod
    cfg_file = tmp_path / "cfg.yaml"
    cfg_file.write_text(
        "retrieval:\n  injection_gate:\n    mode: invalid_mode\n"
        "    skip_reasons: [bogus, no_match]\n    gate_sources: [knowledge, bogus]\n",
        encoding="utf-8")
    cm = cm_mod.ConfigManager(config_path=str(cfg_file))
    gate = cm.get_section("retrieval")["injection_gate"]
    # Invalid mode falls back to the FALLBACK default; invalid list entries
    # do not disable the gate (decide_injection filters them).
    assert gate["mode"] == "shadow"
    assert "bogus" in gate["skip_reasons"]
    cm.set_runtime("retrieval.injection_gate.mode", "enforce")
    gate2 = cm.get_section("retrieval")["injection_gate"]
    assert gate2["mode"] == "enforce"
    # explicit flat nested runtime override should also work
    cm.set_runtime("retrieval.injection_gate.skip_reasons", ["no_match"])
    assert cm.get_section("retrieval")["injection_gate"]["skip_reasons"] == ["no_match"]
