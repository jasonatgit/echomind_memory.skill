"""Tests for SQLite storage layer — CRUD, transactions, migrations."""

import json
import threading

import pytest


class TestSqliteStoreInit:
    """Verify store initialisation and schema."""

    def test_connect_and_create_tables(self, sqlite_store):
        """Connection + table creation succeed."""
        assert sqlite_store._conn is not None
        tables = sqlite_store._conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"
        ).fetchall()
        names = [r[0] for r in tables]
        expected = [
            "context_archive", "context_memory", "experience_memory",
            "knowledge_memory", "reflections", "research_notes",
            "research_papers", "session_transcripts", "task_memory",
            "user_memory",
        ]
        for t in expected:
            assert t in names, f"Missing table: {t}"

    def test_schema_version(self, sqlite_store):
        """PRAGMA user_version after table creation."""
        cursor = sqlite_store._conn.execute("PRAGMA user_version")
        version = cursor.fetchone()[0]
        assert version >= 3, f"Expected schema v3+, got v{version}"


class TestCrud:
    """Basic CRUD operations for each memory type."""

    def test_save_and_load_user(self, sqlite_store):
        sqlite_store.save_user("user_1", {"style": "concise"}, {"time": "morning"}, [])
        users = sqlite_store.load_users()
        match = [u for u in users if u["user_id"] == "user_1"]
        assert len(match) == 1
        # preferences stored under platform-aware _default wrapper
        assert match[0]["preferences"] == {"_default": {"style": "concise"}}
        assert match[0]["habits"] == {"time": "morning"}

    def test_save_and_load_task(self, sqlite_store):
        from core.storage.sqlite_store import stable_memory_key
        sqlite_store.save_task("user_1", "task_1", "Test", "completed", [], {"lang": "py"})
        tasks = sqlite_store.load_tasks()
        match = [t for t in tasks if t["id"] == stable_memory_key("user_1", "task_1")]
        assert len(match) == 1
        assert match[0]["title"] == "Test"

    def test_save_and_load_experience(self, sqlite_store):
        sqlite_store.save_experience("user_1", "development", 1, [], "Success", "py")
        exps = sqlite_store.load_experiences()
        assert len(exps) >= 1

    def test_save_and_load_knowledge(self, sqlite_store):
        sqlite_store.save_knowledge(
            "know_1", "python", "sorted() is O(n log n)", {"category": "builtins"},
        )
        knowledge = sqlite_store.load_knowledge()
        match = [k for k in knowledge if k["id"] == "know_1"]
        assert len(match) == 1

    def test_save_and_load_context(self, sqlite_store):
        sqlite_store.save_context("session_1", "user_1", [{"role": "user", "content": "hi"}])
        contexts = sqlite_store.load_contexts()
        match = [c for c in contexts if c["session_id"] == "session_1"]
        assert len(match) == 1


class TestMigrations:
    """Schema migration system tests."""

    def test_migration_v4_last_access_at(self, sqlite_store):
        tables = ["user_memory", "task_memory", "experience_memory",
                   "context_memory", "knowledge_memory", "research_papers"]
        for table in tables:
            cursor = sqlite_store._conn.execute(f"PRAGMA table_info({table})")
            cols = [r[1] for r in cursor.fetchall()]
            assert "last_access_at" in cols, f"{table} missing last_access_at"

    def test_migration_v5_context_archive(self, sqlite_store):
        tables = sqlite_store._conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall()
        names = [r[0] for r in tables]
        assert "context_archive" in names

    def test_migration_v6_language_indexes(self, sqlite_store):
        indexes = sqlite_store._conn.execute(
            "SELECT name FROM sqlite_master WHERE type='index'"
        ).fetchall()
        names = [r[0] for r in indexes]
        assert "idx_task_language" in names
        assert "idx_experience_language" in names
        assert "idx_knowledge_language" in names

    def test_migration_idempotent(self, sqlite_store):
        sqlite_store._run_schema_migrations()
        sqlite_store._run_schema_migrations()
        assert True


class TestTransaction:
    """Transaction context manager."""

    def test_transaction_commit(self, sqlite_store):
        with sqlite_store.transaction():
            sqlite_store.save_user("tx_user", {"key": "val"}, {}, [])
        users = sqlite_store.load_users()
        assert any(u["user_id"] == "tx_user" for u in users)

    def test_transaction_rollback(self, sqlite_store):
        class _TestError(Exception):
            pass
        try:
            with sqlite_store.transaction():
                sqlite_store.save_user("rollback_user", {}, {}, [])
                raise _TestError("rollback")
        except _TestError:
            pass
        users = sqlite_store.load_users()
        assert not any(u["user_id"] == "rollback_user" for u in users)

    def test_normalize_row_none_handling(self, sqlite_store):
        from core.storage.sqlite_store import _normalize_row
        row = {"user_id": "test", "preferences": None, "habits": None}
        normalized = _normalize_row(row)
        assert normalized["preferences"] == "{}"
        assert normalized["habits"] == "{}"


class TestReflectionPersistence:
    """P1-A persistence contract (Bug 1 / Bug 4 regression)."""

    def test_save_reflection_nested_schema_roundtrip(self, sqlite_store):
        sqlite_store.save_reflection({
            "id": "reflection:user_1:1",
            "user_id": "user_1",
            "platform": "test",
            "source_episodic_ids": ["ep_1"],
            "reflection": {
                "key_insights": ["insight a"],
                "user_preferences": ["lang=en"],
                "procedural_rules": ["rule 1"],
                "new_knowledge": ["knowledge a"],
                "importance_scores": {"relevance": 0.5},
                "forget_suggestions": ["old fact"],
                "confidence": 0.8,
            },
            "meta": {"source": "reflection"},
        })
        rows = sqlite_store._conn.execute(
            "SELECT key_insights, new_knowledge, confidence FROM reflections"
            " WHERE id='reflection:user_1:1'"
        ).fetchall()
        assert len(rows) == 1
        key_insights = json.loads(rows[0]["key_insights"])
        new_knowledge = json.loads(rows[0]["new_knowledge"])
        assert key_insights == ["insight a"]
        assert new_knowledge == ["knowledge a"]
        assert rows[0]["confidence"] == 0.8

    def test_save_reflection_unique_ids_do_not_overwrite(self, sqlite_store):
        sqlite_store.save_reflection({
            "id": "reflection:user_1:1",
            "user_id": "user_1",
            "platform": "test",
            "reflection": {"key_insights": ["first"], "confidence": 0.7},
        })
        sqlite_store.save_reflection({
            "id": "reflection:user_1:2",
            "user_id": "user_1",
            "platform": "test",
            "reflection": {"key_insights": ["second"], "confidence": 0.9},
        })
        cnt = sqlite_store._conn.execute(
            "SELECT COUNT(*) AS c FROM reflections WHERE user_id='user_1'"
        ).fetchone()["c"]
        assert cnt == 2


class TestDailyReflectionCount:
    """P5-B per-(user, date) counter persistence."""

    def test_reflection_daily_count_table_exists(self, sqlite_store):
        tables = sqlite_store._conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall()
        names = [r[0] for r in tables]
        assert "reflection_daily_count" in names

    def test_increment_daily_reflection_count(self, sqlite_store):
        assert sqlite_store.get_daily_reflection_count("u", "2026-08-15") == 0
        first = sqlite_store.increment_daily_reflection_count("u", "2026-08-15")
        second = sqlite_store.increment_daily_reflection_count("u", "2026-08-15")
        assert first == 1
        assert second == 2
        # Different user / different date are isolated
        assert sqlite_store.get_daily_reflection_count("v", "2026-08-15") == 0
        assert sqlite_store.get_daily_reflection_count("u", "2026-08-16") == 0


class TestDeleteExpiredNoMissingColumn:
    """B2: delete_expired must not raise for tables lacking last_access_at."""

    def test_ttl_on_note_reflection_transcript_does_not_raise(self, sqlite_store):
        sqlite_store.save_reflection({
            "id": "r:1", "user_id": "u", "platform": "t",
            "reflection": {"key_insights": ["x"], "confidence": 0.8},
        })
        # note / reflection / transcript have no last_access_at column; a TTL
        # over them used to raise OperationalError (no such column) → 500.
        counts = sqlite_store.delete_expired({
            "note": 1, "reflection": 1, "transcript": 1,
            "knowledge": 0,  # <= 0 is skipped
        })
        # The reflection we just stored is younger than 1 day, so 0 deleted —
        # but critically no exception was raised.
        assert counts.get("reflection", -1) >= 0


class TestStableTaskKey:
    """B5/B6: stable, delimiter-safe task primary key."""

    def test_stable_memory_key_is_deterministic_and_unambiguous(self):
        from core.storage.sqlite_store import stable_memory_key
        a = stable_memory_key("u", "sess:turn3")
        b = stable_memory_key("u", "sess:turn3")
        c = stable_memory_key("u:sess", "turn3")
        assert a == b
        assert a != c  # no ambiguity collapse from the old ":" join

    def test_delete_task_by_pair(self, sqlite_store):
        from core.storage.sqlite_store import stable_memory_key
        sqlite_store.save_task("u1", "s:1", "T", "completed", [], {})
        assert sqlite_store.delete_task("u1", "s:1") is True
        tasks = sqlite_store.load_tasks()
        assert not any(t["id"] == stable_memory_key("u1", "s:1") for t in tasks)
        # Deleting a non-existent pair returns False.
        assert sqlite_store.delete_task("u1", "missing") is False


class TestDeletesAreAtomic:
    """P1-7 (v1.3.0): multi-statement deletes must be all-or-nothing.

    Before the fix the row delete committed on its own and the lifecycle /
    evolution cascade committed separately, so a failure in between left a
    ghost lifecycle row (or a half-erased user) behind. Injecting a failure
    into the cascade now proves the row itself rolled back.
    """

    @staticmethod
    def _boom(*_args, **_kwargs):
        raise RuntimeError("injected cascade failure")

    def test_delete_memory_rolls_back_when_cascade_fails(self, sqlite_store):
        sqlite_store.save_knowledge("k:atomic", "general", "alpha beta",
                                    user_id="u", project="p", profile="f")
        sqlite_store._delete_evolution_edges = self._boom
        with pytest.raises(RuntimeError, match="injected cascade failure"):
            sqlite_store.delete_memory("knowledge", "k:atomic")
        # The main row must still be there: the DELETE rolled back.
        survived = sqlite_store._conn.execute(
            "SELECT COUNT(*) FROM knowledge_memory WHERE id='k:atomic'"
        ).fetchone()[0]
        assert survived == 1
        # And the store is still usable afterwards (no dangling transaction).
        assert sqlite_store._conn.in_transaction is False
        assert sqlite_store.get_memory_state("knowledge", "k:atomic") == "active"

    def test_delete_memory_still_deletes_on_success(self, sqlite_store):
        sqlite_store.save_knowledge("k:ok", "general", "alpha",
                                    user_id="u", project="p", profile="f")
        assert sqlite_store.delete_memory("knowledge", "k:ok") is True
        assert sqlite_store._conn.execute(
            "SELECT COUNT(*) FROM knowledge_memory WHERE id='k:ok'"
        ).fetchone()[0] == 0

    def test_delete_user_memories_rolls_back_when_cascade_fails(self, sqlite_store):
        sqlite_store.save_knowledge("k:u1", "general", "alpha", user_id="u")
        sqlite_store.save_task("u", "t1", "T", "open", [], {})
        sqlite_store._delete_memory_states = self._boom
        with pytest.raises(RuntimeError, match="injected cascade failure"):
            sqlite_store.delete_user_memories("u")
        assert sqlite_store._conn.execute(
            "SELECT COUNT(*) FROM knowledge_memory WHERE user_id='u'"
        ).fetchone()[0] == 1
        assert sqlite_store._conn.execute(
            "SELECT COUNT(*) FROM task_memory WHERE user_id='u'"
        ).fetchone()[0] == 1

    def test_delete_expired_rolls_back_when_cascade_fails(self, sqlite_store):
        sqlite_store.save_knowledge("k:old", "general", "alpha",
                                    user_id="u", project="p", profile="f")
        with sqlite_store._lock:
            sqlite_store._conn.execute(
                "UPDATE knowledge_memory SET last_access_at=?, updated_at=? "
                "WHERE id='k:old'",
                ("2020-01-01 00:00:00", "2020-01-01 00:00:00"),
            )
            sqlite_store._conn.commit()
        sqlite_store._delete_memory_states = self._boom
        with pytest.raises(RuntimeError, match="injected cascade failure"):
            sqlite_store.delete_expired({"knowledge": 30})
        assert sqlite_store._conn.execute(
            "SELECT COUNT(*) FROM knowledge_memory WHERE id='k:old'"
        ).fetchone()[0] == 1


class TestDeleteExpiredUnparseableTimestamp:
    """P1-6/P1-7 (v1.3.0): a timestamp SQLite cannot parse must never be
    treated as expired — that turned one malformed value into silent,
    unrecoverable deletion on the next TTL sweep.
    """

    def _set_timestamps(self, store, knowledge_id, last_access, updated):
        with store._lock:
            store._conn.execute(
                "UPDATE knowledge_memory SET last_access_at=?, updated_at=? "
                "WHERE id=?", (last_access, updated, knowledge_id))
            store._conn.commit()

    def test_unparseable_timestamp_is_kept(self, sqlite_store):
        sqlite_store.save_knowledge("k:garbage", "general", "alpha",
                                    user_id="u", project="p", profile="f")
        self._set_timestamps(sqlite_store, "k:garbage", "", "not-a-date")
        counts = sqlite_store.delete_expired({"knowledge": 30})
        assert counts.get("knowledge") == 0
        assert sqlite_store._conn.execute(
            "SELECT COUNT(*) FROM knowledge_memory WHERE id='k:garbage'"
        ).fetchone()[0] == 1

    def test_genuinely_old_row_is_still_deleted(self, sqlite_store):
        # Control for the test above: the sweep does fire on real timestamps,
        # so "kept" above means "unparseable", not "TTL never worked".
        sqlite_store.save_knowledge("k:old", "general", "alpha",
                                    user_id="u", project="p", profile="f")
        self._set_timestamps(sqlite_store, "k:old", "", "2020-01-01 00:00:00")
        counts = sqlite_store.delete_expired({"knowledge": 30})
        assert counts.get("knowledge") == 1
        assert sqlite_store._conn.execute(
            "SELECT COUNT(*) FROM knowledge_memory WHERE id='k:old'"
        ).fetchone()[0] == 0

    def test_mixed_batch_deletes_only_the_parseable_old_row(self, sqlite_store):
        sqlite_store.save_knowledge("k:old", "general", "alpha",
                                    user_id="u", project="p", profile="f")
        sqlite_store.save_knowledge("k:bad", "general", "beta",
                                    user_id="u", project="p", profile="f")
        sqlite_store.save_knowledge("k:new", "general", "gamma",
                                    user_id="u", project="p", profile="f")
        self._set_timestamps(sqlite_store, "k:old", "", "2020-01-01 00:00:00")
        self._set_timestamps(sqlite_store, "k:bad", "", "garbage")
        sqlite_store.delete_expired({"knowledge": 30})
        remaining = {r[0] for r in sqlite_store._conn.execute(
            "SELECT id FROM knowledge_memory").fetchall()}
        assert remaining == {"k:bad", "k:new"}


class _HeldStoreLock:
    """Hold ``store._lock`` in a helper thread for the duration of the block.

    RLock is re-entrant only within one thread, so any read path that takes the
    lock must block here — which is exactly what we want to observe.
    """

    def __init__(self, store):
        self.store = store
        self._held = threading.Event()
        self._release = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)

    def _run(self):
        with self.store._lock:
            self._held.set()
            self._release.wait(timeout=30)

    def __enter__(self):
        self._thread.start()
        assert self._held.wait(timeout=30), "helper thread never got the lock"
        return self

    def __exit__(self, *_exc):
        self._release.set()
        self._thread.join(timeout=30)
        return False


class TestReadPathsAreLocked:
    """P1-7 (v1.3.0): read paths used the shared connection without the lock,
    so a concurrent write could interleave cursors ("recursive use of
    cursors not allowed") or expose a half-applied batch.

    The concurrency smoke test below cannot prove this — CPython serialises
    enough of the sqlite3 module that an unlocked read usually survives by
    luck. The deterministic test holds the lock from another thread and checks
    that each read actually waits for it.
    """

    #: Read entry points that had no lock before the fix.
    READS = {
        "load_knowledge": lambda s: s.load_knowledge(),
        "load_users": lambda s: s.load_users(),
        "load_research_notes": lambda s: s.load_research_notes(),
        "search_knowledge_fts": lambda s: s.search_knowledge_fts("alpha"),
        "search_context": lambda s: s.search_context("u", "hi"),
        "search_transcripts": lambda s: s.search_transcripts("hi", user_id="u"),
        "get_memory_stats": lambda s: s.get_memory_stats(),
        "get_memory_state": lambda s: s.get_memory_state("knowledge", "k:1"),
        "get_evolution_chain": lambda s: s.get_evolution_chain("k:1"),
        "load_contexts": lambda s: s.load_contexts(),
        "get_table_names": lambda s: s.get_table_names(),
    }

    @pytest.mark.parametrize("name", sorted(READS))
    def test_read_waits_for_the_store_lock(self, sqlite_store, name):
        sqlite_store.save_knowledge("k:1", "general", "alpha beta",
                                    user_id="u", project="p", profile="f")
        sqlite_store.save_context("s:1", "u", [{"role": "user", "content": "hi"}],
                                  project="p", profile="default")
        read = self.READS[name]
        finished = threading.Event()
        error = []

        def _reader():
            try:
                read(sqlite_store)
            except Exception as exc:      # noqa: BLE001 - surfaced below
                error.append(exc)
            finally:
                finished.set()

        with _HeldStoreLock(sqlite_store):
            worker = threading.Thread(target=_reader, daemon=True)
            worker.start()
            # 0.25s is far longer than any of these reads needs on a temp DB.
            blocked = not finished.wait(timeout=0.25)
            del worker
        assert blocked, f"{name} did not take the store lock"
        assert finished.wait(timeout=30), f"{name} never completed"
        assert not error, f"{name} raised: {error!r}"

    def test_concurrent_reads_and_writes_do_not_raise(self, sqlite_store):
        errors = []

        def writer():
            try:
                for i in range(60):
                    sqlite_store.save_knowledge(
                        f"k:conc{i}", "general", f"alpha beta {i}",
                        user_id="u", project="p", profile="f")
            except Exception as exc:      # noqa: BLE001 - reported below
                errors.append(exc)

        def reader():
            try:
                for _ in range(60):
                    sqlite_store.load_knowledge()
                    sqlite_store.load_users()
                    sqlite_store.search_knowledge_fts("alpha", limit=5)
                    sqlite_store.get_memory_stats()
            except Exception as exc:      # noqa: BLE001 - reported below
                errors.append(exc)

        threads = [threading.Thread(target=writer),
                   threading.Thread(target=reader),
                   threading.Thread(target=reader)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=60)
        assert not errors, f"concurrent access raised: {errors!r}"


class TestLoadResearchNotesIsBounded:
    """P1-7 (v1.3.0): load_research_notes was the only loader without a LIMIT,
    reading the whole table on every recall.
    """

    @staticmethod
    def _seed(store, count):
        for i in range(count):
            store.save_research_note(f"n{i}", "u", f"topic {i}", f"body {i}")

    def test_explicit_limit_is_honoured(self, sqlite_store):
        self._seed(sqlite_store, 5)
        assert len(sqlite_store.load_research_notes(limit=2)) == 2

    def test_default_limit_applies(self, sqlite_store):
        sqlite_store._load_limit = 3
        self._seed(sqlite_store, 8)
        assert len(sqlite_store.load_research_notes()) == 3

    def test_scope_filters_still_work_with_limit(self, sqlite_store):
        sqlite_store.save_research_note("n:a", "alice", "t", "body", project="p")
        self._seed(sqlite_store, 5)      # user "u"
        rows = sqlite_store.load_research_notes(user_id="alice", limit=10)
        assert [r["id"] for r in rows] == ["n:a"]


class TestScopedReadsUseIndexes:
    """P1-7 (v1.3.0) / migration 15: the ORDER BY columns of the scoped and
    unbounded loaders are indexed, and the knowledge scope predicate is
    written as a seekable ``IN`` over the normalized value.
    """

    @staticmethod
    def _plan(store, sql, params=()):
        return [r[-1] for r in store._conn.execute(
            "EXPLAIN QUERY PLAN " + sql, params).fetchall()]

    def test_migration_15_indexes_exist(self, sqlite_store):
        names = {r[0] for r in sqlite_store._conn.execute(
            "SELECT name FROM sqlite_master WHERE type='index'").fetchall()}
        for expected in ("idx_context_updated", "idx_transcripts_updated",
                         "idx_evolution_created", "idx_context_user_updated",
                         "idx_transcripts_user_updated",
                         "idx_knowledge_scope_norm"):
            assert expected in names, f"Missing index: {expected}"

    def test_schema_version_is_at_least_15(self, sqlite_store):
        assert sqlite_store.get_schema_version() >= 15

    def test_unscoped_context_load_orders_by_index(self, sqlite_store):
        plan = self._plan(
            sqlite_store,
            "SELECT * FROM context_memory ORDER BY updated_at DESC LIMIT ?",
            (100,))
        assert any("idx_context_updated" in step for step in plan), plan
        assert not any("TEMP B-TREE" in step for step in plan), plan

    def test_scoped_context_read_uses_composite_index(self, sqlite_store):
        plan = self._plan(
            sqlite_store,
            "SELECT * FROM context_memory WHERE user_id = ? AND profile = ? "
            "AND messages NOT IN ('[]', '') ORDER BY updated_at DESC LIMIT ?",
            ("u", "default", 3))
        assert any("idx_context_user_updated" in step for step in plan), plan
        assert not any("TEMP B-TREE" in step for step in plan), plan

    def test_scoped_transcript_read_uses_composite_index(self, sqlite_store):
        plan = self._plan(
            sqlite_store,
            "SELECT * FROM session_transcripts WHERE user_id = ? "
            "ORDER BY updated_at DESC LIMIT ?",
            ("u", 100))
        assert any("idx_transcripts_user_updated" in step for step in plan), plan
        assert not any("TEMP B-TREE" in step for step in plan), plan

    def test_evolution_chain_orders_by_index(self, sqlite_store):
        plan = self._plan(
            sqlite_store, "SELECT * FROM knowledge_evolution ORDER BY created_at DESC")
        assert any("idx_evolution_created" in step for step in plan), plan

    def test_knowledge_scope_predicate_is_seekable(self, sqlite_store):
        from core.storage.sqlite_store import _knowledge_scope_where
        scope, params = _knowledge_scope_where("alice", "projA", "work")
        sql = ("SELECT * FROM knowledge_memory WHERE "
               + " AND ".join(scope) + " ORDER BY updated_at DESC LIMIT ?")
        plan = self._plan(sqlite_store, sql, tuple(params) + (5,))
        assert any("idx_knowledge_scope_norm" in step for step in plan), plan


class TestScopePredicateEquivalence:
    """P1-7 (v1.3.0): the OR-chain -> normalized ``IN`` rewrite must not change
    which rows are visible. Legacy rows carry NULL/'' in project/profile, so
    the equivalence has to be checked across those values.
    """

    USERS = ["default", "alice", "bob"]
    SCOPES = [None, "", "default", "alice", "projA", "work"]

    def _seed(self, store):
        i = 0
        for u in self.USERS:
            for p in (None, "", "default", "projA"):
                for f in (None, "", "default", "work"):
                    i += 1
                    store.save_knowledge(f"k:{i}", "general", f"body {i}",
                                         user_id=u, project=p, profile=f)

    @staticmethod
    def _legacy_where(user_id, project, profile):
        """The pre-fix predicate: OR-chains over exact values."""
        where, params = [], []
        if user_id is not None:
            where.append("(user_id = ? OR user_id = 'default')")
            params.append(user_id)
        if project is not None:
            where.append("(project = ? OR project IS NULL OR project = '')")
            params.append(project)
        if profile is not None:
            where.append("(profile = ? OR profile IS NULL OR profile = '')")
            params.append(profile)
        return where, params

    def test_normalized_predicate_matches_legacy_or_form(self, sqlite_store):
        from core.storage.sqlite_store import _knowledge_scope_where
        self._seed(sqlite_store)
        combos = 0
        for user_id in self.SCOPES:
            for project in self.SCOPES:
                for profile in self.SCOPES:
                    combos += 1
                    legacy_w, legacy_p = self._legacy_where(
                        user_id, project, profile)
                    legacy_sql = "SELECT id FROM knowledge_memory"
                    if legacy_w:
                        legacy_sql += " WHERE " + " AND ".join(legacy_w)
                    legacy = {r[0] for r in sqlite_store._conn.execute(
                        legacy_sql, legacy_p).fetchall()}

                    new_w, new_p = _knowledge_scope_where(
                        user_id, project, profile)
                    new_sql = "SELECT id FROM knowledge_memory"
                    if new_w:
                        new_sql += " WHERE " + " AND ".join(new_w)
                    new = {r[0] for r in sqlite_store._conn.execute(
                        new_sql, new_p).fetchall()}

                    assert new == legacy, (
                        f"scope ({user_id!r}, {project!r}, {profile!r}) "
                        f"diverged: missing={legacy - new} extra={new - legacy}")
        assert combos == len(self.SCOPES) ** 3

    def test_search_knowledge_like_without_scope_args_is_well_formed(self, sqlite_store):
        # The redundant WHERE-OR-chain removal once left a bare `WHERE`.
        # No scope arguments must still produce valid SQL.
        sqlite_store.save_knowledge("k:1", "general", "alpha beta",
                                    user_id="u", project="p", profile="f")
        rows = sqlite_store.search_knowledge_like("alpha")
        assert [r["id"] for r in rows] == ["k:1"]


class TestKnowledgeFtsUpdateTrigger:
    """P2 (v1.3.0): the FTS update trigger used to re-index on ANY column
    change, so the metadata-only json_set the lifecycle writes on every
    recall re-tokenized a row whose indexed terms had not changed.

    `total_changes` is the detector: an UPDATE that does not fire the trigger
    counts 1 (the row itself), one that fires it counts 9 (the row plus the
    delete+insert into the FTS index and its shadow tables). Docsize cannot
    tell the two apart — re-indexing identical text reproduces the same size.
    """

    #: The row update plus the trigger's delete+insert and shadow-table writes.
    # v1.3.2 (Phase 0): knowledge now also has a trigram shadow index, so a
    # content/scope update fires BOTH triggers (9 + 8 = 17 changes); builds
    # without trigram support still observe the single-index delta of 9.
    REINDEXED = 17
    REINDEXED_SINGLE = 9
    NO_TRIGGER = 1

    @classmethod
    def _expected_reindex_delta(cls, store) -> int:
        return cls.REINDEXED if getattr(store, "_fts_trigram_available", False) else cls.REINDEXED_SINGLE

    @staticmethod
    def _changes_for(store, sql):
        before = store._conn.total_changes
        with store._lock:
            store._conn.execute(sql)
            store._conn.commit()
        return store._conn.total_changes - before

    def test_metadata_only_update_does_not_reindex(self, sqlite_store):
        sqlite_store.save_knowledge("k:1", "general", "alpha beta gamma",
                                    user_id="u", project="p", profile="f")
        delta = self._changes_for(
            sqlite_store,
            "UPDATE knowledge_memory "
            "SET metadata=json_set(COALESCE(metadata,'{}'),"
            "'$.trust_score', 0.9) WHERE id='k:1'")
        assert delta == self.NO_TRIGGER
        # The index still answers for the untouched terms.
        assert len(sqlite_store.search_knowledge_fts("alpha")) == 1

    def test_timestamp_only_update_does_not_reindex(self, sqlite_store):
        sqlite_store.save_knowledge("k:1", "general", "alpha beta",
                                    user_id="u", project="p", profile="f")
        delta = self._changes_for(
            sqlite_store,
            "UPDATE knowledge_memory SET updated_at=datetime('now') WHERE id='k:1'")
        assert delta == self.NO_TRIGGER

    def test_trust_score_only_update_does_not_reindex(self, sqlite_store):
        # The lifecycle's recall-path write: trust/cognitive position only.
        sqlite_store.save_knowledge("k:1", "general", "alpha beta",
                                    user_id="u", project="p", profile="f")
        delta = self._changes_for(
            sqlite_store,
            "UPDATE knowledge_memory SET trust_score=0.9 WHERE id='k:1'")
        assert delta == self.NO_TRIGGER

    def test_content_update_does_reindex(self, sqlite_store):
        sqlite_store.save_knowledge("k:1", "general", "alpha beta gamma",
                                    user_id="u", project="p", profile="f")
        delta = self._changes_for(
            sqlite_store,
            "UPDATE knowledge_memory SET content='delta epsilon' WHERE id='k:1'")
        assert delta == self._expected_reindex_delta(sqlite_store)
        assert sqlite_store.search_knowledge_fts("alpha") == []
        assert len(sqlite_store.search_knowledge_fts("delta")) == 1

    def test_renaming_scope_columns_reindexes(self, sqlite_store):
        # The trigger must still fire when an indexed (UNINDEXED-but-stored)
        # column changes, otherwise a moved row keeps answering the old scope.
        sqlite_store.save_knowledge("k:1", "general", "alpha", user_id="u1")
        assert len(sqlite_store.search_knowledge_fts("alpha", user_id="u1")) == 1
        delta = self._changes_for(
            sqlite_store,
            "UPDATE knowledge_memory SET user_id='u2' WHERE id='k:1'")
        assert delta == self._expected_reindex_delta(sqlite_store)
        assert sqlite_store.search_knowledge_fts("alpha", user_id="u1") == []
        assert len(sqlite_store.search_knowledge_fts("alpha", user_id="u2")) == 1
