"""Hook and Hermes prefetch integration tests for the injection gate."""

from types import SimpleNamespace

import adapters.hooks_api as hooks_api
from adapters.hermes_provider import EchomindMemoryProvider


def _rec(source="knowledge", content="release train leaves Friday"):
    return SimpleNamespace(
        source=source, content=content, trust_score=0.8,
        metadata={"id": f"{source}-1"})


def _result(records, evidence):
    return {
        "retrieved_memories": records,
        "evidence": evidence,
        "user": {"preferences": {"response_style": "concise"}},
    }


def _ev(abstain, reason, suff=0.2):
    return {
        "sufficiency": suff,
        "abstain_recommended": abstain,
        "reason": reason,
        "support_ids": ["knowledge-1"],
    }


def _gate_cfg(mode):
    return {
        "mode": mode,
        "skip_reasons": ["no_match", "low_coverage", "stale_conflict"],
        "gate_sources": ["knowledge", "experience", "research"],
    }


class _Agent:
    def __init__(self, result):
        self._result = result

    def retrieve_for_task(self, **_kwargs):
        return self._result

    def memory_briefing(self, *_args, **_kwargs):
        return [{"source": "user", "content": "response_style=concise"}]


class _Cfg:
    def __init__(self, mode):
        self._gate = _gate_cfg(mode)

    def get_section(self, name):
        if name == "retrieval":
            return {"injection_gate": self._gate}
        return {}


def test_hook_enforce_skips_when_no_match(monkeypatch):
    result = _result([_rec("knowledge")], _ev(True, "no_match"))
    monkeypatch.setattr(hooks_api, "_injection_gate_cfg", lambda: _gate_cfg("enforce"))
    text, count = hooks_api._recall_block(
        _Agent(result), "unrelated question", "u", "default", "p", "s", "claude-code")
    assert text == ""
    assert count == 0


def test_hook_shadow_still_injects(monkeypatch):
    result = _result([_rec("knowledge")], _ev(True, "low_coverage"))
    monkeypatch.setattr(hooks_api, "_injection_gate_cfg", lambda: _gate_cfg("shadow"))
    text, count = hooks_api._recall_block(
        _Agent(result), "release train?", "u", "default", "p", "s", "claude-code")
    assert "release train leaves Friday" in text
    assert count == 1


def test_hook_briefing_is_not_gated(monkeypatch):
    monkeypatch.setattr(hooks_api, "_injection_gate_cfg", lambda: _gate_cfg("enforce"))
    text, count = hooks_api._briefing_block(
        _Agent(_result([], _ev(True, "no_match"))),
        "u", "default", "p")
    assert "response_style=concise" in text
    assert count == 1


def test_hook_gate_failure_falls_back_to_legacy(monkeypatch):
    result = _result([_rec("knowledge")], _ev(True, "no_match"))
    monkeypatch.setattr(hooks_api, "_injection_gate_cfg",
                        lambda: (_ for _ in ()).throw(RuntimeError("gate boom")))
    text, count = hooks_api._recall_block(
        _Agent(result), "release train?", "u", "default", "p", "s", "claude-code")
    assert "release train leaves Friday" in text
    assert count == 1


def test_hermes_prefetch_enforce_skip_returns_empty():
    provider = object.__new__(EchomindMemoryProvider)
    provider._skip_writes = False
    provider._agent = _Agent(_result([_rec("knowledge")], _ev(True, "no_match")))
    provider._user_id = "u"
    provider._project_id = "p"
    provider._session_id = "s"
    provider._profile = "default"
    provider._last_recall_count = 1
    provider._agent.cfg = _Cfg("enforce")
    assert provider.prefetch("unrelated", "s") == ""
    assert provider._last_recall_count == 0


def test_hermes_prefetch_shadow_still_formats():
    provider = object.__new__(EchomindMemoryProvider)
    provider._skip_writes = False
    provider._agent = _Agent(_result([_rec("knowledge")], _ev(True, "low_coverage")))
    provider._agent.cfg = _Cfg("shadow")
    provider._user_id = "u"
    provider._project_id = "p"
    provider._session_id = "s"
    provider._profile = "default"
    provider._last_recall_count = 0
    text = provider.prefetch("release train?", "s")
    assert "<memory-context>" in text
    assert "release train leaves Friday" in text
    assert provider._last_recall_count == 1


def test_hermes_partial_gate_drops_stale_evidence_and_caps_count():
    keep = _rec("user", "prefs only")
    drop = _rec("knowledge", "dropped knowledge")
    result = _result([drop, keep], _ev(True, "low_coverage"))
    provider = object.__new__(EchomindMemoryProvider)
    provider._skip_writes = False
    provider._agent = _Agent(result)
    provider._agent.cfg = _Cfg("enforce")
    provider._user_id = "u"
    provider._project_id = "p"
    provider._session_id = "s"
    provider._profile = "default"
    provider._last_recall_count = 0
    text = provider.prefetch("q", "s")
    assert "prefs only" in text
    assert "dropped knowledge" not in text
    assert "support_ids" not in text  # original evidence block not leaked
    assert provider._last_recall_count == 1

    many = [_rec("knowledge", f"mem {i}") for i in range(8)]
    provider2 = object.__new__(EchomindMemoryProvider)
    provider2._skip_writes = False
    provider2._agent = _Agent(_result(many, _ev(False, "strong", 0.9)))
    provider2._agent.cfg = _Cfg("enforce")
    provider2._user_id = "u"
    provider2._project_id = "p"
    provider2._session_id = "s"
    provider2._profile = "default"
    provider2._last_recall_count = 0
    text2 = provider2.prefetch("q", "s")
    assert text2.count("\n- [") == 5
    assert provider2._last_recall_count == 5


def test_hermes_empty_query_does_not_inject():
    result = _result([_rec("user", "prefs only")], _ev(True, "no_match"))
    provider = object.__new__(EchomindMemoryProvider)
    provider._skip_writes = False
    provider._agent = _Agent(result)
    provider._agent.cfg = _Cfg("enforce")
    provider._user_id = "u"
    provider._project_id = "p"
    provider._session_id = "s"
    provider._profile = "default"
    provider._last_recall_count = 3
    assert provider.prefetch("", "s") == ""
    assert provider._last_recall_count == 0
    assert provider.prefetch("   ", "s") == ""


def test_hook_uses_agent_cfg_and_opencode_end_to_end(monkeypatch):
    import adapters.hooks_api as ha

    class Cfg:
        def __init__(self, mode):
            self.gate = {"mode": mode, "skip_reasons": ["no_match"],
                         "gate_sources": ["knowledge"]}

        def get_section(self, name):
            return {"injection_gate": self.gate} if name == "retrieval" else {}

    result = _result([_rec("knowledge")], _ev(True, "no_match"))
    agent = _Agent(result)
    agent.cfg = Cfg("enforce")
    # _injection_gate_cfg() with agent must prefer agent.cfg even when the
    # global config says shadow/off.
    assert ha._injection_gate_cfg(agent)["mode"] == "enforce"
    out = ha.handle_opencode_hook(agent, {
        "action": "recall", "query": "unrelated", "user_id": "u",
        "project": "p", "session_id": "s"})
    assert out["context"] == ""
    assert out["count"] == 0

    out_claude = ha.handle_claude_hook(agent, {
        "hook_event_name": "UserPromptSubmit", "prompt": "unrelated",
        "user_id": "u", "project": "p", "session_id": "s"})
    assert out_claude == {}
