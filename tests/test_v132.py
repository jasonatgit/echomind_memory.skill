"""v1.3.2 (Phase 0) regression & new-behavior tests.

Covers:
  P0-A  LLM retry policy (no retry on permanent 4xx, honor Retry-After, circuit)
  P0-B  retrieval trace -> reflection consumer (get_recent_episodic + prompt/meta)
  P0-C  reflection gate honest shadow mode + DB-scoped entry hit scores + RL window
  P0-D  full-table FTS (experience/task/research/notes/transcripts) + CJK trigram
  P0-E  near-duplicate candidate suppression v0
  P0-F  write throughput hot-path (hash dedup, batch save, incremental cache)
  P0-G  cross-tenant isolation regressions (A/B tenants)
  P0-H  hook secret redaction + full-transcript capture
"""

from __future__ import annotations

import json

import pytest


# ═══════════════════════════════════════════════════════════════════════
# P0-A: LLM retry / Retry-After / circuit breaker
# ═══════════════════════════════════════════════════════════════════════

class _FakeResp:
    def __init__(self, status_code=200, headers=None, data=None):
        self.status_code = status_code
        self.headers = headers or {}
        self._data = data or {}

    def json(self):
        return self._data

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


def test_llm_parse_retry_after():
    from core.llm_client import LLMClient
    assert LLMClient._parse_retry_after("2") == 2.0
    assert LLMClient._parse_retry_after("1.5") == 1.5
    assert LLMClient._parse_retry_after("-1") == 0.0
    assert LLMClient._parse_retry_after("") is None
    assert LLMClient._parse_retry_after(None) is None
    assert LLMClient._parse_retry_after("not-a-date") is None


def test_llm_4xx_no_retry(monkeypatch):
    import core.llm_client as mod
    calls = {"n": 0}

    def fake_post(*a, **kw):
        calls["n"] += 1
        return _FakeResp(status_code=401)

    rmod = type("R", (), {"post": staticmethod(fake_post), "HTTPError": Exception,
                          "Timeout": Exception, "ConnectionError": Exception})
    import sys
    monkeypatch.setitem(sys.modules, "requests", rmod)

    client = mod.LLMClient({"provider": "openai_compatible",
                            "endpoint": "http://127.0.0.1:9/v1",
                            "api_key": "k", "model": "m",
                            "retry_attempts": 3, "retry_base_sleep": 0.0})
    out = client.chat("hi")
    assert out == ""
    assert calls["n"] == 1, "permanent 4xx must not be retried"


def test_llm_429_honors_retry_after(monkeypatch):
    import core.llm_client as mod
    import sys
    sleeps = []
    calls = {"n": 0}

    def fake_post(*a, **kw):
        calls["n"] += 1
        if calls["n"] == 1:
            return _FakeResp(status_code=429, headers={"Retry-After": "2"})
        return _FakeResp(status_code=200, data={
            "choices": [{"message": {"content": "ok"}}]})

    rmod = type("R", (), {"post": staticmethod(fake_post), "HTTPError": Exception,
                          "Timeout": Exception, "ConnectionError": Exception})
    monkeypatch.setitem(sys.modules, "requests", rmod)
    monkeypatch.setattr(mod.time, "sleep", lambda s: sleeps.append(s))

    client = mod.LLMClient({"provider": "openai_compatible",
                            "endpoint": "http://127.0.0.1:9/v1",
                            "api_key": "k", "model": "m",
                            "retry_attempts": 3, "retry_base_sleep": 0.5})
    out = client.chat("hi")
    assert out == "ok"
    assert calls["n"] == 2
    assert sleeps and sleeps[0] >= 2.0


def test_llm_circuit_opens_and_recovers(monkeypatch):
    import core.llm_client as mod
    import sys
    calls = {"n": 0}

    def fake_post(*a, **kw):
        calls["n"] += 1
        return _FakeResp(status_code=500)

    rmod = type("R", (), {"post": staticmethod(fake_post), "HTTPError": Exception,
                          "Timeout": Exception, "ConnectionError": Exception})
    monkeypatch.setitem(sys.modules, "requests", rmod)
    monkeypatch.setattr(mod.time, "sleep", lambda s: None)

    client = mod.LLMClient({"provider": "openai_compatible",
                            "endpoint": "http://127.0.0.1:9/v1",
                            "api_key": "k", "model": "m",
                            "retry_attempts": 1, "retry_base_sleep": 0.0,
                            "circuit_fail_threshold": 2,
                            "circuit_cooldown_s": 60.0})
    assert client.chat("a") == ""
    assert client.chat("b") == ""
    before = calls["n"]
    assert client.chat("c") == ""
    assert calls["n"] == before, "circuit open must fail fast without calls"
    client.reset_runtime_state()
    assert client.chat("d") == ""
    assert calls["n"] > before


# ═══════════════════════════════════════════════════════════════════════
# P0-B: retrieval trace -> reflection consumer
# ═══════════════════════════════════════════════════════════════════════

def test_get_recent_episodic_attaches_trace(memory_agent):
    db = memory_agent.db
    db.save_task("u-tr", "t-tr", "Trace task", "completed", [], project="p-tr")
    trace = {
        "schema": "trace-v1",
        "query": "how to configure fts",
        "retrieved": [{"id": "k1", "source": "knowledge", "importance": 0.8}],
        "retrieved_counts_by_source": {"knowledge": 1},
        "top_n": 1,
        "captured_at": "2026-12-19T00:00:00",
    }
    db._conn.execute(
        "INSERT INTO context_memory (session_id, user_id, messages, platform, project, profile, trace) "
        "VALUES (?, ?, '[]', 'mcp', 'p-tr', 'default', ?)",
        (__import__("core.storage.sqlite_store", fromlist=["stable_memory_key"]).stable_memory_key("u-tr", "s-tr:trace"),
         "u-tr", json.dumps(trace)))
    db._conn.commit()
    db._conn.execute(
        "UPDATE task_memory SET session_id='s-tr' WHERE id=?",
        (__import__("core.storage.sqlite_store", fromlist=["stable_memory_key"]).stable_memory_key("u-tr", "t-tr"),))
    db._conn.commit()
    recs = db.get_recent_episodic("u-tr", count=5)
    assert recs
    assert recs[0].get("trace", {}).get("query") == "how to configure fts"
    # other tenant must not see it
    assert db.get_recent_episodic("u-other", count=5) == []


def test_reflection_prompt_and_meta_include_trace():
    from core._reflective_fallback import _prepare_reflection_context, _process_reflection
    records = [{
        "id": "r1", "project": "p", "profile": "default",
        "content": "configure fts indexing for transcripts",
        "session_id": "s-1",
        "trace": {"query": "fts transcript search", "top_n": 2,
                  "retrieved": [{"id": "k1", "source": "knowledge"}],
                  "retrieved_counts_by_source": {"knowledge": 1}},
    }]
    prompt = _prepare_reflection_context(records)
    assert "Retrieval traces" in prompt
    assert "fts transcript search" in prompt

    class _KA:
        def add_document(self, *a, **kw):
            return "k"
    class _MA:
        knowledge_agent = _KA()
        user_agent = None
        persisted = []
        def store_reflection_knowledge(self, user_id, items, **kw):
            self.persisted.extend(items)
    class _Store:
        def save_reflection(self, data):
            self.saved = data
    store = _Store()
    out = _process_reflection(
        {"key_insights": ["insight"], "confidence": 0.9},
        records, "u1", "http", {"min_confidence": 0.5}, store, _MA())
    assert out["trace_used"] is True
    assert out["retrieval_traces"]
    assert store.saved["meta"]["trace_used"] is True
    assert store.saved["meta"]["retrieval_traces"]


# ═══════════════════════════════════════════════════════════════════════
# P0-C: reflection gate shadow mode + DB hit scores + RL window
# ═══════════════════════════════════════════════════════════════════════

class _FakeKA:
    def __init__(self):
        self.added = []
    def add_document(self, content, metadata, entry_id=None):
        self.added.append(content)
        return f"k{len(self.added)}"


class _FakeUser:
    def __init__(self):
        self.saved = []
    def update(self, *a, **kw):
        self.saved.append((a, kw))


class _FakeAgent:
    def __init__(self):
        self.knowledge_agent = _FakeKA()
        self.user_agent = _FakeUser()
        self.persisted = []
    def store_reflection_knowledge(self, user_id, items, **kw):
        self.persisted.extend(items)
        return True


class _FakeStore:
    def get_hit_history(self, *a, **kw):
        return []


def test_gate_shadow_never_discards_reflection():
    from core._reflective_fallback import _process_reflection
    agent = _FakeAgent()
    out = _process_reflection(
        {"key_insights": ["insight"], "new_knowledge": ["fact"],
         "confidence": 0.9},
        [{"id": "r1", "project": "p", "profile": "default"}],
        "u1", "http", {"gate_enabled": True, "min_confidence": 0.0},
        _FakeStore(), agent)
    assert out is not None
    gate = out.get("gate") or {}
    assert gate.get("accept") is False
    assert gate.get("status") in ("insufficient", "shadow")
    assert gate.get("mode") == "shadow"
    assert agent.knowledge_agent.added, "gate must not discard the reflection"
    assert agent.persisted


def test_gate_does_not_fake_pair_compare(monkeypatch):
    import core.learning.paired_gate as pg
    called = {"n": 0}
    def _spy(*a, **kw):
        called["n"] += 1
        return {"accept": False}
    monkeypatch.setattr(pg, "held_out_paired_gate", _spy)
    from core._reflective_fallback import _process_reflection
    # Fake store without _conn and with no paired samples -> shadow
    out = _process_reflection(
        {"key_insights": ["i"], "confidence": 0.9},
        [{"id": "r1"}], "u1", "http",
        {"gate_enabled": True, "gate_mode": "shadow", "min_confidence": 0.0},
        _FakeStore(), _FakeAgent())
    assert out["gate"]["status"] in ("insufficient", "shadow")
    assert called["n"] == 0, "must not call paired gate on identical sides"


def test_entry_hit_scores_reads_db_scoped(memory_agent):
    from core._reflective_fallback import _entry_hit_scores
    db = memory_agent.db
    db._conn.execute(
        "INSERT INTO knowledge_memory (id, domain, content, user_id, access_count, profile, project) "
        "VALUES ('k-db-1','general','x','u-a',3,'default','p'),"
        "       ('k-db-2','general','y','u-b',4,'default','p'),"
        "       ('k-db-0','general','z','u-a',0,'default','p')")
    db._conn.commit()
    scores = _entry_hit_scores(db, memory_agent, "u-a")
    assert scores.get("k-db-1") == pytest.approx(0.6)
    assert "k-db-2" not in scores, "other tenant leaked into hit scores"
    assert "k-db-0" not in scores, "unobserved (access_count=0) entries excluded"


def test_verify_improvement_observed_window_scoped(memory_agent):
    db = memory_agent.db
    db._conn.execute(
        "INSERT INTO hit_history (user_id, hit, task_type, ts) VALUES "
        "('u-w', 1, 't', '2026-12-10 00:00:00'), ('u-w', 1, 't', '2026-12-10 00:01:00')")
    db._conn.execute(
        "INSERT INTO knowledge_memory (id, domain, content, user_id, access_count, last_access_at, project, profile) "
        "VALUES "
        "('old-hit','general','a','u-w',5,'2026-01-01 00:00:00','p','default'),"
        "('future-hit','general','b','u-w',5,'2027-01-01 00:00:00','p','default'),"
        "('in-window-hit','general','c','u-w',5,'2026-12-10 00:00:30','p','default')")
    db._conn.commit()
    seen = {}
    orig = memory_agent.rl_optimizer.verify_improvement

    def _spy(hits_bool, baseline_bool, min_tasks=None, observed_count=None):
        seen["observed"] = observed_count
        return {"status": "insufficient", "n": len(hits_bool)}

    memory_agent.rl_optimizer.verify_improvement = _spy
    try:
        memory_agent._maybe_verify_improvement("u-w")
    finally:
        memory_agent.rl_optimizer.verify_improvement = orig
    # Only the in-window row counts; old and future rows are outside bounds.
    assert seen.get("observed") == 1


# ═══════════════════════════════════════════════════════════════════════
# P0-D: full-table FTS + CJK trigram
# ═══════════════════════════════════════════════════════════════════════

def test_aux_fts_all_tables_created_and_searchable(tmp_db_path):
    from core.storage.sqlite_store import SqliteStore
    store = SqliteStore(db_path=tmp_db_path)
    store.connect()
    store.ensure_tables()
    assert store._fts_enabled
    assert all(store._aux_fts_enabled.get(n) for n in
               ("experience_fts", "task_fts", "research_fts", "notes_fts", "transcripts_fts"))

    store.save_experience("ua", "coding", True, ["s1"], "Fix database migration deadlock",
                          experience_id="e-a", project="pa", profile="default")
    store.save_task("ua", "ta", "Migration troubleshooting", "completed", [],
                    project="pa", profile="default")
    store.save_research_paper("ra", "Agent Memory Systems", ["A"], 2026, "arXiv",
                              "Graph retrieval for long-term memory", ["memory"], "general",
                              "theory", ["memory"], 0.8, {}, "pa", "ua", "default")
    store.save_research_note("na", "ua", "FTS design", "trigram tokenizer helps CJK search",
                             [], ["search"], "pa", "default")
    store.save_transcript("tr-raw", "ua", [{"role": "user", "content": "hello transcript database"}],
                          project="pa", profile="default")
    # Other tenant with same terms must stay isolated.
    store.save_experience("ub", "coding", True, [], "Fix database migration deadlock",
                          experience_id="e-b", project="pa", profile="default")

    assert [r["id"] for r in store.search_experience_fts(
        "migration deadlock", user_id="ua", project="pa", profile="default")] == ["e-a"]
    assert [r["id"] for r in store.search_task_fts(
        "migration troubleshooting", user_id="ua", project="pa", profile="default")]
    assert [r["id"] for r in store.search_research_fts(
        "graph retrieval", user_id="ua", project="pa", profile="default")] == ["ra"]
    assert [r["id"] for r in store.search_notes_fts(
        "trigram", user_id="ua", project="pa", profile="default")] == ["na"]
    tr = store.search_transcripts("transcript database", user_id="ua", project="pa")
    assert len(tr) == 1 and "transcript database" in tr[0]["messages"]
    assert store.search_transcripts("transcript database", user_id="ub", project="pa") == []
    store.close()


def test_cjk_trigram_fts_and_short_query_fallback(tmp_db_path):
    from core.storage.sqlite_store import SqliteStore
    store = SqliteStore(db_path=tmp_db_path)
    store.connect()
    store.ensure_tables()
    assert store._fts_trigram_available
    store.save_experience("uc", "coding", True, [], "修复数据库迁移的死锁问题",
                          experience_id="e-cjk", project="pc", profile="default")
    hits = store.search_experience_fts("数据库迁移死锁", user_id="uc", project="pc", profile="default")
    assert [r["id"] for r in hits] == ["e-cjk"]
    # short (<3 chars) CJK returns [] (caller falls back to lexical LIKE)
    assert store.search_experience_fts("死锁", user_id="uc", project="pc", profile="default") == []
    store.close()


def test_retrieve_merges_db_fts_sources(memory_agent, monkeypatch):
    # Store experience/task/research directly in DB (not in memory agents),
    # so only DB FTS can find them.
    db = memory_agent.db
    db.save_experience("ur", "coding", True, [], "unique_db_experience_alpha",
                       experience_id="e-db", project="pr", profile="default")
    db.save_task("ur", "tr-db", "unique_db_task_title_alpha", "completed", [],
                 project="pr", profile="default")
    out = memory_agent.retrieve_for_task(
        "unique_db_experience_alpha", user_id="ur", project="pr", profile="default",
        max_results=5)
    exp_ids = {r.get("id") for r in out["raw_memory_sources"].get("experience", [])}
    assert "e-db" in exp_ids
    # Task history branch requires the "history" feature trigger word; include it.
    monkeypatch.setattr(memory_agent, "_extract_task_features",
                        lambda s: {"has_history": True, "task_type": "general",
                                   "research_domain": "general", "language": "en",
                                   "requires_research": True})
    out2 = memory_agent.retrieve_for_task(
        "unique_db_task_title_alpha", user_id="ur", project="pr", profile="default",
        max_results=5)
    task_ids = {r.get("id") for r in out2["raw_memory_sources"].get("task_history", [])}
    assert task_ids
    db.save_research_paper("rp-db", "Unique Research Paper Title", ["A"], 2026, "arXiv",
                           "unique abstract token alpha", ["memory"], "general", "theory",
                           ["kp"], 0.8, {}, "pr", "ur", "default")
    out3 = memory_agent.retrieve_for_task(
        "unique abstract token alpha", user_id="ur", project="pr", profile="default",
        max_results=5)
    res_ids = {r.get("id") for r in out3["raw_memory_sources"].get("research", [])}
    assert "rp-db" in res_ids


# ═══════════════════════════════════════════════════════════════════════
# P0-E: near-duplicate suppression v0
# ═══════════════════════════════════════════════════════════════════════

def test_near_dup_collapses_paraphrases_keeps_distinct():
    from core.retrieval.near_dup import collapse_near_duplicates
    cands = [
        {"id": "k1", "content": "The staging database password rotates every 90 days for security",
         "metadata": {"id": "k1", "chunk_index": 0, "project": "p", "profile": "default", "user_id": "u"}},
        {"id": "k2", "content": "The staging database password rotates every 90 days for security!",
         "metadata": {"id": "k2", "chunk_index": 1, "project": "p", "profile": "default", "user_id": "u"}},
        {"id": "k3", "content": "The weather is sunny today and the birds are singing",
         "metadata": {"id": "k3", "chunk_index": 0, "project": "p", "profile": "default", "user_id": "u"}},
    ]
    out = collapse_near_duplicates(cands, query="staging database password", similarity_threshold=0.85)
    ids = [c["id"] for c in out]
    assert "k1" in ids and "k3" in ids and "k2" not in ids
    rep = next(c for c in out if c["id"] == "k1")
    assert "k2" in rep["metadata"].get("near_dup_ids", [])


def test_near_dup_scope_isolated():
    from core.retrieval.near_dup import collapse_near_duplicates
    cands = [
        {"id": "a", "content": "identical duplicate text about database migration",
         "metadata": {"id": "a", "project": "p1", "profile": "default", "user_id": "u"}},
        {"id": "b", "content": "identical duplicate text about database migration",
         "metadata": {"id": "b", "project": "p2", "profile": "default", "user_id": "u"}},
    ]
    out = collapse_near_duplicates(cands, similarity_threshold=0.9)
    assert len(out) == 2, "distinct scopes must not collapse"


def test_near_dup_disabled_returns_all():
    from core.retrieval.near_dup import collapse_near_duplicates
    cands = [
        {"id": "a", "content": "same same same", "metadata": {}},
        {"id": "b", "content": "same same same", "metadata": {}},
    ]
    assert len(collapse_near_duplicates(cands, similarity_threshold=1.0)) == 2


# ═══════════════════════════════════════════════════════════════════════
# P0-F: write throughput hot-path fixes
# ═══════════════════════════════════════════════════════════════════════

def test_add_document_no_full_store_scan():
    from core.agents.knowledge_agent import KnowledgeMemoryAgent

    class _NoItemsDict(dict):
        def items(self):
            raise AssertionError("full store scan must not happen")
        def values(self):
            raise AssertionError("full store scan must not happen")

    ka = KnowledgeMemoryAgent()
    ka.store = _NoItemsDict()
    kid = ka.add_document("new content one", {"user_id": "u"}, entry_id="k1")
    assert kid == "k1"
    # Duplicate hits content hash index (access_count incremented)
    kid2 = ka.add_document("new content one", {"user_id": "u"})
    assert kid2 == "k1"
    assert ka.store["k1"].metadata["access_count"] == 1


def test_save_knowledge_batch_upserts(memory_agent):
    db = memory_agent.db
    rows = []
    for ci, text in enumerate(["chunk alpha", "chunk beta", "chunk gamma"]):
        rows.append({
            "knowledge_id": f"kb-batch:c{ci}", "domain": "general",
            "content": text, "metadata": {"parent_id": "kb-batch", "chunk_index": ci,
                                           "chunk_total": 3},
            "user_id": "u-batch", "project": "p-batch", "profile": "default",
            "parent_id": "kb-batch", "chunk_index": ci, "chunk_total": 3,
        })
    n = db.save_knowledge_batch(rows)
    assert n == 3
    cnt = db._conn.execute(
        "SELECT COUNT(*) FROM knowledge_memory WHERE user_id='u-batch'").fetchone()[0]
    assert cnt == 3
    # Cross-tenant id overwrite still refused
    bad = [dict(rows[0], user_id="u-attacker")]
    with pytest.raises(ValueError):
        db.save_knowledge_batch(bad)


def test_evolution_note_content_incremental_cache():
    from core.agents.evolution_agent import KnowledgeEvolutionAgent
    agent = KnowledgeEvolutionAgent(
        db=None, knowledge_agent=None, cfg=None, llm_getter=lambda: None,
        persistence_enabled_fn=lambda: False)
    agent.cache[("u", "*", 500)] = set()
    agent.note_content("u", "general", "增量缓存测试内容")
    assert "增量缓存" in agent.cache[("u", "*", 500)]


# ═══════════════════════════════════════════════════════════════════════
# P0-G: cross-tenant isolation regressions
# ═══════════════════════════════════════════════════════════════════════

def test_cross_tenant_retrieve_and_transcripts_isolated(memory_agent):
    memory_agent.store("tenant-a", "ta", [{"role": "assistant", "content": "SECRET_A token_xyz"}],
                       "completed", False, project="shared-proj", profile="default")
    memory_agent.store("tenant-b", "tb", [{"role": "assistant", "content": "SECRET_B token_abc"}],
                       "completed", False, project="shared-proj", profile="default")
    out_a = memory_agent.retrieve_for_task("SECRET token", user_id="tenant-a",
                                           project="shared-proj", profile="default")
    texts_a = " ".join(m.content for m in out_a["working_memory"])
    assert "SECRET_A" in texts_a and "SECRET_B" not in texts_a
    out_b = memory_agent.retrieve_for_task("SECRET token", user_id="tenant-b",
                                           project="shared-proj", profile="default")
    texts_b = " ".join(m.content for m in out_b["working_memory"])
    assert "SECRET_B" in texts_b and "SECRET_A" not in texts_b


def test_cross_tenant_transcript_hook_key_isolated(memory_agent):
    from adapters.hooks_api import handle_opencode_hook
    for uid, text in (("tenant-a", "TENANT_A_TRANSCRIPT"), ("tenant-b", "TENANT_B_TRANSCRIPT")):
        handle_opencode_hook(memory_agent, {
            "action": "store", "session_id": "same-raw-session",
            "cwd": "/tmp/proj", "user_id": uid,
            "messages": [{"role": "user", "content": text}],
        })
    db = memory_agent.db
    rows = db._conn.execute("SELECT session_id, user_id, messages FROM session_transcripts").fetchall()
    by_user = {r["user_id"]: r["messages"] for r in rows}
    assert "tenant-a" in by_user and "tenant-b" in by_user
    assert "TENANT_A_TRANSCRIPT" in by_user["tenant-a"]
    assert "TENANT_A_TRANSCRIPT" not in by_user["tenant-b"]


# ═══════════════════════════════════════════════════════════════════════
# P0-H: secret redaction + transcript capture
# ═══════════════════════════════════════════════════════════════════════

def test_redact_secrets_patterns():
    from core.privacy import redact_secrets, REDACTED
    samples = [
        "Authorization: Bearer abcdef1234567890",
        "api_key=sk-1234567890abcdef",
        "password: supersecretvalue",
        "https://user:pass123@example.com/x",
        "ghp_abcdefghijklmnopqrstuvwxyz123456",
        "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.signature_part_xyz",
    ]
    for s in samples:
        out = redact_secrets(s)
        assert REDACTED in out, f"not redacted: {s} -> {out}"
    # Normal prose/code must not be rewritten.
    plain = "def sort_list(items: list[int]) -> list[int]: return sorted(items)"
    assert redact_secrets(plain) == plain


def test_claude_hook_captures_redacted_full_transcript(memory_agent, tmp_path):
    from adapters.hooks_api import handle_claude_hook
    transcript = tmp_path / "full.jsonl"
    lines = [
        {"type": "user", "message": {"role": "user", "content": "deploy with api_key=sk-secret123456"}},
        {"type": "assistant", "message": {"role": "assistant", "content": [
            {"type": "text", "text": "running command"},
            {"type": "tool_use", "id": "tu1", "name": "Bash",
             "input": {"command": "echo ghp_abcdefghijklmnopqrstuvwxyz123456"}},
        ]}},
        {"type": "user", "message": {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": "tu1", "content": "command output ok"},
        ]}},
        {"type": "assistant", "message": {"role": "assistant", "content": "done deploying"}},
    ]
    transcript.write_text("\n".join(json.dumps(x) for x in lines), encoding="utf-8")
    handle_claude_hook(memory_agent, {
        "hook_event_name": "Stop", "session_id": "s-redact",
        "cwd": "/tmp/proj", "user_id": "u-redact",
        "transcript_path": str(transcript),
    })
    db = memory_agent.db
    rows = db._conn.execute(
        "SELECT messages FROM session_transcripts WHERE user_id='u-redact'").fetchall()
    assert rows
    raw = rows[0]["messages"]
    assert "sk-secret123456" not in raw
    assert "ghp_abcdefghijklmnopqrstuvwxyz123456" not in raw
    msgs = json.loads(raw)
    roles = {m["role"] for m in msgs}
    assert "tool_call" in roles and "tool_result" in roles


def test_opencode_hook_captures_transcript(memory_agent):
    from adapters.hooks_api import handle_opencode_hook
    out = handle_opencode_hook(memory_agent, {
        "action": "store", "session_id": "os-cap",
        "cwd": "/tmp/proj", "user_id": "u-ocap",
        "messages": [{"role": "user", "content": "token=sk-abcdef1234567890 help"}],
    })
    assert out.get("status") in ("stored", "duplicate")
    rows = memory_agent.db._conn.execute(
        "SELECT messages FROM session_transcripts WHERE user_id='u-ocap'").fetchall()
    assert rows and "sk-abcdef1234567890" not in rows[0]["messages"]
