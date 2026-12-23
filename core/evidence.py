"""Evidence sufficiency signal for memory-augmented answers.

This is a deterministic, LLM-free heuristic. It tells clients/answerers whether
the retrieved memory is strong enough to answer, instead of forcing every
question to be answered. It is deliberately explainable; it is not a verifier.
"""

from __future__ import annotations

import re
from typing import Any, Iterable

_STOP = {
    "the", "a", "an", "and", "or", "of", "to", "in", "on", "for", "with",
    "is", "are", "was", "were", "be", "been", "being", "did", "do", "does",
    "what", "which", "who", "whom", "when", "where", "why", "how", "much",
    "many", "long", "this", "that", "these", "those", "it", "its", "my", "i",
    "you", "your", "me", "we", "our", "they", "their", "he", "she", "his",
    "her", "as", "at", "by", "from", "about", "into", "over", "after",
    "before", "if", "then", "than", "not", "no", "can", "could", "would",
    "should", "may", "might", "will", "just", "current", "currently",
}

_EVIDENCE_SOURCES = {"knowledge", "experience", "research", "notes"}


def _coverage_units(text: str) -> set[str]:
    """Tokenize text for coverage without treating a whole CJK sentence as one token.

    FTS and the heuristic tokenizer both need CJK n-grams: contiguous Chinese
    text has no spaces, so a character-run token almost never matches a
    differently segmented query. Character bigrams provide a deterministic,
    dependency-free overlap signal.
    """
    text = str(text or "").lower()
    units: set[str] = set()
    for token in re.findall(r"[a-z0-9]+", text):
        if len(token) > 1 and token not in _STOP:
            units.add(token)
    for run in re.findall(r"[\u4e00-\u9fff]+", text):
        if len(run) > 1:
            units.update(run[i:i + 2] for i in range(len(run) - 1))
    return units


def compute_evidence(query: str, records: Iterable[Any], confidence: float = 0.0,
                     threshold: float = 0.30) -> dict[str, Any]:
    """Return an explainable evidence block for retrieve_for_task.

    sufficiency = 0.50*coverage + 0.30*top importance + 0.15*diversity + 0.05*confidence
    """
    recs = [r for r in (records or [])
            if str(getattr(r, "source", "") or "").lower() in _EVIDENCE_SOURCES]
    if not recs:
        return {"sufficiency": 0.0, "coverage": 0.0, "abstain_recommended": True,
                "reason": "no_match", "support_ids": []}
    q = _coverage_units(query)
    corpus = []
    sources = set()
    support_ids = []
    stale = 0
    top_importance = 0.0
    for r in recs:
        content = getattr(r, "content", "") or ""
        meta = getattr(r, "metadata", {}) or {}
        corpus.append(content)
        sources.add(getattr(r, "source", "") or "memory")
        if isinstance(meta, dict):
            state = str(meta.get("state") or meta.get("memory_state") or "").lower()
            if state in ("stale", "archived"):
                stale += 1
            sid = meta.get("id") or getattr(r, "id", "")
            if sid:
                support_ids.append(str(sid))
        try:
            top_importance = max(top_importance, float(getattr(r, "importance", 0.0) or 0.0))
        except (TypeError, ValueError):
            pass
    coverage_units = _coverage_units(" ".join(corpus))
    coverage = (len(q & coverage_units) / len(q)) if q else 0.0
    diversity = min(1.0, len(sources) / 3.0)
    try:
        confidence = max(0.0, min(1.0, float(confidence or 0.0)))
    except (TypeError, ValueError):
        confidence = 0.0
    sufficiency = (0.50 * coverage + 0.30 * min(1.0, top_importance)
                   + 0.15 * diversity + 0.05 * confidence)
    if stale:
        sufficiency *= 0.85
    sufficiency = max(0.0, min(1.0, sufficiency))
    if not q or coverage == 0.0:
        reason = "no_match"
    elif stale and stale >= max(1, len(recs) // 2):
        reason = "stale_conflict"
    elif sufficiency < threshold:
        reason = "low_coverage"
    else:
        reason = "strong"
    return {
        "sufficiency": round(sufficiency, 4),
        "coverage": round(coverage, 4),
        "abstain_recommended": sufficiency < threshold,
        "reason": reason,
        "support_ids": support_ids[:8],
    }
