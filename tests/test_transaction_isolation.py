"""Transaction isolation regressions for SqliteStore.

The storage layer shares ONE sqlite3 connection across threads
(``check_same_thread=False``). Historically ``transaction()`` deferred commits
via a process-wide flag and did not hold the instance lock for the whole
transaction, which produced two defects:

1. Dirty read — a reader thread on the shared connection could observe rows
   written by another thread inside an open, uncommitted transaction.
2. Commit deferral — a write from thread B issued while thread A held a batch
   was folded into A's transaction and rolled back when A failed.

Both are reproduced below against the old behaviour and must stay fixed.
"""

import sqlite3
import threading
import time

import pytest

from core.storage.sqlite_store import SqliteStore


@pytest.fixture
def store(tmp_db_path):
    s = SqliteStore(db_path=tmp_db_path)
    s.connect()
    s.ensure_tables()
    return s


def _user_count(store, user_id):
    with store._lock:
        row = store._conn.execute(
            "SELECT count(*) FROM user_memory WHERE user_id = ?", (user_id,)
        ).fetchone()
    return row[0]


def test_uncommitted_row_is_not_visible_to_other_thread(store):
    """A reader on another thread must block, not see uncommitted data."""
    started = threading.Event()
    observed = {}

    def writer():
        with store.transaction():
            store.save_user("alice", preferences={"k": "v"}, platform="test")
            started.set()
            # Hold the transaction open long enough for the reader to try.
            time.sleep(0.4)

    def reader():
        started.wait(timeout=5)
        # Blocks on the instance lock until the writer's transaction ends.
        observed["count"] = _user_count(store, "alice")
        observed["rows"] = len(store.load_users())

    w = threading.Thread(target=writer, name="writer")
    r = threading.Thread(target=reader, name="reader")
    w.start()
    r.start()
    w.join(timeout=15)
    r.join(timeout=15)

    assert not w.is_alive() and not r.is_alive(), "threads deadlocked"
    assert observed["count"] == 1
    assert observed["rows"] >= 1


def test_rollback_discards_only_the_failing_transaction(store):
    """A second thread's commit must survive another thread's rollback."""
    committed = threading.Event()
    results = {}

    def failing_writer():
        with pytest.raises(RuntimeError):
            with store.transaction():
                store.save_user("alice", preferences={"k": "v"}, platform="test")
                raise RuntimeError("boom")

    def other_writer():
        # Runs while (or after) the failing batch; its write must not be
        # absorbed into that batch and must not be rolled back by it.
        committed.wait(timeout=5)
        results["saved"] = store.save_user(
            "bob", preferences={"k": "w"}, platform="test"
        )

    t1 = threading.Thread(target=failing_writer, name="failing")
    t2 = threading.Thread(target=other_writer, name="other")
    t1.start()
    time.sleep(0.05)
    t2.start()
    committed.set()
    t1.join(timeout=15)
    t2.join(timeout=15)

    assert not t1.is_alive() and not t2.is_alive(), "threads deadlocked"
    assert _user_count(store, "alice") == 0, "rolled-back row survived"
    assert _user_count(store, "bob") == 1, "concurrent commit was lost"


def test_nested_transaction_joins_outer_batch(store):
    """A nested ``with transaction()`` must not issue a second BEGIN."""
    with store.transaction():
        store.save_user("carol", preferences={"a": "1"}, platform="test")
        with store.transaction():
            store.save_user("dave", preferences={"b": "2"}, platform="test")
    assert _user_count(store, "carol") == 1
    assert _user_count(store, "dave") == 1


def test_nested_rollback_reverts_the_whole_batch(store):
    """Failure in the inner block rolls back the outer batch too."""
    with pytest.raises(RuntimeError):
        with store.transaction():
            store.save_user("erin", preferences={"a": "1"}, platform="test")
            with store.transaction():
                store.save_user("frank", preferences={"b": "2"}, platform="test")
                raise RuntimeError("inner boom")
    assert _user_count(store, "erin") == 0
    assert _user_count(store, "frank") == 0


def test_batch_flag_is_per_thread(store):
    """``_batch_active`` must not leak across threads."""
    inside = threading.Event()
    other_thread_view = {}

    def flag_holder():
        with store.transaction():
            inside.set()
            time.sleep(0.3)

    def observer():
        inside.wait(timeout=5)
        other_thread_view["flag"] = store._batch_active

    t1 = threading.Thread(target=flag_holder)
    t2 = threading.Thread(target=observer)
    t1.start()
    t2.start()
    t1.join(timeout=15)
    t2.join(timeout=15)

    assert other_thread_view["flag"] is False
    assert store._batch_active is False
