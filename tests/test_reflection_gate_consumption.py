"""Regression: enabling the reflection gate must not discard the reflection.

The admission gate answers one question — "should this reflection's derived
knowledge be merged into the store?" — but an earlier version returned the
output early whenever there was no evidence to gate on. That early return
skipped the entire "consume the reflection" block below it, so turning the
gate ON made reflections vanish: no semantic merge, no preference update, and
nothing persisted to SQLite.

Abstaining on ADMISSION and DISCARDING the reflection are different decisions.
This test pins the difference so the early return cannot come back.
"""

from __future__ import annotations

from core._reflective_fallback import _process_reflection


class _FakeKnowledgeAgent:
    def __init__(self):
        self.added = []

    def add_document(self, content, metadata, entry_id=None):
        self.added.append(content)
        return f"k{len(self.added)}"


class _FakeUserAgent:
    def __init__(self):
        self.saved = []

    def update_preferences(self, *a, **kw):
        self.saved.append((a, kw))


class _FakeMemoryAgent:
    def __init__(self):
        self.knowledge_agent = _FakeKnowledgeAgent()
        self.user_agent = _FakeUserAgent()
        self.persisted = []

    def store_reflection_knowledge(self, user_id, items, **kw):
        self.persisted.extend(items)
        return True


class _FakeStore:
    """Empty hit history: no observed entries, so the gate must abstain."""

    def get_hit_history(self, *a, **kw):
        return []


CONFIG = {"gate_enabled": True, "min_confidence": 0.0}


OUTPUT = {
    "key_insights": ["the build is reproducible from tag v1.3.0"],
    "new_knowledge": ["chunking applies at store time"],
    "procedural_rules": [],
    "user_preferences": [],
    "importance_scores": {},
    "confidence": 0.9,
}


def _run():
    agent = _FakeMemoryAgent()
    store = _FakeStore()
    result = _process_reflection(
        OUTPUT.copy(),
        [{"id": "r1", "project": "p", "profile": "eval"}],
        "u1", "http", CONFIG, store, agent,
    )
    return agent, result


def test_gate_abstains_without_evidence():
    _, result = _run()
    assert result is not None, "reflection was discarded instead of consumed"
    gate = result.get("gate") or {}
    assert gate.get("accept") is False
    assert gate.get("status") == "insufficient"


def test_reflection_is_still_consumed_when_gate_abstains():
    """The point of the regression: consumption must survive abstention."""
    agent, result = _run()
    assert result is not None
    assert agent.knowledge_agent.added, (
        "no knowledge was merged — the gate's early return came back")
    assert agent.persisted, (
        "reflection knowledge was never persisted to SQLite")


def test_gate_verdict_is_reported_for_observability():
    _, result = _run()
    assert "gate" in (result or {}), "gate verdict must be visible in output"
