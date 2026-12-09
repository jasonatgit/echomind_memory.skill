"""Migration regressions for databases created by older releases."""

import sqlite3

from core.storage.schema import LATEST_SCHEMA_VERSION
from core.storage.sqlite_store import SqliteStore


def _make_v13_db_with_legacy_user_memory(path):
    """Build an otherwise-complete v13 database with the old user_memory.

    The old v3 rebuild DDL omitted created_at. Fresh databases get it from
    BASE_SCHEMA_SQL, which is why the normal test fixture never exposed the
    migration-14 ``no such column`` failure.
    """
    setup = SqliteStore(db_path=str(path))
    setup.connect()
    try:
        setup.ensure_tables()
    finally:
        setup.close()

    conn = sqlite3.connect(path)
    conn.execute("DROP TABLE user_memory")
    conn.execute("""
        CREATE TABLE user_memory (
            user_id TEXT NOT NULL,
            profile TEXT NOT NULL DEFAULT 'default',
            preferences TEXT DEFAULT '{}',
            habits TEXT DEFAULT '{}',
            history TEXT DEFAULT '[]',
            last_updated TEXT DEFAULT (datetime('now')),
            version INTEGER DEFAULT 1,
            last_access_at TEXT DEFAULT '',
            PRIMARY KEY (user_id, profile)
        )
    """)
    conn.execute(
        "INSERT INTO user_memory "
        "(user_id, profile, preferences, habits, history, last_updated, version, last_access_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        ("legacy", "default", '{"language": "python"}', "{}", "[]",
         "2020-01-01 00:00:00", 1, ""),
    )
    conn.execute("PRAGMA user_version = 13")
    conn.commit()
    conn.close()


def test_v13_missing_user_created_at_migrates_without_aborting(tmp_path):
    db_path = tmp_path / "legacy-v13.db"
    _make_v13_db_with_legacy_user_memory(db_path)

    store = SqliteStore(db_path=str(db_path))
    store.connect()
    try:
        store.ensure_tables()
        assert store.get_schema_version() == LATEST_SCHEMA_VERSION

        # The missing column is deliberately not invented; user_memory's real
        # timestamp field is last_updated.
        cols = {row[1] for row in store._conn.execute(
            "PRAGMA table_info(user_memory)")}
        assert "created_at" not in cols
        assert "last_updated" in cols

        users = store.load_users()
        assert any(u["user_id"] == "legacy" for u in users)
        assert store._conn.execute(
            "SELECT COUNT(*) FROM user_memory").fetchone()[0] == 1
    finally:
        store.close()
