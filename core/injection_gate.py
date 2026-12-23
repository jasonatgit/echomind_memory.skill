"""Deterministic policy gate for automatic memory injection.

This module sits between ``retrieve_for_task()`` and the client-facing
formatters used by Claude Code/OpenCode hooks and Hermes prefetch. It is a
pure function: no database access, no LLM calls, no global state mutation.

The gate is intentionally conservative:
- ``off`` preserves the legacy inject-everything behavior.
- ``shadow`` computes the gate decision but still injects the original list.
- ``enforce`` drops gated sources when ``evidence.abstain_recommended`` is
  true and its reason is in ``skip_reasons``.

``evidence`` currently covers knowledge/experience/research only, so user and
context records are pass-through by default; gating those sources requires an
explicit ``gate_sources`` configuration change.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

logger = logging.getLogger("InjectionGate")

DEFAULT_SKIP_REASONS = ("no_match", "low_coverage", "stale_conflict")
DEFAULT_GATE_SOURCES = ("knowledge", "experience", "research", "notes")
VALID_MODES = ("off", "shadow", "enforce")
VALID_SKIP_REASONS = {"no_match", "low_coverage", "stale_conflict"}
VALID_GATE_SOURCES = {
    "knowledge", "experience", "research", "notes", "user", "context",
    "task_progress", "task_history",
}


@dataclass(frozen=True)
class InjectionGateDecision:
    mode: str
    action: str                 # "inject" | "skip"
    reason: str
    would_skip: bool
    inject_records: list
    candidate_count: int
    would_keep_count: int
    evidence: dict


def _normalize_mode(value: Any) -> str:
    # YAML 1.1 parses unquoted off/no as boolean False (and on/yes as True).
    # Treat False as explicit "off" so a rollback written as ``mode: off``
    # actually disables the gate instead of silently falling back to shadow.
    if value is False:
        return "off"
    if value is True:
        logger.warning("injection_gate: boolean mode %r treated as invalid; "
                       "falling back to shadow", value)
        return "shadow"
    mode = str(value or "shadow").strip().lower()
    if mode in VALID_MODES:
        return mode
    logger.warning("injection_gate: invalid mode %r; falling back to shadow", value)
    return "shadow"


def _normalize_values(value: Any, default: tuple[str, ...],
                      valid: set[str] | None = None) -> tuple[str, ...]:
    if value is None:
        return default
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, (list, tuple, set)):
        return default
    out = []
    for item in value:
        text = str(item or "").strip().lower()
        if not text:
            continue
        if valid is not None and text not in valid:
            logger.warning("injection_gate: ignoring invalid value %r", item)
            continue
        if text not in out:
            out.append(text)
    return tuple(out) if out else default


def _source(record: Any) -> str:
    if isinstance(record, dict):
        return str(record.get("source") or "").casefold()
    return str(getattr(record, "source", "") or "").casefold()


def decide_injection(result: Any, *, config: dict | None = None,
                     mode: str | None = None,
                     skip_reasons: tuple[str, ...] | None = None,
                     gate_sources: tuple[str, ...] | None = None) -> InjectionGateDecision:
    """Return the effective injection action for one retrieval result.

    ``config`` is the preferred form (dict from
    ``retrieval.injection_gate``); explicit keyword arguments override it for
    direct callers.
    """
    cfg = config if isinstance(config, dict) else {}
    raw_mode = mode if mode is not None else cfg.get("mode", "shadow")
    mode_norm = _normalize_mode(raw_mode)
    raw_skip = skip_reasons if skip_reasons is not None else cfg.get("skip_reasons")
    raw_sources = gate_sources if gate_sources is not None else cfg.get("gate_sources")
    skip_set = set(_normalize_values(raw_skip, DEFAULT_SKIP_REASONS,
                                     VALID_SKIP_REASONS))
    gate_sources_set = set(_normalize_values(raw_sources, DEFAULT_GATE_SOURCES,
                                             VALID_GATE_SOURCES))

    if not isinstance(result, dict):
        result = {}
    records = list(result.get("retrieved_memories") or [])
    evidence = result.get("evidence")
    if not isinstance(evidence, dict):
        evidence = {}
    candidate_count = len(records)

    if not records:
        # Preserve legacy behavior in off/shadow (Hermes may still surface
        # evidence diagnostics); enforce is the only mode that actively skips.
        return InjectionGateDecision(
            mode=mode_norm, action="skip" if mode_norm == "enforce" else "inject",
            reason="no_candidates", would_skip=False, inject_records=[],
            candidate_count=0, would_keep_count=0, evidence=evidence)

    if mode_norm == "off":
        return InjectionGateDecision(
            mode=mode_norm, action="inject", reason="gate_off", would_skip=False,
            inject_records=records, candidate_count=candidate_count,
            would_keep_count=candidate_count, evidence=evidence)

    if not evidence:
        return InjectionGateDecision(
            mode=mode_norm, action="inject", reason="evidence_unavailable",
            would_skip=False, inject_records=records,
            candidate_count=candidate_count,
            would_keep_count=candidate_count, evidence=evidence)

    abstain = bool(evidence.get("abstain_recommended", False))
    reason = str(evidence.get("reason") or
                 ("low_coverage" if abstain else "strong"))
    gated_records = [r for r in records if _source(r) in gate_sources_set]
    # stale_conflict is a conflict/expiry risk independent of coverage
    # sufficiency; other reasons trigger only when the evidence signal
    # recommends abstaining.
    reason_gated = (abstain or reason.casefold() == "stale_conflict")
    would_skip = (reason_gated and reason.casefold() in skip_set
                  and bool(gated_records))

    if would_skip:
        pass_through = [r for r in records if _source(r) not in gate_sources_set]
    else:
        pass_through = records

    if mode_norm == "shadow":
        return InjectionGateDecision(
            mode=mode_norm, action="inject", reason=reason, would_skip=would_skip,
            inject_records=records, candidate_count=candidate_count,
            would_keep_count=len(pass_through), evidence=evidence)

    # enforce
    if not would_skip:
        return InjectionGateDecision(
            mode=mode_norm, action="inject", reason=reason, would_skip=False,
            inject_records=records, candidate_count=candidate_count,
            would_keep_count=candidate_count, evidence=evidence)
    if pass_through:
        return InjectionGateDecision(
            mode=mode_norm, action="inject", reason=reason, would_skip=True,
            inject_records=pass_through, candidate_count=candidate_count,
            would_keep_count=len(pass_through), evidence=evidence)
    return InjectionGateDecision(
        mode=mode_norm, action="skip", reason=reason, would_skip=True,
        inject_records=[], candidate_count=candidate_count,
        would_keep_count=0, evidence=evidence)


def log_injection_gate(decision: InjectionGateDecision, *, client: str) -> None:
    """Log a gate decision without query text, memory content, or secrets."""
    if decision.mode == "off":
        return
    evidence = decision.evidence if isinstance(decision.evidence, dict) else {}
    try:
        suff = f"{float(evidence.get('sufficiency', 0.0)):.4f}"
    except (TypeError, ValueError):
        suff = "0.0000"
    logger.info(
        "event=injection_gate client=%s mode=%s action=%s would_skip=%s "
        "reason=%s candidate_count=%d inject_count=%d would_keep_count=%d "
        "sufficiency=%s",
        client, decision.mode, decision.action, decision.would_skip,
        decision.reason, decision.candidate_count, len(decision.inject_records),
        decision.would_keep_count, suff)
