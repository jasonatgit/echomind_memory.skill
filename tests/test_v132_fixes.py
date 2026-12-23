"""v1.3.2 audit follow-up regression tests (V132-H-1..H-8, M-1..M-8)."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest


# ── H-5 / M-7: secret redaction completeness ─────────────────────────────

def test_redact_json_basic_and_escaped_quotes():
    from core.privacy import redact_secrets, REDACTED
    samples = [
        '{"api_key": "supersecretvalue", "ok": 1}',
        'password=\\"hunter2secret\\"',
        '"password\\": \\"hunter2secret\\"',
        "Authorization: Basic dXNlcjpwYXNzd29yZA==",
        "-----BEGIN RSA PRIVATE KEY-----\nMIIEow\n-----END RSA PRIVATE KEY-----",
    ]
    for s in samples:
        out = redact_secrets(s)
        assert REDACTED in out, f"not redacted: {s!r} -> {out!r}"
        for needle in ("supersecretvalue", "hunter2secret", "dXNlcjpwYXNzd29yZA=="):
            assert needle not in out


def test_redact_preserves_non_secret_token_identifiers():
    from core.privacy import redact_secrets
    for plain in (
        "max_tokens: 1500",
        "token_count = 1500",
        "tokenizer = 'cl100k'",
        "input_tokens: 2000",
        "prefill_token_limit=4096",
        "def sort_list(items: list[int]) -> list[int]: return sorted(items)",
    ):
        assert redact_secrets(plain) == plain


def test_transcript_text_block_and_context_memory_are_redacted(memory_agent, tmp_path):
    from adapters.hooks_api import handle_claude_hook
    transcript = tmp_path / "full.jsonl"
    lines = [
        {"type": "user", "message": {"role": "user", "content": "use api_key=sk-supersecret12345"}},
        {"type": "assistant", "message": {"role": "assistant", "content": [
            {"type": "text", "text": "calling with token: supersecretvalue"},
            {"type": "tool_use", "id": "tu1", "name": "Write",
             "input": {"content": 'password=\\"hunter2secret\\"'}},
        ]}},
        {"type": "user", "message": {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": "tu1",
             "content": '{"api_key": "supersecretvalue", "password": "hunter2secret"}'},
        ]}},
    ]
    transcript.write_text("\n".join(json.dumps(x) for x in lines), encoding="utf-8")
    handle_claude_hook(memory_agent, {
        "hook_event_name": "Stop", "session_id": "s-redact2",
        "cwd": "/tmp/proj", "user_id": "u-redact2",
        "transcript_path": str(transcript),
    })
    db = memory_agent.db
    tr_rows = db._conn.execute(
        "SELECT messages FROM session_transcripts WHERE user_id='u-redact2'").fetchall()
    assert tr_rows
    blob = tr_rows[0]["messages"]
    for secret in ("sk-supersecret12345", "supersecretvalue", "hunter2secret"):
        assert secret not in blob
    ctx_rows = db._conn.execute(
        "SELECT messages FROM context_memory WHERE user_id='u-redact2'").fetchall()
    assert ctx_rows
    ctx_blob = " ".join(r["messages"] for r in ctx_rows)
    assert "sk-supersecret12345" not in ctx_blob
    assert "supersecretvalue" not in ctx_blob


def test_hook_uses_agent_cfg_for_redaction_and_transcript_limits():
    from adapters import hooks_api as ha

    class _Cfg:
        def get(self, section, key, default=None):
            if section == "hooks":
                return {"redact_secrets": False, "transcript_max_messages": 3}.get(key, default)
            return default

    calls = {}

    class _Agent:
        cfg = _Cfg()
        db = None

        def store(self, **kwargs):
            calls.update(kwargs)
            return True

    ha._store_messages(
        _Agent(), client="opencode", user_id="u", profile="default",
        project="p", session_id="s",
        messages=[{"role": "user", "content": "token=sk-abcdef1234567890"}],
        extract_knowledge=False)
    # Per-agent config disables redaction.
    assert "sk-abcdef1234567890" in calls["context"][0]["content"]


# ── H-2 / H-3 / H-8 / M-3 / M-4: aux FTS semantics ───────────────────────

def test_aux_fts_strict_tenant_no_default_leak(tmp_db_path):
    from core.storage.sqlite_store import SqliteStore
    store = SqliteStore(db_path=tmp_db_path)
    store.connect()
    store.ensure_tables()

    store.save_experience("default", "coding", True, [], "DEFAULT USER private experience",
                          experience_id="exp-default", project="pa", profile="default")
    store.save_task("default", "tdef", "DEFAULT USER private task", "completed", [],
                    project="pa", profile="default")
    store.save_research_paper("rdef", "DEFAULT USER private paper", ["A"], 2026, "arXiv",
                              "DEFAULT USER research", ["memory"], "general", "theory",
                              [], 0.8, {}, "pa", "default", "default")
    store.save_research_note("ndef", "default", "Default note", "DEFAULT USER note body",
                             [], [], "pa", "default")
    store.save_transcript("tr-default", "default", [{"role": "user", "content": "DEFAULT USER transcript"}],
                          project="pa", profile="default")

    assert store.search_experience_fts("private experience", user_id="alice", project="pa", profile="default") == []
    assert store.search_task_fts("private task", user_id="alice", project="pa", profile="default") == []
    assert store.search_research_fts("private paper", user_id="alice", project="pa", profile="default") == []
    assert store.search_notes_fts("note body", user_id="alice", project="pa", profile="default") == []
    assert store.search_transcripts("default user transcript", user_id="alice", project="pa") == []
    # Owner still sees its own rows.
    assert [r["id"] for r in store.search_experience_fts(
        "private experience", user_id="default", project="pa", profile="default")] == ["exp-default"]
    store.close()


def test_task_research_notes_fts_include_origin_fields(tmp_db_path):
    from core.storage.sqlite_store import SqliteStore
    store = SqliteStore(db_path=tmp_db_path)
    store.connect()
    store.ensure_tables()
    store.save_task("uo", "to", "origin task alpha", "completed", [],
                    project="p", profile="default",
                    origin_platform="hermes", origin_client="claude-code")
    store.save_research_paper("ro", "Origin paper alpha", ["A"], 2026, "arXiv",
                              "abstract", ["memory"], "general", "theory", [], 0.8, {},
                              "p", "uo", "default",
                              origin_platform="hermes", origin_client="claude-code")
    store.save_research_note("no", "uo", "Origin note", "origin note alpha",
                             [], [], "p", "default")
    t = store.search_task_fts("origin task", user_id="uo", project="p", profile="default")
    assert t and t[0]["origin_platform"] == "hermes" and t[0]["origin_client"] == "claude-code"
    r = store.search_research_fts("origin paper", user_id="uo", project="p", profile="default")
    assert r and r[0]["origin_platform"] == "hermes" and r[0]["origin_client"] == "claude-code"
    n = store.search_notes_fts("origin note", user_id="uo", project="p", profile="default")
    assert n and "origin_platform" in n[0] and "origin_client" in n[0]
    store.close()


def test_transcripts_merge_like_and_strict_project(tmp_db_path):
    from core.storage.sqlite_store import SqliteStore
    store = SqliteStore(db_path=tmp_db_path)
    store.connect()
    store.ensure_tables()
    store.save_transcript("s1", "alice", [{"role": "user", "content": "alpha token thing"}],
                          project="p1", profile="default")
    store.save_transcript("s2", "alice", [{"role": "user", "content": "alpha_beta_gamma joined"}],
                          project="p1", profile="default")
    store.save_transcript("s-empty", "alice", [{"role": "user", "content": "LEGACY NOTE alpha"}],
                          project="", profile="default")
    rows = store.search_transcripts("alpha", user_id="alice", project="p1", limit=5)
    ids = [r["session_id"] for r in rows]
    assert "s1" in ids and "s2" in ids, f"LIKE supplement missing: {ids}"
    assert "s-empty" not in ids, "empty-project row leaked across project boundary"
    # FTS disabled path still returns LIKE matches.
    store._fts_enabled = False
    rows2 = store.search_transcripts("alpha_beta_gamma", user_id="alice", project="p1", limit=5)
    assert [r["session_id"] for r in rows2] == ["s2"]
    store.close()


def test_retrieve_integrates_research_notes_and_dedups_task_history(memory_agent, monkeypatch):
    db = memory_agent.db
    db.save_research_note("n-db", "u-int", "Unique Note Topic",
                          "unique_note_body_alpha about caching", [], [], "p-int", "default")
    features = {"has_history": True, "task_type": "general",
                "research_domain": "general", "language": "en", "requires_research": True}
    monkeypatch.setattr(memory_agent, "_extract_task_features", lambda s: dict(features))
    out = memory_agent.retrieve_for_task(
        "unique_note_body_alpha caching", user_id="u-int", project="p-int",
        profile="default", max_results=8)
    note_ids = {r.get("id") for r in out["raw_memory_sources"].get("notes", [])}
    assert "n-db" in note_ids
    assert any(m.source == "notes" for m in out["working_memory"])

    # Task history: the same task stored once must not duplicate via FTS+legacy.
    memory_agent.store("u-td", "task-dup-1", [{"role": "user", "content": "task body"}],
                       "completed", False, extract_knowledge=False, project="p-td")
    out2 = memory_agent.retrieve_for_task(
        "task-dup-1", user_id="u-td", project="p-td", profile="default",
        max_results=8)
    th = out2["raw_memory_sources"].get("task_history", [])
    ids = [r.get("task_id") or r.get("id") for r in th]
    assert ids.count("task-dup-1") <= 1, f"duplicate task_history entries: {th}"


# ── H-7: save_knowledge_batch intra-batch validation ─────────────────────

def test_save_knowledge_batch_rejects_intra_batch_cross_user_and_dedups(memory_agent):
    db = memory_agent.db
    row_a = {"knowledge_id": "dup-id", "domain": "general", "content": "a",
             "metadata": {}, "user_id": "u1", "project": "p", "profile": "default"}
    row_b = dict(row_a, content="b", user_id="u2")
    with pytest.raises(ValueError):
        db.save_knowledge_batch([row_a, row_b])
    cnt = db._conn.execute(
        "SELECT COUNT(*) FROM knowledge_memory WHERE id='dup-id'").fetchone()[0]
    assert cnt == 0
    # Same owner duplicate collapses (last wins) and recount is truthful.
    n = db.save_knowledge_batch([row_a, dict(row_a, content="a2", user_id="u1")])
    assert n == 1
    got = db._conn.execute(
        "SELECT content FROM knowledge_memory WHERE id='dup-id'").fetchone()[0]
    assert got == "a2"


# ── H-1 / H-4 / M-5: reflection engine contract, gate, trace ─────────────

class _E:
    def __init__(self, eid="e1", acc=3, uid="u1"):
        self.id = eid
        self.user_id = uid
        self.metadata = {"access_count": acc}


class _KA:
    def __init__(self, entries=None):
        self.store = {e.id: e for e in (entries or [])}
        self.added = []

    def add_document(self, content, metadata, entry_id=None):
        self.added.append(content)
        return f"k{len(self.added)}"


class _UA:
    def __init__(self):
        self.saved = []

    def update(self, *a, **kw):
        self.saved.append((a, kw))


class _Agent:
    def __init__(self, entries=None):
        self.knowledge_agent = _KA(entries)
        self.user_agent = _UA()
        self.persisted = []

    def store_reflection_knowledge(self, user_id, items, **kw):
        self.persisted.extend(items)
        return True


class _GateStore:
    def __init__(self, paired=None):
        self.paired = paired
        self.saved = []

    def get_gate_paired_samples(self, user_id):
        return self.paired

    def save_reflection(self, data):
        self.saved.append(data)


def test_reflection_engine_exposes_required_contract_features():
    import core.reflective_agent as ra
    import core._reflective_fallback as fb
    assert ra._REQUIRED_ENGINE_FEATURES.issubset(set(fb._REFLECTION_ENGINE_FEATURES))
    assert ra._engine_supports_current_contract(fb) is True
    assert ra._engine_supports_current_contract(SimpleNamespace()) is False
    assert ra._engine is fb  # pytest env / stale artifact falls back


def test_reflection_output_retains_gate_and_trace_fields():
    from core.models.reflection import ReflectionOutput
    out = ReflectionOutput(
        key_insights=["i"], confidence=0.9,
        gate={"accept": False, "status": "shadow"},
        trace_used=True,
        retrieval_traces=[{"session_id": "s1", "trace": {"query": "q"}}],
    )
    dumped = out.model_dump()
    assert dumped["gate"] == {"accept": False, "status": "shadow"}
    assert dumped["trace_used"] is True
    assert dumped["retrieval_traces"][0]["session_id"] == "s1"


def test_reflection_gate_enforce_blocks_knowledge_but_keeps_rest():
    from core._reflective_fallback import _process_reflection
    agent = _Agent([_E("e1", 3), _E("e2", 4)])
    store = _GateStore(paired=({"e1": 0.8, "e2": 0.8}, {"e1": 0.1, "e2": 0.1}))
    rc = [{"id": "r1", "project": "p", "profile": "default",
           "session_id": "s1", "trace": {"query": "q", "retrieved": []}}]
    out = _process_reflection(
        {"key_insights": ["insight"], "new_knowledge": ["fact"],
         "procedural_rules": ["rule"], "user_preferences": ["style=short"],
         "confidence": 0.9},
        rc, "u1", "http",
        {"gate_enabled": True, "gate_mode": "enforce", "gate_enforce": True,
         "gate_reg_cap": 1, "min_confidence": 0.0},
        store, agent)
    assert out is not None
    gate = out["gate"]
    assert gate["enforced"] is True and gate["accept"] is False
    assert gate["blocked_knowledge"] is True
    assert out["new_knowledge"] == []
    assert out["procedural_rules"] == []
    assert gate["blocked_items"]["new_knowledge"] == ["fact"]
    assert gate["blocked_items"]["procedural_rules"] == ["rule"]
    # Gate-governed knowledge writes are blocked; insight/preferences survive.
    assert agent.knowledge_agent.added == ["insight"]
    assert agent.persisted == ["insight"]
    assert agent.user_agent.saved
    # Trace + gate observability persisted in reflection meta.
    assert store.saved
    meta = store.saved[0]["meta"]
    assert meta["trace_used"] is True
    assert meta["gate"]["enforced"] is True
    assert meta["gate"]["blocked_items"]["new_knowledge"] == ["fact"]
    assert store.saved[0]["reflection"]["new_knowledge"] == []
    assert store.saved[0]["reflection"]["procedural_rules"] == []
    assert out["retrieval_traces"][0]["session_id"] == "s1"


def test_reflection_gate_enforce_without_paired_samples_reports_insufficient():
    from core._reflective_fallback import _process_reflection
    agent = _Agent([_E("e1", 3), _E("e2", 4)])
    store = _GateStore(paired=None)
    out = _process_reflection(
        {"key_insights": ["i"], "new_knowledge": ["f"], "confidence": 0.9},
        [{"id": "r1"}], "u1", "http",
        {"gate_enabled": True, "gate_mode": "enforce", "gate_enforce": True,
         "min_confidence": 0.0},
        store, agent)
    assert out["gate"]["status"] == "insufficient"
    assert out["gate"]["mode"] == "enforce"
    assert agent.knowledge_agent.added == ["i", "f"], "abstain must not block merge"


def test_get_recent_episodic_attaches_task_id_trace(memory_agent):
    from core.storage.sqlite_store import stable_memory_key
    db = memory_agent.db
    db.save_task("u-tasktr", "taskid-1", "Task trace", "completed", [],
                 metadata={"task_id": "taskid-1"}, project="p")
    trace = {"schema": "trace-v1", "query": "task scoped trace",
             "retrieved": [], "retrieved_counts_by_source": {}, "top_n": 0,
             "captured_at": "2026-12-19T00:00:00"}
    db._conn.execute(
        "INSERT INTO context_memory (session_id, user_id, messages, platform, project, profile, trace) "
        "VALUES (?, ?, '[]', 'mcp', 'p', 'default', ?)",
        (stable_memory_key("u-tasktr", "taskid-1:trace"), "u-tasktr", json.dumps(trace)))
    db._conn.commit()
    recs = db.get_recent_episodic("u-tasktr", count=5)
    assert recs and recs[0].get("trace", {}).get("query") == "task scoped trace"
    assert recs[0].get("task_id") == "taskid-1"
    assert db.get_recent_episodic("other-user", count=5) == []


# ── M-1 / M-2 / M-6: RL window, stopwords, LLM config/breaker ────────────

def test_near_dup_tokens_drop_stopwords():
    from core.retrieval.near_dup import _tokens
    toks = _tokens("the release train is a good one")
    for sw in ("the", "is", "a"):
        assert sw not in toks
    assert {"release", "train", "good", "one"} <= set(toks)


def test_llm_config_honors_zero_values():
    from core.llm_client import LLMClient
    c = LLMClient({
        "provider": "openai_compatible", "endpoint": "http://127.0.0.1:9/v1",
        "model": "m", "retry_attempts": 1, "retry_base_sleep": 0,
        "retry_max_sleep": 0, "circuit_fail_threshold": 2,
        "circuit_cooldown_s": 0,
    })
    assert c._retry_base_sleep == 0.0
    assert c._retry_max_sleep == 0.0
    assert c._circuit_cooldown_s == 0.0


def test_llm_circuit_half_open_recovers_after_cooldown(monkeypatch):
    import sys
    import core.llm_client as mod

    calls = {"n": 0}

    class _Resp:
        status_code = 200
        headers = {}

        def json(self):
            return {"choices": [{"message": {"content": "ok"}}]}

        def raise_for_status(self):
            return None

    def fake_post(*a, **kw):
        calls["n"] += 1
        return _Resp()

    rmod = type("R", (), {"post": staticmethod(fake_post), "HTTPError": Exception,
                          "Timeout": Exception, "ConnectionError": Exception})
    monkeypatch.setitem(sys.modules, "requests", rmod)
    client = mod.LLMClient({
        "provider": "openai_compatible", "endpoint": "http://127.0.0.1:9/v1",
        "api_key": "k", "model": "m", "retry_attempts": 1,
        "circuit_fail_threshold": 2, "circuit_cooldown_s": 0.0,
    })
    # Simulate an open circuit whose cooldown already elapsed.
    client._consecutive_failures = 2
    client._circuit_open_until = mod.time.monotonic() - 0.01
    assert client.chat("hi") == "ok"
    assert calls["n"] == 1
    assert client._consecutive_failures == 0
    assert client._circuit_open_until == 0.0
