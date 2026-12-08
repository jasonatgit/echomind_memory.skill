"""v1.3: DB-side FTS retrieval, chunking, evidence signal."""

import json
import sqlite3
from datetime import datetime, timezone

from core.evidence import compute_evidence
from core.storage.sqlite_store import SqliteStore
from core.storage.schema import LATEST_SCHEMA_VERSION, REQUIRED_TABLES


def test_fts_schema_and_search(tmp_db_path):
    store = SqliteStore(db_path=tmp_db_path)
    store.connect()
    store.ensure_tables()
    assert store._fts_enabled
    store.save_knowledge("k1", "general",
                         "The staging database password rotates every 90 days.",
                         user_id="u", project="p", profile="default")
    store.save_knowledge("k2", "general", "The weather is sunny today.",
                         user_id="u", project="p", profile="default")
    hits = store.search_knowledge_fts(
        "staging database password", user_id="u", project="p",
        profile="default", limit=5)
    assert hits and "90 days" in hits[0]["content"]
    store.close()


def test_knowledge_chunking_writes_parent_chunks(memory_agent):
    memory_agent._max_content_chars = 100
    memory_agent._chunk_chars = 100
    memory_agent.store(
        "u-chunk", "task-chunk",
        [{"role": "assistant", "content": "alpha " * 60}],
        "completed", False, project="p-chunk",
    )
    rows = [r for r in memory_agent.db.load_knowledge()
            if r.get("user_id") == "u-chunk"]
    assert len(rows) >= 3
    parents = {r.get("parent_id") for r in rows}
    assert len(parents) == 1
    assert all(r.get("chunk_total") == len(rows) for r in rows)
    assert all(len(r.get("content") or "") <= 100 for r in rows)
    assert all(r.get("chunk_index") is not None for r in rows)


def test_retrieve_uses_fts_and_returns_evidence(memory_agent):
    memory_agent.store(
        "u-fts", "task-fts",
        [{"role": "assistant", "content": "The release train leaves every Friday at 09:00."}],
        "completed", False, project="p-fts", profile="default",
    )
    out = memory_agent.retrieve_for_task(
        "When does the release train leave?", user_id="u-fts",
        project="p-fts", profile="default")
    assert "evidence" in out
    assert out["evidence"]["sufficiency"] >= 0.0
    assert out["working_memory"]


def test_evidence_abstains_on_empty():
    ev = compute_evidence("What is the launch code?", [], threshold=0.3)
    assert ev["abstain_recommended"] is True
    assert ev["reason"] == "no_match"


class _Rec:
    def __init__(self, content, importance=0.8, source="knowledge", meta=None):
        self.content = content
        self.importance = importance
        self.source = source
        self.metadata = meta or {"id": "k1"}


def test_evidence_strong_match():
    ev = compute_evidence(
        "When does the release train leave?",
        [_Rec("The release train leaves every Friday at 09:00.")], threshold=0.3)
    assert ev["coverage"] > 0
    assert ev["abstain_recommended"] is False


def test_hot_cache_limit(memory_agent):
    for i in range(3):
        memory_agent.db.save_knowledge(f"hk{i}", "general", f"hot {i}",
                                       user_id="u-hot")
    rows = memory_agent.db.load_all(hot_knowledge_limit=2)["knowledge"]
    assert len(rows) == 2


def test_reindex_rechunks_legacy_rows(memory_agent):
    from code_format.cli import _reindex

    memory_agent.db.save_knowledge(
        "klegacy", "general", "legacy " * 120, user_id="u-legacy",
        profile="default")
    result = _reindex(memory_agent, ["--rechunk", "--chunk-chars", "256"])
    assert result["failed"] == 0
    assert result["status"] == "ok"
    rows = [r for r in memory_agent.db.load_knowledge()
            if r.get("user_id") == "u-legacy"]
    assert len(rows) > 1
    assert len({r.get("parent_id") for r in rows}) == 1
    assert all(len(r.get("content") or "") <= 256 for r in rows)
    assert any(r.get("id") == "klegacy" and r.get("chunk_index") == 0
               for r in rows)


def test_reindex_clamps_chunk_chars(memory_agent):
    from code_format.cli import _reindex

    result = _reindex(memory_agent, ["--rechunk", "--dry-run",
                                     "--chunk-chars", "64"])
    assert result["chunk_chars"] == 256


def test_reindex_failure_rolls_back_and_can_resume(memory_agent, monkeypatch):
    from code_format.cli import _reindex

    db = memory_agent.db
    db.save_knowledge(
        "kretry", "general", "retry " * 300, user_id="u-retry",
        profile="default")
    original = db.save_knowledge
    calls = {"n": 0}

    def flaky(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("simulated reindex failure")
        return original(*args, **kwargs)

    monkeypatch.setattr(db, "save_knowledge", flaky)
    result = _reindex(memory_agent, ["--rechunk", "--chunk-chars", "256"])
    assert result["failed"] == 1
    assert result["status"] in ("partial", "failed")
    rows = [r for r in db.load_knowledge() if r.get("user_id") == "u-retry"]
    assert len(rows) == 1
    assert rows[0]["id"] == "kretry"
    assert rows[0].get("parent_id") in (None, "")

    result = _reindex(memory_agent, ["--rechunk", "--chunk-chars", "256"])
    assert result["failed"] == 0
    rows = [r for r in db.load_knowledge() if r.get("user_id") == "u-retry"]
    assert len(rows) > 1
    assert len({r.get("parent_id") for r in rows}) == 1


def test_reindex_preserves_temporal_fields(memory_agent):
    from code_format.cli import _reindex

    db = memory_agent.db
    db.save_knowledge(
        "ktime", "general", "temporal " * 300, user_id="u-time",
        profile="default")
    db._conn.execute(
        "UPDATE knowledge_memory SET created_at=?, updated_at=?, "
        "last_access_at=?, last_verified_at=?, half_life_days=?, "
        "access_count=? WHERE id=?",
        ("2020-01-01 00:00:00", "2020-01-02 00:00:00",
         "2020-01-03 00:00:00", "2020-01-04 00:00:00", 42, 7, "ktime"))
    db._conn.commit()

    result = _reindex(memory_agent, ["--rechunk", "--chunk-chars", "256"])
    assert result["failed"] == 0
    rows = [r for r in db.load_knowledge() if r.get("user_id") == "u-time"]
    c0 = next(r for r in rows if r.get("chunk_index") == 0)
    assert c0["id"] == "ktime"
    assert c0["created_at"] == "2020-01-01 00:00:00"
    assert c0["updated_at"] == "2020-01-02 00:00:00"
    assert c0["last_access_at"] == "2020-01-03 00:00:00"
    assert c0["last_verified_at"] == "2020-01-04 00:00:00"
    assert c0["half_life_days"] == 42
    assert c0["access_count"] == 7
    for child in (r for r in rows if r.get("chunk_index") > 0):
        assert child["created_at"] == "2020-01-01 00:00:00"
        assert child["updated_at"] == "2020-01-02 00:00:00"
        assert child["last_access_at"] == "2020-01-03 00:00:00"
        assert child["last_verified_at"] == "2020-01-04 00:00:00"
        assert child["half_life_days"] == 42
        assert child["access_count"] == 0


def test_fts_profile_project_isolation(tmp_db_path):
    store = SqliteStore(db_path=tmp_db_path)
    store.connect()
    store.ensure_tables()
    store.save_knowledge(
        "default-row", "general", "isolation token from default",
        user_id="u", project="default", profile="default")
    store.save_knowledge(
        "work-row", "general", "isolation token from work",
        user_id="u", project="work", profile="work")
    hits = store.search_knowledge_fts(
        "isolation token", user_id="u", project="work", profile="work",
        limit=10)
    ids = {h["id"] for h in hits}
    assert "work-row" in ids
    assert "default-row" not in ids
    store.close()


def test_fts_preserves_column_metadata(tmp_db_path):
    store = SqliteStore(db_path=tmp_db_path)
    store.connect()
    store.ensure_tables()
    store.save_knowledge(
        "kmeta", "security", "provenance token alpha", user_id="u",
        project="p", profile="work", session_id="s1", session_title="Session",
        tags=["alpha"], trust_score=0.77, origin_platform="mcp",
        origin_client="codex")
    hits = store.search_knowledge_fts(
        "provenance token", user_id="u", project="p", profile="work",
        limit=5)
    assert hits
    hit = hits[0]
    assert hit["origin_platform"] == "mcp"
    assert hit["origin_client"] == "codex"
    assert hit["domain"] == "security"
    assert hit["trust_score"] == 0.77
    assert hit["session_id"] == "s1"
    assert hit["session_title"] == "Session"
    assert hit["tags"] == ["alpha"]
    assert hit["metadata"]["origin_platform"] == "mcp"
    assert hit["metadata"]["origin_client"] == "codex"
    assert hit["metadata"]["category"] == "security"
    assert hit["metadata"]["trust_score"] == 0.77
    assert hit["metadata"]["session_id"] == "s1"
    assert hit["metadata"]["tags"] == ["alpha"]
    store.close()


def test_fts_metadata_supports_origin_hard_filter(memory_agent):
    db = memory_agent.db
    db.save_knowledge(
        "korigin", "general", "origin filter token", user_id="u-origin",
        project="p-origin", profile="default", origin_platform="mcp",
        origin_client="codex")
    hits = db.search_knowledge_fts(
        "origin filter token", user_id="u-origin", project="p-origin",
        profile="default", limit=5)
    kept = memory_agent._filter_by_origin(
        {"knowledge": hits}, origin_platform="mcp", origin_client="codex")
    assert kept["knowledge"]
    dropped = memory_agent._filter_by_origin(
        {"knowledge": hits}, origin_platform="http")
    assert dropped["knowledge"] == []


def test_fts_relevance_is_monotonic(tmp_db_path):
    store = SqliteStore(db_path=tmp_db_path)
    store.connect()
    store.ensure_tables()
    store.save_knowledge(
        "relevant", "general",
        "The staging database password rotates every 90 days.",
        user_id="u-rel", project="p", profile="default")
    store.save_knowledge(
        "weak", "general", "Staging notes live in another team's wiki.",
        user_id="u-rel", project="p", profile="default")
    hits = store.search_knowledge_fts(
        "staging database password", user_id="u-rel", project="p",
        profile="default", limit=5)
    by_id = {h["id"]: h for h in hits}
    assert by_id["relevant"]["relevance"] > by_id["weak"]["relevance"]
    assert all(0.5 <= h["relevance"] <= 1.0 for h in hits)
    store.close()


def test_fts_uses_external_content_and_repairs_missing_rows(tmp_db_path):
    store = SqliteStore(db_path=tmp_db_path)
    store.connect()
    store.ensure_tables()
    schema_sql = store._conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='knowledge_fts'"
    ).fetchone()[0]
    assert "content='knowledge_memory'" in schema_sql.replace(" ", "")
    store.save_knowledge(
        "krepair", "general", "repair token remains searchable",
        user_id="u-repair", project="p", profile="default")

    # Simulate a partially populated index; a count-only check would miss it.
    store._conn.execute(
        "INSERT INTO knowledge_fts(knowledge_fts, rowid) "
        "VALUES('delete', (SELECT rowid FROM knowledge_memory WHERE id='krepair'))")
    store._conn.commit()
    store._ensure_knowledge_fts()
    hits = store.search_knowledge_fts(
        "repair token", user_id="u-repair", project="p", profile="default")
    assert hits and hits[0]["id"] == "krepair"
    store.close()


def test_fts_migrates_legacy_content_copy_layout(tmp_db_path):
    store = SqliteStore(db_path=tmp_db_path)
    store.connect()
    store.ensure_tables()
    store.save_knowledge(
        "klegacyfts", "general", "legacy fts migration token",
        user_id="u", project="p", profile="default")
    store.close()

    conn = sqlite3.connect(tmp_db_path)
    conn.execute("DROP TRIGGER IF EXISTS knowledge_fts_ai")
    conn.execute("DROP TRIGGER IF EXISTS knowledge_fts_ad")
    conn.execute("DROP TRIGGER IF EXISTS knowledge_fts_au")
    conn.execute("DROP TABLE knowledge_fts")
    conn.execute(
        "CREATE VIRTUAL TABLE knowledge_fts USING fts5("
        "content, id UNINDEXED, user_id UNINDEXED, project UNINDEXED, "
        "profile UNINDEXED, tags UNINDEXED, tokenize='unicode61 remove_diacritics 2')")
    conn.execute(
        "INSERT INTO knowledge_fts(rowid, id, content, user_id, project, profile, tags) "
        "SELECT rowid, id, content, user_id, project, profile, tags FROM knowledge_memory")
    conn.commit()
    conn.close()

    store = SqliteStore(db_path=tmp_db_path)
    store.connect()
    store.ensure_tables()
    schema_sql = store._conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='knowledge_fts'"
    ).fetchone()[0]
    assert "content='knowledge_memory'" in schema_sql.replace(" ", "")
    hits = store.search_knowledge_fts(
        "legacy fts migration", user_id="u", project="p", profile="default")
    assert hits and hits[0]["id"] == "klegacyfts"
    store.close()


def test_cjk_query_retrieves_complete_table(memory_agent):
    db = memory_agent.db
    db.save_knowledge(
        "kcjk", "general", "如何配置FTS5的方法", user_id="u-cjk",
        project="p-cjk", profile="default")
    hits = db.search_knowledge_like(
        "配置FTS5方法", user_id="u-cjk", project="p-cjk",
        profile="default", limit=5)
    assert any(h["id"] == "kcjk" for h in hits)

    out = memory_agent.retrieve_for_task(
        "配置FTS5方法", user_id="u-cjk", project="p-cjk",
        profile="default", max_results=5)
    ids = {m.metadata.get("id") for m in out["working_memory"]}
    ids |= {h.get("id") for h in out["raw_memory_sources"]["knowledge"]}
    assert "kcjk" in ids


def test_like_search_scores_full_table_not_recency_window(tmp_db_path):
    store = SqliteStore(db_path=tmp_db_path)
    store.connect()
    store.ensure_tables()
    store.save_knowledge(
        "old-strong", "general", "alpha beta gamma old but complete",
        user_id="u", project="p", profile="default")
    for i in range(65):
        store.save_knowledge(
            f"new-weak-{i}", "general", "alpha beta only",
            user_id="u", project="p", profile="default")
    store._conn.execute(
        "UPDATE knowledge_memory SET updated_at='2020-01-01T00:00:00' "
        "WHERE id='old-strong'")
    store._conn.execute(
        "UPDATE knowledge_memory SET updated_at='2026-12-01T00:00:00' "
        "WHERE id LIKE 'new-weak-%'")
    store._conn.commit()
    hits = store.search_knowledge_like(
        "alpha beta gamma", user_id="u", project="p",
        profile="default", limit=5)
    assert hits and hits[0]["id"] == "old-strong"
    store.close()


def test_like_search_keeps_default_profile_project_isolated(tmp_db_path):
    store = SqliteStore(db_path=tmp_db_path)
    store.connect()
    store.ensure_tables()
    store.save_knowledge(
        "default-like", "general", "isolation lexical token",
        user_id="u", project="default", profile="default")
    store.save_knowledge(
        "work-like", "general", "isolation lexical token",
        user_id="u", project="work", profile="work")
    hits = store.search_knowledge_like(
        "isolation lexical token", user_id="u", project="work",
        profile="work", limit=10)
    ids = {h["id"] for h in hits}
    assert "work-like" in ids
    assert "default-like" not in ids
    store.close()


def test_briefing_groups_chunks_by_parent(memory_agent):
    db = memory_agent.db
    parent = "brief-parent"
    for i in range(6):
        db.save_knowledge(
            parent if i == 0 else f"{parent}:c{i}", "general",
            f"parent document chunk {i}", user_id="u-brief",
            project="p-brief", profile="default",
            parent_id="" if i == 0 else parent,
            chunk_index=i, chunk_total=6)
    db.save_knowledge(
        "brief-other", "general", "second parent document",
        user_id="u-brief", project="p-brief", profile="default")

    items = memory_agent.memory_briefing(
        "u-brief", profile="default", project="p-brief")
    contents = [i["content"] for i in items if i["source"] == "knowledge"]
    assert any("parent document chunk 0" in c for c in contents)
    assert any("second parent document" in c for c in contents)


def test_parent_exists_detects_legacy_unchunked_row(tmp_db_path):
    store = SqliteStore(db_path=tmp_db_path)
    store.connect()
    store.ensure_tables()
    store.save_knowledge(
        "legacy-parent", "general", "legacy long document",
        user_id="u-legacy", project="p-legacy", profile="default")
    assert store.knowledge_parent_exists(
        "legacy-parent", user_id="u-legacy", profile="default") is True
    assert store.knowledge_parent_exists(
        "missing-parent", user_id="u-legacy", profile="default") is False
    store.close()


def test_parent_exists_respects_project_and_profile_scope(tmp_db_path):
    store = SqliteStore(db_path=tmp_db_path)
    store.connect()
    store.ensure_tables()
    store.save_knowledge(
        "shared-parent", "general", "same content",
        user_id="u-scope", project="p-a", profile="profile-a")
    assert store.knowledge_parent_exists(
        "shared-parent", user_id="u-scope", project="p-a",
        profile="profile-a") is True
    assert store.knowledge_parent_exists(
        "shared-parent", user_id="u-scope", project="p-b",
        profile="profile-a") is False
    assert store.knowledge_parent_exists(
        "shared-parent", user_id="u-scope", project="p-a",
        profile="profile-b") is False
    store.close()


def test_store_same_content_isolated_by_project_and_profile(memory_agent):
    content = "A scoped document that must exist in both projects without overwriting."
    for project, profile in (("p-iso-a", "profile-a"),
                             ("p-iso-b", "profile-a"),
                             ("p-iso-a", "profile-b")):
        memory_agent.store(
            "u-iso", f"task-{project}-{profile}",
            [{"role": "assistant", "content": content}],
            "completed", False, project=project, profile=profile,
        )
    rows = memory_agent.db._conn.execute(
        "SELECT project, profile, id, parent_id FROM knowledge_memory "
        "WHERE user_id=? AND content=? ORDER BY project, profile",
        ("u-iso", content)).fetchall()
    scopes = {(r["project"], r["profile"]) for r in rows}
    assert scopes == {("p-iso-a", "profile-a"),
                      ("p-iso-b", "profile-a"),
                      ("p-iso-a", "profile-b")}
    assert len({r["parent_id"] for r in rows}) == 3


def test_evidence_ignores_context_and_user_records():
    query = "When does the release train leave?"
    allowed = [_Rec("The release train leaves every Friday at 09:00.")]
    polluted = allowed + [
        _Rec("The release train leaves every Friday at 09:00.",
             source="context", meta={"id": "ctx"}),
        _Rec("The release train leaves every Friday at 09:00.",
             source="user", meta={"id": "user"}),
    ]
    clean_ev = compute_evidence(query, allowed, threshold=0.3)
    mixed_ev = compute_evidence(query, polluted, threshold=0.3)
    assert clean_ev == mixed_ev

    only_context = compute_evidence(
        query, [_Rec(query, source="context", meta={"id": "ctx"})],
        threshold=0.3)
    assert only_context["reason"] == "no_match"
    assert only_context["abstain_recommended"] is True


def test_evidence_coverage_uses_cjk_bigrams():
    ev = compute_evidence(
        "配置FTS5方法", [_Rec("如何配置FTS5的方法")], threshold=0.3)
    assert ev["coverage"] > 0.0


def test_cache_eviction_keeps_newest_entry():
    from core.agents.knowledge_agent import KnowledgeMemoryAgent
    from core.agents.experience_agent import ExperienceMemoryAgent
    from core.agents.task_agent import TaskMemoryAgent
    from core.models.experience import ExperienceEntry
    from core.models.knowledge import KnowledgeEntry
    from core.models.task import TaskMemory

    def ts(day):
        return datetime(2026, 1, day, tzinfo=timezone.utc)

    k_agent = KnowledgeMemoryAgent(max_items=2)
    newest = KnowledgeEntry(id="k-new", content="newest", metadata={}, created_at=ts(3))
    oldest = KnowledgeEntry(id="k-old", content="oldest", metadata={}, created_at=ts(1))
    middle = KnowledgeEntry(id="k-mid", content="middle", metadata={}, created_at=ts(2))
    k_agent.store = {"k-new": newest, "k-old": oldest, "k-mid": middle}
    k_agent._evict_oldest()
    assert "k-new" in k_agent.store

    e_agent = ExperienceMemoryAgent(max_items=2)
    e_new = ExperienceEntry(id="e-new", user_id="u", task_type="t", success=True,
                            summary="newest", created_at=ts(3))
    e_old = ExperienceEntry(id="e-old", user_id="u", task_type="t", success=True,
                            summary="oldest", created_at=ts(1))
    e_mid = ExperienceEntry(id="e-mid", user_id="u", task_type="t", success=True,
                            summary="middle", created_at=ts(2))
    e_agent.store = {"e-new": e_new, "e-old": e_old, "e-mid": e_mid}
    e_agent._evict_oldest()
    assert "e-new" in e_agent.store

    t_agent = TaskMemoryAgent(max_items=2)
    t_new = TaskMemory(id="t-new", user_id="u", task_id="new", title="newest",
                       status="pending", created_at=ts(3), updated_at=ts(3))
    t_old = TaskMemory(id="t-old", user_id="u", task_id="old", title="oldest",
                       status="pending", created_at=ts(1), updated_at=ts(1))
    t_mid = TaskMemory(id="t-mid", user_id="u", task_id="mid", title="middle",
                       status="pending", created_at=ts(2), updated_at=ts(2))
    t_agent.store = {"t-new": t_new, "t-old": t_old, "t-mid": t_mid}
    t_agent._evict_oldest()
    assert "t-new" in t_agent.store


def test_evolution_skips_sibling_chunks():
    from core.agents.evolution_agent import KnowledgeEvolutionAgent

    content = "alpha beta gamma delta epsilon zeta eta theta"

    class _DB:
        def __init__(self):
            self.saved = []

        def get_knowledge_content(self, *args, **kwargs):
            return []

        def save_evolution(self, source_id, target_id, *args, **kwargs):
            self.saved.append((source_id, target_id))

        def save_memory_state(self, *args, **kwargs):
            return None

    class _KnowledgeAgent:
        store = {}

        def search(self, *args, **kwargs):
            return [
                {"id": "parent:c1", "content": content,
                 "metadata": {"parent_id": "parent"}},
                {"id": "other", "content": content, "metadata": {}},
            ]

    db = _DB()
    agent = KnowledgeEvolutionAgent(
        db, _KnowledgeAgent(), None, lambda: None, lambda: True)
    agent.detect(content, "u", knowledge_id="parent")
    assert db.saved
    for source_id, target_id in db.saved:
        assert "parent:c1" not in (source_id, target_id)
        assert source_id == "other"
        assert target_id == "parent"


def test_mcp_retrieve_surfaces_evidence(monkeypatch):
    import adapters.mcp_common as mcp_common

    evidence = {
        "sufficiency": 0.97,
        "reason": "strong",
        "abstain_recommended": False,
        "support_ids": ["k1", "k2"],
    }
    monkeypatch.setattr(mcp_common, "_api_post", lambda *args, **kwargs: {
        "working_memory": [{"source": "knowledge", "content": "fact",
                            "importance": 0.9, "metadata": {}}],
        "evidence": evidence,
    })
    out = mcp_common.handle_tool_call(
        "echomind_retrieve", {"query": "q", "user_id": "u"})
    text = out["content"][0]["text"]
    assert "sufficiency=0.9700" in text
    assert "reason=strong" in text
    assert "abstain_recommended=False" in text
    assert "support_ids=k1,k2" in text


def test_mcp_retrieve_surfaces_evidence_without_memories(monkeypatch):
    import adapters.mcp_common as mcp_common

    monkeypatch.setattr(mcp_common, "_api_post", lambda *args, **kwargs: {
        "working_memory": [],
        "evidence": {
            "sufficiency": 0.0,
            "reason": "no_match",
            "abstain_recommended": True,
            "support_ids": [],
        },
    })
    out = mcp_common.handle_tool_call(
        "echomind_retrieve", {"query": "unknown", "user_id": "u"})
    text = out["content"][0]["text"]
    assert "No relevant memories found." in text
    assert "reason=no_match" in text
    assert "abstain_recommended=True" in text


def test_sparse_tag_search_is_not_starved_by_candidate_window(tmp_db_path):
    store = SqliteStore(db_path=tmp_db_path)
    store.connect()
    store.ensure_tables()
    # Insert the tagged row first so it is the oldest recency candidate, and
    # give the untagged rows a stronger lexical match.
    store.save_knowledge(
        "tagged-rare", "general", "candidate window alpha",
        user_id="u-tag", project="p-tag", profile="default",
        tags=["rare-tag"])
    for i in range(220):
        store.save_knowledge(
            f"untagged-{i}", "general",
            "candidate window " * 8 + "alpha",
            user_id="u-tag", project="p-tag", profile="default")

    fts_hits = store.search_knowledge_fts(
        "candidate window alpha", user_id="u-tag", project="p-tag",
        profile="default", tags=["rare-tag"], limit=5)
    assert [h["id"] for h in fts_hits] == ["tagged-rare"]

    like_hits = store.search_knowledge_like(
        "candidate window alpha", user_id="u-tag", project="p-tag",
        profile="default", tags=["rare-tag"], limit=5)
    assert [h["id"] for h in like_hits] == ["tagged-rare"]
    store.close()


def test_governance_and_export_see_cold_cache_rows(memory_agent, tmp_path,
                                                   monkeypatch):
    db = memory_agent.db
    assert not memory_agent.knowledge_agent.store
    for i in range(3):
        db.save_knowledge(
            f"cold-{i}", "cold-domain", f"冷缓存治理术语 {i}",
            user_id="u-cold", project="p-cold", profile="default")

    assert "cold-domain" in memory_agent._get_hot_domains(threshold=3)

    flags = memory_agent._get_flags("u-cold")
    assert any(f["memory_id"] == "cold-0" for f in flags)

    terms = memory_agent._known_core_terms("u-cold")
    assert "冷缓存治" in terms

    monkeypatch.chdir(tmp_path)
    memory_agent.sync_to_code_project(
        str(tmp_path), "u-cold", profile="default")
    profile_md = (tmp_path / ".echomind" / "profile.md").read_text(encoding="utf-8")
    assert "冷缓存治理术语" in profile_md

    archive = memory_agent.export_memory_to_markdown("u-cold", "default")
    assert "冷缓存治理术语" in archive


def test_inmemory_dedup_isolated_by_project_profile(memory_agent):
    content = "In-memory scope isolation document."
    for project, profile in (("p-mem-a", "profile-a"),
                             ("p-mem-b", "profile-a"),
                             ("p-mem-a", "profile-b")):
        memory_agent.store(
            "u-mem", f"task-mem-{project}-{profile}",
            [{"role": "assistant", "content": content}],
            "completed", False, project=project, profile=profile)
    entries = [e for e in memory_agent.knowledge_agent.store.values()
               if e.content == content]
    assert len(entries) == 3
    scopes = {(e.metadata.get("project"), e.metadata.get("profile"))
              for e in entries}
    assert scopes == {("p-mem-a", "profile-a"),
                      ("p-mem-b", "profile-a"),
                      ("p-mem-a", "profile-b")}


def test_legacy_long_4000_no_duplicate(memory_agent):
    raw = "legacy-long-fact. " * 400
    memory_agent.db.save_knowledge(
        "legacy4k", "general", raw[:4000], user_id="u-legacy4k",
        project="p-legacy4k", profile="default")
    memory_agent.store(
        "u-legacy4k", "task-legacy4k",
        [{"role": "assistant", "content": raw}],
        "completed", False, project="p-legacy4k", profile="default")
    rows = memory_agent.db._conn.execute(
        "SELECT id, parent_id FROM knowledge_memory WHERE user_id=?",
        ("u-legacy4k",)).fetchall()
    assert len(rows) == 1
    assert rows[0]["id"] == "legacy4k"


def test_reflection_knowledge_scoped_and_chunked(memory_agent):
    memory_agent.store_reflection_knowledge(
        "u-reflect", ["reflection insight " * 250],
        project="p-reflect", profile="profile-reflect")
    rows = memory_agent.db._conn.execute(
        "SELECT project, profile, parent_id, chunk_index, content "
        "FROM knowledge_memory WHERE user_id=? ORDER BY chunk_index",
        ("u-reflect",)).fetchall()
    assert len(rows) > 1
    assert all(r["project"] == "p-reflect" for r in rows)
    assert all(r["profile"] == "profile-reflect" for r in rows)
    assert len({r["parent_id"] for r in rows}) == 1


def test_hermes_prefetch_surfaces_evidence():
    from adapters.hermes_provider import EchomindMemoryProvider

    provider = object.__new__(EchomindMemoryProvider)
    provider._user_id = "u"
    result = {
        "retrieved_memories": [],
        "evidence": {"sufficiency": 0.0, "reason": "no_match",
                     "abstain_recommended": True, "support_ids": []},
    }
    text = provider._format_prefetch_context(result)
    assert "sufficiency=0.0000" in text
    assert "reason=no_match" in text
    assert "abstain_recommended=True" in text


def test_evidence_uses_confidence():
    rec = [_Rec("The release train leaves every Friday at 09:00.")]
    low = compute_evidence("When does the release train leave?", rec,
                           confidence=0.0, threshold=0.3)
    high = compute_evidence("When does the release train leave?", rec,
                            confidence=1.0, threshold=0.3)
    assert high["sufficiency"] > low["sufficiency"]
