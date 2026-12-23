# EchoMind Memory — SQLite Storage Layer (9 memory types)
# Fix: WAL Enable + write lock + threading import + datetime import

import functools
import json
import logging
import os
import re
import sqlite3
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

# v1.2.18 refactor (P3): keys/rows/schema split out. Re-exported here so
# `from core.storage.sqlite_store import stable_memory_key` etc. keep working.
from .keys import stable_memory_key  # noqa: E402
from .rows import (  # noqa: E402
    _normalize_row, _safe_json_loads, _NULLABLE_TEXT_COLS, _JSON_DEFAULTS,
)
from .schema import (  # noqa: E402
    SCHEMA_VERSION, LATEST_SCHEMA_VERSION, REQUIRED_TABLES,
    _MIGRATIONS, _PROFILE_TABLES,
    BASE_SCHEMA_SQL, PROFILE_INDEX_SQL, _LANG_TABLES,
)


DB_DIR = Path.home() / ".echomind"
DB_PATH = DB_DIR / "memory.db"

# load_* methods use this default LIMIT to prevent unbounded memory growth
# on databases with very large record counts. B8 fix: align with the agents'
# MAX_ITEMS (5000) so a truncation here does not silently drop records the
# in-memory store is expected to hold; memory for 5000 rows is bounded and
# acceptable, and the previous 1000 caused silent, unrecoverable drift.
#
# P2-5 (v1.2.16 audit): a DB over _LOAD_LIMIT per type is still fully
# queryable via query_memory / structured paths (they hit SQL directly); the
# cap only bounds what is mirrored in RAM, so retrieval beyond the window is
# served from the DB. A warning is logged when truncation happens. Bump the
# constant (or make it configurable) only when in-memory agents must serve
# >5000 records at once.
_LOAD_LIMIT = 5000

# Canonical stored timestamp shape (see _norm_ts).
_TS_RE = re.compile(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$")

# Migration 14 is a list of ``UPDATE <table> SET <column> = ...`` statements.
# A table upgraded through the old v3 user_memory rebuild can predate the
# column the migration wants to normalize (the production v13 database lacks
# ``user_memory.created_at``). Detect that target from the statement itself so
# the migration can skip a column that never existed instead of aborting the
# whole upgrade with ``no such column``.
_MIGRATION_UPDATE_RE = re.compile(
    r"^\s*UPDATE\s+([A-Za-z_][A-Za-z0-9_]*)\s+SET\s+([A-Za-z_][A-Za-z0-9_]*)\s*=",
    re.IGNORECASE,
)


def _update_targets_missing_column(conn: sqlite3.Connection, stmt: str) -> bool:
    """True when *stmt* updates a table/column that does not exist.

    Only used by migration 14 (timestamp normalization). A missing table or
    column carries no malformed value to normalize, so skipping it is safer
    than aborting the upgrade or inventing a synthetic column.
    """
    match = _MIGRATION_UPDATE_RE.match(stmt or "")
    if not match:
        return False
    table, column = match.groups()
    try:
        cols = {row[1] for row in conn.execute(f'PRAGMA table_info("{table}")')}
    except sqlite3.DatabaseError:
        return True
    return column not in cols

# FTS5's unicode61 tokenizer treats a contiguous Chinese phrase as one token.
# These terms are intentionally local to the storage layer: they are the
# English words that otherwise make an OR query match almost every row.
_FTS_STOPWORDS = {
    "the", "a", "an", "and", "or", "of", "to", "in", "on", "for", "with",
    "is", "are", "was", "were", "be", "been", "being", "did", "do", "does",
    "what", "which", "who", "whom", "when", "where", "why", "how", "much",
    "many", "long", "this", "that", "these", "those", "it", "its", "my", "i",
    "you", "your", "me", "we", "our", "they", "their", "he", "she", "his",
    "her", "as", "at", "by", "from", "about", "into", "over", "after",
    "before", "if", "then", "than", "not", "no", "can", "could", "would",
    "should", "may", "might", "will", "just", "current", "currently",
}


def _fts_query_terms(query: str, limit: int = 12) -> List[str]:
    """Return safe FTS terms, dropping stopwords and one-character noise."""
    terms = []
    for token in re.findall(r"[a-z0-9_]+|[\u4e00-\u9fff]+",
                            str(query or "").lower()):
        if len(token) <= 1 or token in _FTS_STOPWORDS:
            continue
        if token not in terms:
            terms.append(token)
        if len(terms) >= limit:
            break
    return terms


def _lexical_query_terms(query: str, limit: int = 32) -> List[str]:
    """Extract ASCII words plus CJK 2-4 character grams for DB LIKE search.

    CJK has no whitespace segmentation in normal Chinese prose. Using the whole
    run as one LIKE pattern makes "如何配置FTS5" miss a row containing
    "如何配置FTS5的方法"; overlapping grams provide bounded, deterministic
    recall without an external tokenizer.
    """
    text = str(query or "").lower()
    terms: List[str] = []

    def add(term: str):
        if len(term) <= 1 or term in _FTS_STOPWORDS:
            return
        if term not in terms:
            terms.append(term)

    for token in re.findall(r"[a-z0-9_]+", text):
        add(token)

    for run in re.findall(r"[\u4e00-\u9fff]+", text):
        if len(run) <= 1:
            continue
        # Longer grams rank better; 2-grams keep recall when the user's wording
        # differs by a character from the stored phrasing.
        for size in (4, 3, 2):
            if size > len(run):
                continue
            for i in range(len(run) - size + 1):
                add(run[i:i + size])
                if len(terms) >= limit:
                    return terms
    return terms[:limit]


def _like_escape(value: str) -> str:
    return (str(value).replace("\\", "\\\\")
            .replace("%", "\\%").replace("_", "\\_"))


def _norm_ts(value) -> str:
    """Normalize a timestamp to the canonical ``YYYY-MM-DD HH:MM:SS`` form.

    The schema's ``datetime('now')`` default and the ISO form produced by
    ``datetime.isoformat()`` (``2026-12-01T10:00:00+00:00``) are not comparable
    as strings: ``'T'`` (0x54) sorts above ``' '`` (0x20), so an older
    ISO-written row sorts as if it were newer than a newer space-written row.
    Every write path funnels through here so a single format is stored.
    Values without a timezone are treated as UTC (the SQLite default).
    Returns the input unchanged when it cannot be parsed, so a malformed
    legacy value is preserved rather than silently replaced by "now".
    """
    if value is None or value == "":
        return ""
    if isinstance(value, datetime):
        dt = value
    else:
        text = str(value).strip()
        if not text:
            return ""
        try:
            dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            return text
    if dt.tzinfo is not None:
        dt = dt.astimezone(timezone.utc)
    return dt.strftime("%Y-%m-%d %H:%M:%S")


def _ts_sort_key(value) -> str:
    """Sort key for a stored timestamp: canonical form, legacy-tolerant.

    Unparseable values sort last on a descending sort (the lowest key) instead
    of jumping ahead of real timestamps just because their first character
    happens to be large. ``_norm_ts`` preserves the original text on purpose,
    so parseability is re-checked here.
    """
    text = _norm_ts(value)
    if not text or not _TS_RE.match(text):
        return "0000-00-00 00:00:00"
    return text


def _lexical_relevance(content: str, terms: List[str]) -> tuple[float, int]:
    """Return (0.5..1.0 relevance, hit count) for a LIKE candidate."""
    text = str(content or "").lower()
    hits = sum(1 for term in terms if term in text)
    coverage = hits / max(1, len(terms))
    return round(0.5 + 0.5 * coverage, 4), hits


def _fts_relevance(rank: float) -> float:
    """Map FTS5 bm25 rank to a monotonic 0.5..1.0 relevance.

    bm25() returns negative values and a larger magnitude means a better match.
    The 0.5 floor keeps FTS candidates comparable with the legacy agent's
    relevance range while preserving the BM25 ordering.
    """
    magnitude = abs(float(rank or 0.0))
    return round(0.5 + 0.5 * (magnitude / (1.0 + magnitude)), 6)


def _knowledge_scope_where(user_id: str = None, project: str = None,
                           profile: str = None, prefix: str = ""):
    """Build the shared tenant/project/profile predicate for knowledge rows.

    ``default`` is the real default project/profile, not a shared bucket.
    NULL and empty values remain legacy-compatible for rows written before the
    columns were introduced. The only implicit sharing is the global-default
    user, matching the legacy knowledge agent.
    """
    def col(name: str) -> str:
        return f"{prefix}.{name}" if prefix else name

    where: List[str] = []
    params: List[Any] = []
    # P1-7 (v1.3.0 audit): the predicates used to be written as OR-chains
    # (`user_id = ? OR user_id = 'default'`, `project = ? OR project IS NULL
    # OR project = ''`). SQLite can only use a leading column of an index for
    # an OR-chain, so every scoped read fell back to idx_knowledge_user plus a
    # full sort. `IN` over a normalized value is the same set — the
    # differential test covers NULL/''/'default' combinations — and is
    # seekable by the expression index created in migration 15.
    if user_id is not None:
        where.append(f"{col('user_id')} IN (?, 'default')")
        params.append(user_id)
    if project is not None:
        where.append(f"COALESCE({col('project')}, '') IN (?, '')")
        params.append(project)
    if profile is not None:
        where.append(f"COALESCE({col('profile')}, '') IN (?, '')")
        params.append(profile)
    return where, params


def _tag_filter_sql(tags: List[str], tags_match_all: bool = False,
                    column: str = "tags"):
    """Return an exact, case-insensitive JSON-array tag predicate and params.

    Filtering in SQL before LIMIT prevents a sparse tag from being starved by
    the candidate window. ``json_valid`` keeps malformed legacy values from
    aborting the query; they simply do not match, as in the Python filter.
    """
    values = [t.strip() for t in (tags or [])
              if isinstance(t, str) and t.strip()]
    if not values:
        return "", []
    clauses = []
    for _ in values:
        clauses.append(
            f"(CASE WHEN json_valid({column}) THEN EXISTS ("
            f"SELECT 1 FROM json_each({column}) "
            "WHERE LOWER(CAST(json_each.value AS TEXT)) = LOWER(?)) "
            "ELSE 0 END)")
    joiner = " AND " if tags_match_all else " OR "
    return "(" + joiner.join(clauses) + ")", values


def _knowledge_row_to_record(row) -> Dict:
    """Normalize a knowledge_memory row into the agent-shaped record.

    Column-backed fields are authoritative; metadata defaults are only filled
    with ``setdefault`` so an existing metadata value still wins. This keeps
    FTS and legacy loads returning the same shape (profile/project/session/
    origin/tags/trust/domain), which is required for filters and scoring.
    """
    r = _normalize_row(row)
    meta = _safe_json_loads(r.get("metadata"), {})
    if not isinstance(meta, dict):
        meta = {}
    else:
        meta = dict(meta)
    prerequisites = _safe_json_loads(r.get("prerequisites"), [])
    if not isinstance(prerequisites, list):
        prerequisites = []
    tags = _safe_json_loads(r.get("tags"), [])
    if not isinstance(tags, list):
        tags = []

    trust = r.get("trust_score")
    trust = 0.5 if trust is None else trust

    meta.setdefault("id", r.get("id", ""))
    meta.setdefault("project", r.get("project", "default"))
    meta.setdefault("profile", r.get("profile", "default"))
    meta.setdefault("session_id", r.get("session_id", ""))
    meta.setdefault("session_title", r.get("session_title", ""))
    meta.setdefault("tags", tags)
    meta.setdefault("entry_type", r.get("entry_type", "fact"))
    meta.setdefault("prerequisites", prerequisites)
    meta.setdefault("output_template", r.get("output_template", ""))
    meta.setdefault("origin_platform", r.get("origin_platform", ""))
    meta.setdefault("origin_client", r.get("origin_client", ""))
    meta.setdefault("parent_id", r.get("parent_id", ""))
    meta.setdefault("chunk_index", r.get("chunk_index"))
    meta.setdefault("chunk_total", r.get("chunk_total"))
    meta.setdefault("access_count", r.get("access_count") or 0)
    meta.setdefault("trust_score", trust)
    if "category" not in meta and "domain" in r:
        meta["category"] = r["domain"]

    record = dict(r)
    record.update({
        "metadata": meta,
        "prerequisites": prerequisites,
        "tags": tags,
        "project": r.get("project", "default"),
        "profile": r.get("profile", "default"),
        "domain": r.get("domain") or "",
        "trust_score": trust,
        "session_id": r.get("session_id", ""),
        "session_title": r.get("session_title", ""),
        "origin_platform": r.get("origin_platform", ""),
        "origin_client": r.get("origin_client", ""),
    })
    return record


# _MIGRATIONS / _PROFILE_TABLES / SCHEMA_VERSION now live in core/storage/schema.py
# and are imported at the top of this module.


# ── SQLite BUSY retry decorator (Fix 3: concurrent write protection) ──────────

MAX_RETRIES = 3
RETRY_DELAY_MS = 100  # initial delay 100ms, exponential backoff


def _require_conn(method):
    """Decorator: raise RuntimeError if DB not connected (instead of silent return)."""
    @functools.wraps(method)
    def wrapper(self, *args, **kwargs):
        if not self._conn:
            raise RuntimeError(
                f"{method.__name__}: SQLite not connected. Call connect() first."
            )
        return method(self, *args, **kwargs)
    return wrapper


def with_retry_on_busy(max_retries=MAX_RETRIES):
    """Decorator to auto-retry on SQLITE_BUSY.

    WAL + busy_timeout resolves most concurrency conflicts,
    this decorator handles edge-case write failures.
    """
    def decorator(func):
        @functools.wraps(func)
        def wrapper(self, *args, **kwargs):
            last_exc = None
            delay = RETRY_DELAY_MS / 1000.0
            for attempt in range(max_retries):
                try:
                    return func(self, *args, **kwargs)
                except sqlite3.OperationalError as e:
                    # P2-4 (v1.2.16 audit): match on the SQLite error code, not
                    # the English message string. "database is locked" covers
                    # contention within a single connection, but an overloaded
                    # table (or a busy_timeout expiry) surfaces as
                    # "database table is locked: ..." / errno 5, which the
                    # string check turned into a hard failure. errno 5 is
                    # SQLITE_BUSY regardless of wording.
                    if not (getattr(e, "sqlite_errorcode", None) == 5
                            or "locked" in str(e)):
                        raise
                    last_exc = e
                    if attempt < max_retries - 1:
                        time.sleep(delay)
                        delay *= 2  # exponential backoff
            raise RuntimeError(
                f"Write failed after {max_retries} retries: {last_exc}"
            ) from last_exc
        return wrapper
    return decorator


class SqliteStore:
    """SQLite Persistent storage — manage 9 memory data tables"""

    _PRAGMA_RE = re.compile(
        r"^[A-Za-z_][A-Za-z0-9_]*(?:\s*=\s*-?[A-Za-z0-9_.\-]+)?$")

    def __init__(self, db_path: str = None, pragmas: List[str] = None,
                 load_limit: int = None, fts_all_tables: bool = None,
                 fts_trigram_enabled: bool = None):
        self.db_path = db_path or str(DB_PATH)
        self._load_limit = int(load_limit or _LOAD_LIMIT)
        Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        self._conn: Optional[sqlite3.Connection] = None
        self._lock: Optional[threading.RLock] = None
        # Batch state is per-thread: `transaction()` used to flip a process-wide
        # flag, so a concurrent writer on the shared connection had its commit
        # deferred into (and lost with) another thread's batch.
        self._batch_state = threading.local()
        self._batch_active = False
        # Optional ``db.pragmas`` list from config (e.g. "cache_size=-64000").
        # Applied after the built-in defaults in connect(); entries that do not
        # look like a plain PRAGMA key[=value] are skipped (no SQL injection
        # surface from a config file).
        self._pragmas = [p for p in (pragmas or []) if isinstance(p, str)]
        self._fts_enabled = False
        self._wal_enabled = True
        # v1.3.2 (Phase 0): full-table FTS + CJK trigram, default on.
        self._fts_all_tables = True if fts_all_tables is None else bool(fts_all_tables)
        self._fts_trigram_enabled = True if fts_trigram_enabled is None else bool(fts_trigram_enabled)
        self._fts_trigram_available = False
        self._aux_fts_enabled: Dict[str, bool] = {}

    @property
    def _batch_active(self) -> bool:
        """True only while *this* thread is inside ``transaction()``."""
        return bool(getattr(self._batch_state, "active", False))

    @_batch_active.setter
    def _batch_active(self, value: bool):
        self._batch_state.active = bool(value)

    def connect(self):
        self._conn = sqlite3.connect(self.db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        # Force checkpoint stale WAL from previous unclean shutdown
        try:
            self._conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        except sqlite3.OperationalError:
            pass
        # WAL is not available on every filesystem (e.g. some network mounts);
        # silently degrading would remove the concurrency guarantees that the
        # rest of this class relies on, so surface it instead of ignoring it.
        try:
            mode_row = self._conn.execute("PRAGMA journal_mode=WAL").fetchone()
            mode = (mode_row[0] if mode_row else "") or ""
            if str(mode).lower() != "wal":
                logger.warning(
                    "journal_mode=WAL not applied (got %r); concurrent read/write "
                    "behaviour will be degraded on this filesystem", mode,
                )
                self._wal_enabled = False
            else:
                self._wal_enabled = True
        except sqlite3.Error as e:
            logger.warning("journal_mode=WAL failed: %s", e)
            self._wal_enabled = False
        self._conn.execute("PRAGMA busy_timeout=10000")
        self._conn.execute("PRAGMA synchronous=NORMAL")
        self._conn.execute("PRAGMA foreign_keys=ON")
        for pragma in self._pragmas:
            stmt = pragma.strip()
            if stmt.lower().startswith("pragma "):
                stmt = stmt[7:].strip()
            if not self._PRAGMA_RE.match(stmt):
                logger.warning("Ignoring malformed db.pragmas entry: %r", pragma)
                continue
            try:
                self._conn.execute(f"PRAGMA {stmt}")
            except sqlite3.Error as e:
                logger.warning("db.pragmas entry %r failed: %s", pragma, e)
        self._lock = threading.RLock()
        logger.info(f"Connected to SQLite: {self.db_path} (WAL + busy_timeout=10000)")

    def ensure_tables(self):
        """Create complete 9 memory data tables"""
        if not self._conn:
            return
        with self._lock:
            self._conn.executescript(BASE_SCHEMA_SQL)
            self._maybe_commit()
            self._migrate_existing_tables()
            # build profile index after migration (ensure profile column exists)
            self._conn.executescript(PROFILE_INDEX_SQL)
            self._maybe_commit()
            # Auto-migrate: add language column to existing databases (idempotent)
            for table in _LANG_TABLES:
                try:
                    self._conn.execute(
                        f"ALTER TABLE {table} ADD COLUMN language TEXT DEFAULT ''"
                    )
                    logger.debug("Migration: added language column to %s", table)
                except sqlite3.OperationalError:
                    pass
            # Auto-migrate: backfill metadata.category from domain column (idempotent)
            try:
                self._conn.execute("""
                    UPDATE knowledge_memory
                    SET metadata = json_set(metadata, '$.category', domain)
                    WHERE json_extract(metadata, '$.category') IS NULL
                """)
                self._maybe_commit()
            except sqlite3.OperationalError:
                pass
            logger.info("All 9 memory tables ensured")
        # Note: _run_schema_migrations() intentionally OUTSIDE the lock to avoid
        # deadlock — it manages its own transaction with BEGIN IMMEDIATE.
        self._run_schema_migrations()
        self._ensure_knowledge_fts()
        if self._fts_all_tables:
            self._ensure_aux_fts()

    def _probe_fts_trigram(self) -> bool:
        """Probe whether this SQLite build supports FTS5 trigram tokenizer."""
        try:
            self._conn.execute(
                "CREATE VIRTUAL TABLE IF NOT EXISTS temp._echomind_trigram_probe "
                "USING fts5(x, tokenize='trigram')")
            self._conn.execute("DROP TABLE IF EXISTS temp._echomind_trigram_probe")
            return True
        except sqlite3.DatabaseError:
            return False

    @staticmethod
    def _aux_fts_specs() -> Dict[str, Dict[str, Any]]:
        """v1.3.2 (Phase 0): auxiliary FTS5 specs over existing memory tables."""
        return {
            "experience_fts": {
                "table": "experience_memory",
                "cols": ["summary", "task_type", "steps_sequence"],
                "unindexed": ["id", "user_id", "project", "profile", "tags"],
            },
            "task_fts": {
                "table": "task_memory",
                "cols": ["title", "steps", "session_title"],
                "unindexed": ["id", "user_id", "project", "profile", "tags"],
            },
            "research_fts": {
                "table": "research_papers",
                "cols": ["title", "abstract", "keywords", "key_points"],
                "unindexed": ["id", "user_id", "project", "profile"],
            },
            "notes_fts": {
                "table": "research_notes",
                "cols": ["topic", "content"],
                "unindexed": ["id", "user_id", "project", "profile", "tags"],
            },
            "transcripts_fts": {
                "table": "session_transcripts",
                "cols": ["messages", "compressed_summary", "key_decisions"],
                "unindexed": ["session_id", "user_id", "project", "profile"],
            },
        }

    def _ensure_aux_fts(self):
        """Create auxiliary FTS5 indexes/triggers for non-knowledge tables."""
        if not self._conn:
            return
        self._fts_trigram_available = bool(
            self._fts_trigram_enabled and self._probe_fts_trigram())
        for fts_name, spec in self._aux_fts_specs().items():
            try:
                with self._lock:
                    self._conn.execute("BEGIN IMMEDIATE TRANSACTION")
                    try:
                        self._build_table_fts(
                            fts_name, spec["table"], spec["cols"],
                            spec["unindexed"], tokenizer="unicode61 remove_diacritics 2")
                        if self._fts_trigram_available:
                            self._build_table_fts(
                                f"{fts_name}_trigram", spec["table"],
                                spec["cols"], spec["unindexed"], tokenizer="trigram")
                    except Exception:
                        self._conn.rollback()
                        raise
                    self._conn.commit()
                self._aux_fts_enabled[fts_name] = True
            except sqlite3.DatabaseError as e:
                self._aux_fts_enabled[fts_name] = False
                logger.warning("Aux FTS %s unavailable: %s", fts_name, e)

    def _build_table_fts(self, fts_name: str, table: str, cols: List[str],
                         unindexed: List[str], tokenizer: str):
        """Create/repair one external-content FTS5 index + triggers."""
        if not self._conn:
            return
        all_cols = list(cols) + list(unindexed)
        fts_row = self._conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name=?",
            (fts_name,)).fetchone()
        fts_sql = (fts_row[0] if fts_row else "") or ""
        normalized_sql = fts_sql.replace(" ", "").replace('"', "'")
        force_rebuild = bool(
            fts_row and f"content='{table}'" not in normalized_sql)
        if force_rebuild:
            self._conn.execute(f"DROP TABLE {fts_name}")
        decl = ", ".join(
            [*cols] + [f"{c} UNINDEXED" for c in unindexed])
        self._conn.execute(
            f"CREATE VIRTUAL TABLE IF NOT EXISTS {fts_name} USING fts5("
            f"{decl}, content='{table}', content_rowid='rowid', "
            f"tokenize='{tokenizer}')")
        for trig in (f"{fts_name}_ai", f"{fts_name}_ad", f"{fts_name}_au"):
            self._conn.execute(f"DROP TRIGGER IF EXISTS {trig}")
        col_list = ", ".join(all_cols)
        new_vals = ", ".join(f"new.{c}" for c in all_cols)
        old_vals = ", ".join(f"old.{c}" for c in all_cols)
        self._conn.execute(
            f"CREATE TRIGGER {fts_name}_ai AFTER INSERT ON {table} BEGIN "
            f"INSERT INTO {fts_name}(rowid, {col_list}) VALUES (new.rowid, {new_vals}); END")
        self._conn.execute(
            f"CREATE TRIGGER {fts_name}_ad AFTER DELETE ON {table} BEGIN "
            f"INSERT INTO {fts_name}({fts_name}, rowid, {col_list}) "
            f"VALUES ('delete', old.rowid, {old_vals}); END")
        when_clause = " OR ".join(f"old.{c} IS NOT new.{c}" for c in all_cols)
        update_of = ", ".join(all_cols)
        self._conn.execute(
            f"CREATE TRIGGER {fts_name}_au AFTER UPDATE OF {update_of} ON {table} "
            f"WHEN {when_clause} BEGIN "
            f"INSERT INTO {fts_name}({fts_name}, rowid, {col_list}) "
            f"VALUES ('delete', old.rowid, {old_vals}); "
            f"INSERT INTO {fts_name}(rowid, {col_list}) VALUES (new.rowid, {new_vals}); END")
        fts_n = self._conn.execute(
            f"SELECT count(*) FROM {fts_name}_docsize").fetchone()[0]
        tbl_n = self._conn.execute(
            f"SELECT count(*) FROM {table}").fetchone()[0]
        needs_rebuild = force_rebuild or fts_n != tbl_n
        if not needs_rebuild and tbl_n:
            missing = self._conn.execute(
                f"SELECT 1 FROM {table} t LEFT JOIN {fts_name}_docsize d "
                f"ON d.id = t.rowid WHERE d.id IS NULL LIMIT 1").fetchone()
            needs_rebuild = missing is not None
        if needs_rebuild:
            self._conn.execute(
                f"INSERT INTO {fts_name}({fts_name}) VALUES('rebuild')")

    def _ensure_knowledge_fts(self):
        """Create the FTS5 index/triggers if SQLite supports FTS5.

        The product keeps a legacy path, so an FTS5-less SQLite build is not
        fatal: `search_knowledge_fts` falls back and the engine can run with
        `retrieval.engine=legacy`.
        """
        if not self._conn:
            return
        try:
            with self._lock:
                # DROP + CREATE + trigger swap is one unit: without an explicit
                # transaction a crash in the middle leaves triggers pointing at
                # a table that no longer exists. Roll back to the previous
                # (working) index instead of leaving a half-built one.
                self._conn.execute("BEGIN IMMEDIATE TRANSACTION")
                try:
                    self._build_knowledge_fts()
                    if self._fts_trigram_enabled:
                        self._fts_trigram_available = self._probe_fts_trigram()
                        if self._fts_trigram_available:
                            self._build_table_fts(
                                "knowledge_fts_trigram", "knowledge_memory",
                                ["content"],
                                ["id", "user_id", "project", "profile", "tags"],
                                tokenizer="trigram")
                    else:
                        self._fts_trigram_available = False
                except Exception:
                    self._conn.rollback()
                    raise
                self._conn.commit()
            self._fts_enabled = True
            logger.info("Knowledge FTS5 index ready")
        except sqlite3.DatabaseError as e:
            self._fts_enabled = False
            logger.warning("FTS5 unavailable; knowledge retrieval will use legacy path: %s", e)

    def _build_knowledge_fts(self):
        """Create/repair the FTS5 index and triggers (caller owns the txn)."""
        if not self._conn:
            return
        fts_row = self._conn.execute(
            "SELECT sql FROM sqlite_master "
            "WHERE type='table' AND name='knowledge_fts'"
        ).fetchone()
        fts_sql = (fts_row[0] if fts_row else "") or ""
        force_rebuild = bool(
            fts_row and "content='knowledge_memory'" not in
            fts_sql.replace(" ", "").replace('"', "'"))
        if force_rebuild:
            # Migrate the old content-duplicating FTS table to an
            # external-content index. Content now lives once, in
            # knowledge_memory, and the FTS table stores only terms.
            self._conn.execute("DROP TABLE knowledge_fts")
        self._conn.execute(
            "CREATE VIRTUAL TABLE IF NOT EXISTS knowledge_fts USING fts5("
            "content, id UNINDEXED, user_id UNINDEXED, project UNINDEXED, "
            "profile UNINDEXED, tags UNINDEXED, "
            "content='knowledge_memory', content_rowid='rowid', "
            "tokenize='unicode61 remove_diacritics 2')"
        )
        # Recreate triggers as a unit so an index migrated from the
        # legacy content-copy layout uses external-content delete
        # semantics and cannot leave stale terms behind.
        for trigger in ("knowledge_fts_ai", "knowledge_fts_ad",
                        "knowledge_fts_au"):
            self._conn.execute(f"DROP TRIGGER IF EXISTS {trigger}")
        self._conn.execute(
            "CREATE TRIGGER IF NOT EXISTS knowledge_fts_ai AFTER INSERT ON knowledge_memory BEGIN "
            "INSERT INTO knowledge_fts(rowid, id, content, user_id, project, profile, tags) "
            "VALUES (new.rowid, new.id, new.content, new.user_id, new.project, new.profile, new.tags); END"
        )
        self._conn.execute(
            "CREATE TRIGGER IF NOT EXISTS knowledge_fts_ad AFTER DELETE ON knowledge_memory BEGIN "
            "INSERT INTO knowledge_fts(knowledge_fts, rowid, id, content, user_id, project, profile, tags) "
            "VALUES ('delete', old.rowid, old.id, old.content, old.user_id, old.project, old.profile, old.tags); END"
        )
        # P2 (v1.3.0 audit): the update trigger used to fire on ANY column of
        # knowledge_memory, including the metadata-only json_set that the
        # lifecycle passes write on every recall (cognitive_pos, trust, etc.).
        # Each of those re-indexed a row whose indexed terms had not changed:
        # two INSERTs into the FTS index per row, per retrieve. UPDATE OF names
        # the indexed columns and the WHEN clause drops writes that leave them
        # equal, so a metadata-only update now costs nothing. `IS NOT` is used
        # instead of `<>` because it compares NULLs as equal.
        self._conn.execute(
            "CREATE TRIGGER IF NOT EXISTS knowledge_fts_au "
            "AFTER UPDATE OF content, id, user_id, project, profile, tags ON knowledge_memory "
            "WHEN old.content IS NOT new.content "
            "OR old.id IS NOT new.id "
            "OR old.user_id IS NOT new.user_id "
            "OR old.project IS NOT new.project "
            "OR old.profile IS NOT new.profile "
            "OR old.tags IS NOT new.tags "
            "BEGIN "
            "INSERT INTO knowledge_fts(knowledge_fts, rowid, id, content, user_id, project, profile, tags) "
            "VALUES ('delete', old.rowid, old.id, old.content, old.user_id, old.project, old.profile, old.tags); "
            "INSERT INTO knowledge_fts(rowid, id, content, user_id, project, profile, tags) "
            "VALUES (new.rowid, new.id, new.content, new.user_id, new.project, new.profile, new.tags); END"
        )
        # Rebuild only when the FTS docsize shadow table differs from
        # the content table, or a source row has no indexed terms.
        # For external-content FTS, ``count(*) FROM knowledge_fts``
        # reads through to knowledge_memory and therefore cannot detect
        # a missing index row. The docsize table is the index-side
        # source of truth and catches both count drift and rowid churn.
        fts_n = self._conn.execute(
            "SELECT count(*) FROM knowledge_fts_docsize").fetchone()[0]
        km_n = self._conn.execute(
            "SELECT count(*) FROM knowledge_memory").fetchone()[0]
        needs_rebuild = force_rebuild or fts_n != km_n
        if not needs_rebuild and km_n:
            missing = self._conn.execute(
                "SELECT 1 FROM knowledge_memory k "
                "LEFT JOIN knowledge_fts_docsize d ON d.id = k.rowid "
                "WHERE d.id IS NULL LIMIT 1"
            ).fetchone()
            needs_rebuild = missing is not None
        if needs_rebuild:
            self._conn.execute(
                "INSERT INTO knowledge_fts(knowledge_fts) VALUES('rebuild')")


    def _run_schema_migrations(self):
        """Apply incremental schema migrations beyond SCHEMA_VERSION.

        Reads PRAGMA user_version and applies each migration in order.
        All migrations run inside a single transaction — rolled back on failure.
        """
        if not self._conn:
            return
        cursor = self._conn.execute("PRAGMA user_version")
        current = cursor.fetchone()[0]
        if not _MIGRATIONS or current >= _MIGRATIONS[-1][0]:
            return
        try:
            with self._lock:
                self._conn.execute("BEGIN IMMEDIATE TRANSACTION")
                for version, desc, stmts in _MIGRATIONS:
                    if version <= current:
                        continue
                    for stmt in stmts:
                        if (version == 14
                                and _update_targets_missing_column(self._conn, stmt)):
                            logger.warning(
                                "Migration v%d skip missing column: %s",
                                version, stmt.split()[1])
                            continue
                        try:
                            self._conn.execute(stmt)
                        except sqlite3.OperationalError as e:
                            err = str(e).lower()
                            if "duplicate column" in err or "already exists" in err:
                                # B9: an idempotent DDL already applied in a
                                # prior (possibly partial) run. Log rather than
                                # advance silently so a half-applied migration
                                # is observable; the remaining stmts still run,
                                # and user_version is only bumped after the whole
                                # migration's stmts complete.
                                logger.warning(
                                    "Migration v%d skip (already applied): %s",
                                    version, err)
                                continue
                            raise
                    self._conn.execute(f"PRAGMA user_version = {version}")
                    logger.info("Migration v%d: %s", version, desc)
                self._maybe_commit()
        except Exception as e:
            self._conn.rollback()
            logger.error("Schema migration failed, rolled back: %s", e, exc_info=True)
            raise RuntimeError(f"Schema migration failed: {e}") from e

    def transaction(self):
        """Context manager for atomic batch writes.

        Usage: with store.transaction(): store.save_user(...); store.save_task(...)
        Uses BEGIN IMMEDIATE to acquire write lock upfront. The process-wide
        connection is shared between threads (``check_same_thread=False``), so the
        instance lock is held for the WHOLE transaction: readers on other threads
        block until COMMIT/ROLLBACK instead of observing uncommitted rows, and a
        concurrent writer can no longer have its commit deferred into this batch
        (which used to lose it when this batch rolled back).
        """
        def _set_batch(on):
            self._batch_active = on
        return _TransactionContext(
            self._conn, self._lock, _set_batch,
            batch_getter=lambda: self._batch_active,
        )

    def _maybe_commit(self):
        """Commit unless an outer batch transaction is active.

        Inside `transaction()`, defer the commit so the whole batch is atomic
        (rollback on any failure). When no batch is active, commit immediately.
        """
        if not self._batch_active:
            self._conn.commit()



    @with_retry_on_busy()
    def _migrate_existing_tables(self):
        """Backward-compatible: add missing columns, transactional + schema_version flag

        - Atomic: BEGIN IMMEDIATE TRANSACTION + COMMIT / ROLLBACK
        - Idempotent: PRAGMA user_version check + per-table column detection
        - Preserves legacy platform migration logic
        - BUSY-safe (audit P1-6): the decorator retries BEGIN IMMEDIATE when
          another process holds the write lock past busy_timeout.
        """
        # Detect current schema version
        cursor = self._conn.execute("PRAGMA user_version")
        current_version = cursor.fetchone()[0]
        if current_version >= SCHEMA_VERSION:
            return  # already at latest schema

        def _idempotent_alter(stmt: str, desc: str):
            """ALTER with duplicate-column tolerance (audit P1-6).

            A prior partial run may have applied the DDL without advancing
            user_version; re-raising here would block startup forever, so the
            benign case is logged and skipped like _run_schema_migrations does.
            """
            try:
                self._conn.execute(stmt)
            except sqlite3.OperationalError as e:
                err = str(e).lower()
                if "duplicate column" in err or "already exists" in err:
                    logger.warning("Migration skip (already applied): %s (%s)", desc, err)
                    return
                raise

        try:
            # IMMEDIATE acquires write lock, prevents profile interference
            self._conn.execute("BEGIN IMMEDIATE TRANSACTION")

            # 1. Add profile column (8 tables)
            for table in _PROFILE_TABLES:
                cursor = self._conn.execute(f"PRAGMA table_info({table})")
                columns = [row[1] for row in cursor.fetchall()]
                if "profile" not in columns:
                    _idempotent_alter(
                        f"ALTER TABLE {table} ADD COLUMN profile TEXT DEFAULT 'default'",
                        f"profile column on {table}")
                    logger.info(f"Migration: added profile column to {table}")

            # 2. Legacy platform column migration (keep compat)
            ctx_cols = [r[1] for r in self._conn.execute(
                "PRAGMA table_info(context_memory)").fetchall()]
            if "platform" not in ctx_cols:
                _idempotent_alter(
                    "ALTER TABLE context_memory ADD COLUMN platform TEXT DEFAULT 'default'",
                    "platform column on context_memory")
                logger.info("Migration: added platform column to context_memory")

            # 3. Migrate user_memory to composite PK (v2→v3)
            um_cols = [r[1] for r in self._conn.execute(
                "PRAGMA table_info(user_memory)").fetchall()]
            # Check if old single-PK schema
            pk_info = self._conn.execute(
                "SELECT sql FROM sqlite_master WHERE type='table' AND name='user_memory'"
            ).fetchone()
            if pk_info and "user_id TEXT PRIMARY KEY" in pk_info[0]:
                logger.info("Migration v3: recreating user_memory with composite PK")
                self._conn.execute("""
                    CREATE TABLE user_memory_new (
                        user_id TEXT NOT NULL,
                        profile TEXT NOT NULL DEFAULT 'default',
                        preferences TEXT DEFAULT '{}',
                        habits TEXT DEFAULT '{}',
                        history TEXT DEFAULT '[]',
                        last_updated TEXT DEFAULT (datetime('now')),
                        last_access_at TEXT DEFAULT '',
                        created_at TEXT DEFAULT (datetime('now')),
                        version INTEGER DEFAULT 1,
                        PRIMARY KEY (user_id, profile)
                    )
                """)
                # Copy only columns that exist in the old table.
                # P3.1: the dead `old_cols` comprehension (its condition was
                # always true and the result was never used) is removed.
                insert_cols = ["user_id", "preferences"]
                select_cols = ["user_id", "COALESCE(preferences, '{}')"]
                if "profile" in um_cols:
                    insert_cols.append("profile")
                    select_cols.append("COALESCE(NULLIF(profile,''), 'default')")
                if "habits" in um_cols:
                    insert_cols.append("habits")
                    select_cols.append("COALESCE(habits, '{}')")
                if "history" in um_cols:
                    insert_cols.append("history")
                    select_cols.append("COALESCE(history, '[]')")
                if "last_updated" in um_cols:
                    insert_cols.append("last_updated")
                    select_cols.append("last_updated")
                if "last_access_at" in um_cols:
                    insert_cols.append("last_access_at")
                    select_cols.append("COALESCE(last_access_at, '')")
                if "created_at" in um_cols:
                    insert_cols.append("created_at")
                    select_cols.append("COALESCE(created_at, datetime('now'))")
                if "version" in um_cols:
                    insert_cols.append("version")
                    select_cols.append("version")
                ins_sql = f"INSERT INTO user_memory_new ({', '.join(insert_cols)}) SELECT {', '.join(select_cols)} FROM user_memory"
                self._conn.execute(ins_sql)
                self._conn.execute("DROP TABLE user_memory")
                self._conn.execute("ALTER TABLE user_memory_new RENAME TO user_memory")
                logger.info("Migration v3: user_memory composite PK complete")

            # 4. Write schema version number
            self._conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
            self._maybe_commit()
            logger.info(
                f"Migration: {len(_PROFILE_TABLES)} tables migrated "
                f"to schema v{SCHEMA_VERSION} (profile column)"
            )
        except Exception as e:
            self._conn.rollback()
            logger.error(f"Migration failed, rolled back: {e}")
            raise RuntimeError(
                f"DB migration to schema v{SCHEMA_VERSION} failed: {e}"
            ) from e
    @_require_conn
    def load_all(self, hot_knowledge_limit: int = None,
                 hot_context_limit: int = None) -> Dict[str, Any]:
        raw = {
            "users": self.load_users(),
            "tasks": self.load_tasks(),
            "experiences": self.load_experiences(),
            "contexts": self.load_contexts(
                limit=hot_context_limit,
                warn_truncation=hot_context_limit is None),
            "knowledge": self.load_knowledge(
                limit=hot_knowledge_limit,
                warn_truncation=hot_knowledge_limit is None),
            "research_papers": self.load_research_papers(),
            "research_notes": self.load_research_notes(),
        }
        for key, rows in raw.items():
            if isinstance(rows, list):
                for row in rows:
                    if isinstance(row, dict):
                        _normalize_row(row)
        return raw

    @_require_conn
    def load_users(self) -> List[Dict]:
        # Read paths take the same lock as writers: the connection is shared
        # across threads, and an unlocked read can observe the half-applied
        # state of another thread's batch (or trip SQLite's
        # "recursive use of cursors").
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM user_memory ORDER BY last_updated DESC LIMIT ?",
                (self._load_limit,)).fetchall()
        if len(rows) >= self._load_limit:
            logger.warning("load_users: truncated at LIMIT=%d (more rows in DB)", self._load_limit)
        return [{k: (_safe_json_loads(r[k], {} if k in ('preferences', 'habits') else []) if k in ('preferences','habits','history') else r[k])
                 for k in r.keys()} for r in (_normalize_row(r) or r for r in rows)]

    @_require_conn
    def load_tasks(self) -> List[Dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM task_memory ORDER BY updated_at DESC LIMIT ?",
                (self._load_limit,)).fetchall()
        if len(rows) >= self._load_limit:
            logger.warning("load_tasks: truncated at LIMIT=%d (more rows in DB)", self._load_limit)
        return [{k: (_safe_json_loads(r[k], {'steps': [], 'metadata': {}, 'tags': []}[k]) if k in ('steps','metadata','tags') else r[k])
                 for k in r.keys()} for r in (_normalize_row(r) or r for r in rows)]

    @_require_conn
    def load_experiences(self) -> List[Dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM experience_memory ORDER BY created_at DESC LIMIT ?",
                (self._load_limit,)).fetchall()
        if len(rows) >= self._load_limit:
            logger.warning("load_experiences: truncated at LIMIT=%d (more rows in DB)", self._load_limit)
        return [{k: (_safe_json_loads(r[k], [] if k == 'steps_sequence' else []) if k in ('steps_sequence','tags') else r[k])
                 for k in r.keys()} for r in (_normalize_row(r) or r for r in rows)]

    @_require_conn
    def load_contexts(self, limit: int = None,
                      warn_truncation: bool = True) -> List[Dict]:
        lim = int(limit or self._load_limit)
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM context_memory ORDER BY updated_at DESC LIMIT ?",
                (lim,)).fetchall()
        if warn_truncation and len(rows) >= lim:
            logger.warning("load_contexts: truncated at LIMIT=%d (more rows in DB)", lim)
        return [{k: (_safe_json_loads(r[k], []) if k == 'messages' else r[k])
                 for k in r.keys()} for r in (_normalize_row(r) or r for r in rows)]

    @_require_conn
    def load_knowledge(self, limit: int = None,
                       warn_truncation: bool = True) -> List[Dict]:
        lim = int(limit or self._load_limit)
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM knowledge_memory ORDER BY updated_at DESC LIMIT ?",
                (lim,)).fetchall()
        if warn_truncation and len(rows) >= lim:
            logger.warning("load_knowledge: truncated at LIMIT=%d (more rows in DB)", lim)
        return [_knowledge_row_to_record(r) for r in rows]

    @_require_conn
    def load_research_papers(self, domain: str = None, project: str = None,
                             user_id: str = None, limit: int = 100) -> List[Dict]:
        where = []
        params = []
        if domain:
            where.append("domain=?")
            params.append(domain)
        if project:
            where.append("project=?")
            params.append(project)
        if user_id:
            where.append("user_id=?")
            params.append(user_id)
        w = " WHERE " + " AND ".join(where) if where else ""
        with self._lock:
            rows = self._conn.execute(
                f"SELECT * FROM research_papers{w} ORDER BY importance_score DESC LIMIT ?",
                params + [limit]).fetchall()
        return [{k: (_safe_json_loads(r[k], [] if k in ('authors','keywords','key_points') else {}) if k in ('authors','keywords','key_points','metadata') else r[k])
                 for k in r.keys()} for r in (_normalize_row(r) or r for r in rows)]

    @_require_conn
    def load_research_notes(self, user_id: str = None, project: str = None,
                            limit: int = None) -> List[Dict]:
        where = []
        params = []
        if user_id:
            where.append("user_id=?")
            params.append(user_id)
        if project:
            where.append("project=?")
            params.append(project)
        w = " WHERE " + " AND ".join(where) if where else ""
        # Every other loader is bounded; this one used to read the whole table.
        lim = int(limit or self._load_limit)
        with self._lock:
            rows = self._conn.execute(
                f"SELECT * FROM research_notes{w} ORDER BY updated_at DESC LIMIT ?",
                params + [lim]).fetchall()
        return [{k: (_safe_json_loads(r[k], []) if k in ('linked_papers','tags') else r[k])
                 for k in r.keys()} for r in (_normalize_row(r) or r for r in rows)]

    # ═══════════════════════════════════════════════════
    # SAVE
    # ═══════════════════════════════════════════════════


    def _merge_platform_prefs(self, existing_prefs, platform_prefs, platform):
        """Merge platform-specific preferences into existing structure.

        Handles multiple formats:
          - {"response_style": "concise"}  # legacy flat
          - {"_default": {...}, "hermes": {...}}  # multi-platform
          - {"_default": {"_default": {...}, ...}}  # double-nested (bug recovery)

        Preserves top-level metadata keys (e.g. rl_weights) outside _default
        so that load_rl_weights can find them.
        """
        if not isinstance(existing_prefs, dict):
            existing_prefs = {}

        # B-1 fix: when platform_prefs is ALREADY the full nested structure
        # (contains "_default"), it is the authoritative in-memory shape produced
        # by store() passing the raw UserMemory.preferences. Adopt it wholesale
        # instead of re-nesting it into a platform bucket (which would double-nest
        # and pollute _default with platform-specific keys on every write).
        if isinstance(platform_prefs, dict) and "_default" in platform_prefs:
            result = dict(platform_prefs)
            for k, v in existing_prefs.items():
                if k == "rl_weights":
                    result.setdefault("rl_weights", v)
            return result

        merged = dict(existing_prefs)

        # Extract metadata keys that should stay at top level (not inside _default)
        _TOP_LEVEL_KEYS = {"rl_weights"}
        top_level_extras = {}
        for k in list(merged.keys()):
            if k in _TOP_LEVEL_KEYS:
                top_level_extras[k] = merged.pop(k)

        # Recover from double-nested _default (bug introduced in earlier versions)
        if isinstance(merged.get("_default"), dict) and "_default" in merged["_default"]:
            inner = merged["_default"]
            # Preserve top-level platform keys before promoting inner structure
            for k, v in merged.items():
                if k != "_default":
                    inner[k] = v
            merged = inner

        # Ensure _default key exists
        if "_default" not in merged:
            non_default = {k: v for k, v in merged.items() if k != "_default"}
            merged = {"_default": non_default} if non_default else {"_default": {}}

        merged[platform] = platform_prefs
        if platform != "_default":
            merged["_default"].update(platform_prefs)

        # Restore top-level metadata keys
        merged.update(top_level_extras)
        return merged
    @with_retry_on_busy()
    @_require_conn
    def save_user(self, user_id: str, preferences: Dict = None, habits: Dict = None,
                  history: List = None, version: int = 1, platform: str = None,
                  profile: str = "default"):
        with self._lock:
            if platform:
                existing = self._get_user_raw(user_id, profile)
                preferences = self._merge_platform_prefs(
                    existing.get("preferences", {}), preferences or {}, platform)
            else:
                # No platform: merge into _default, preserving existing platform keys
                existing = self._get_user_raw(user_id, profile)
                existing_prefs = existing.get("preferences", {})
                incoming = preferences or {}
                if not isinstance(incoming, dict):
                    incoming = {}
                if "_default" in incoming:
                    # v1.2.20: the caller already passed the nested
                    # platform-aware shape (e.g. echomind-cli forwards the
                    # in-memory UserMemory.preferences). Re-wrapping it here
                    # produced {"_default": {"_default": {...}}} and the real
                    # preferences became invisible to _extract_platform_prefs.
                    # Route through the same wholesale-adoption branch (B-1)
                    # the explicit-platform path uses so both agree.
                    preferences = self._merge_platform_prefs(
                        existing_prefs, incoming, "_default")
                elif isinstance(existing_prefs, dict) and "_default" in existing_prefs:
                    existing_prefs["_default"].update(incoming)
                    preferences = existing_prefs
                else:
                    preferences = {"_default": incoming}
            self._conn.execute("""
                INSERT INTO user_memory (user_id, preferences, habits, history, profile, last_updated, last_access_at, version)
                VALUES (?, ?, ?, ?, ?, datetime('now'), datetime('now'), ?)
                ON CONFLICT(user_id, profile) DO UPDATE SET
                    preferences=json_set(excluded.preferences, '$.rl_weights',
                        COALESCE(json_extract(user_memory.preferences, '$.rl_weights'), json('{}'))),
                    habits=excluded.habits,
                    history=excluded.history, last_updated=datetime('now'),
                    last_access_at=datetime('now'),
                    version=COALESCE(user_memory.version, 0) + 1
            """, (user_id,
                  json.dumps(preferences, ensure_ascii=False),
                  json.dumps(habits or {}, ensure_ascii=False),
                  json.dumps(history or [], ensure_ascii=False),
                  profile,
                  version))
            self._maybe_commit()

    def _get_user_raw(self, user_id: str, profile: str = "default") -> Dict:
        # P1-7 (v1.3.0 audit): the connection is shared between threads; a read
        # taken without the lock can observe a half-applied batch or raise
        # "recursive use of cursors not allowed".
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM user_memory WHERE user_id = ? AND profile = ?",
                (user_id, profile)
            ).fetchone()
        if not row: return {}
        result = {k: row[k] for k in row.keys()}
        for k in ('preferences', 'habits', 'history'):
            try:
                result[k] = json.loads(result[k])
            except (json.JSONDecodeError, TypeError, KeyError):
                result[k] = {} if k in ('preferences', 'habits') else []
        return result

    @with_retry_on_busy()
    @_require_conn
    def save_task(self, user_id: str, task_id: str, title: str, status: str,
                  steps: List = None, metadata: Dict = None,
                  project: str = "default", session_id: str = "",
                  session_title: str = "", tags: List = None,
                  profile: str = "default", language: str = "",
                  origin_platform: str = None, origin_client: str = None):
        with self._lock:
            task_pk = stable_memory_key(user_id, task_id)
            self._conn.execute("""
                INSERT INTO task_memory (id, user_id, title, status, steps, metadata,
                    project, profile, session_id, session_title, tags, language,
                    origin_platform, origin_client, updated_at, last_access_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, datetime('now'), datetime('now'))
                ON CONFLICT(id) DO UPDATE SET
                    status=excluded.status, steps=excluded.steps,
                    metadata=excluded.metadata, title=excluded.title,
                    project=excluded.project, profile=excluded.profile,
                    session_id=excluded.session_id, session_title=excluded.session_title,
                    tags=excluded.tags, language=excluded.language,
                    origin_platform=excluded.origin_platform,
                    origin_client=excluded.origin_client,
                    updated_at=datetime('now'),
                    last_access_at=datetime('now')
            """, (task_pk, user_id, title, status,
                  json.dumps(steps or []), json.dumps(metadata or {}),
                  project, profile, session_id, session_title,
                  json.dumps(tags or []), language,
                  origin_platform or "", origin_client or ""))
            self._maybe_commit()

    @with_retry_on_busy()
    @_require_conn
    def save_experience(self, user_id: str, task_type: str, success: bool,
                        steps: List, summary: str, experience_id: str = None,
                        project: str = "default", session_id: str = "",
                        session_title: str = "", tags: List = None,
                        profile: str = "default", language: str = "",
                        origin_platform: str = None, origin_client: str = None,
                        metadata: Dict = None):
        with self._lock:
            eid = experience_id or f"{user_id}:{summary[:20]}:{int(datetime.now(timezone.utc).timestamp())}"
            self._conn.execute("""
                INSERT INTO experience_memory (id, user_id, task_type, success,
                    steps_sequence, summary, project, profile, session_id, session_title, tags, language,
                    origin_platform, origin_client, metadata, last_access_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, datetime('now'))
                ON CONFLICT(id) DO UPDATE SET
                    steps_sequence=excluded.steps_sequence,
                    summary=excluded.summary,
                    task_type=excluded.task_type, success=excluded.success,
                    tags=excluded.tags, session_id=excluded.session_id,
                    session_title=excluded.session_title, project=excluded.project,
                    profile=excluded.profile, language=excluded.language,
                    origin_platform=excluded.origin_platform,
                    origin_client=excluded.origin_client,
                    metadata=excluded.metadata,
                    frequency=experience_memory.frequency + 1,
                    last_access_at=datetime('now')
            """, (eid, user_id, task_type, int(success), json.dumps(steps),
                  summary, project, profile, session_id, session_title,
                  json.dumps(tags or []), language,
                  origin_platform or "", origin_client or "",
                  json.dumps(metadata or {})))
            self._maybe_commit()

    @with_retry_on_busy()
    @_require_conn
    def save_context(self, session_id: str, user_id: str, messages: List,
                     token_count: int = 0, platform: str = "default",
                     project: str = "default", profile: str = "default",
                     origin_client: str = None, trace: str = None):
        with self._lock:
            # v1.2.14 provenance: the legacy `platform` column is kept and
            # dual-written (it carries the transport); origin_client records
            # the producing client alongside it.
            # Recuris absorption #2: `trace` carries the structured retrieval
            # record (schema trace-v1: query / retrieved / state / checks) so
            # the reflection layer can attribute failures to memory components.
            #
            # Audit (v1.2.19, P1-A): trace=None means "no trace on this write"
            # — the upsert must NOT touch the stored trace. Before this fix the
            # ON CONFLICT unconditionally set trace=excluded.trace, so any store
            # call (which never passes trace) overwrote the retrieval trace the
            # _persist_retrieval_trace path had just written — the structured
            # trace→attribution evidence was blanked on the very next store.
            # Retaining the existing trace on a None-aware-update keeps a row
            # created by retrieval (no context yet) and then updated by store
            # with both the conversation payload AND its prior trace.
            if trace is None:
                self._conn.execute("""
                    INSERT INTO context_memory (session_id, user_id, messages, token_count, platform, project, profile, origin_client, trace, updated_at, last_access_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, '{}', datetime('now'), datetime('now'))
                    ON CONFLICT(session_id) DO UPDATE SET
                        messages=excluded.messages, token_count=excluded.token_count,
                        platform=excluded.platform,
                        origin_client=excluded.origin_client,
                        project=excluded.project,
                        profile=excluded.profile,
                        updated_at=datetime('now'),
                        last_access_at=datetime('now')
                """, (session_id, user_id, json.dumps(messages, ensure_ascii=False),
                      token_count, platform, project, profile, origin_client or ""))
            else:
                self._conn.execute("""
                    INSERT INTO context_memory (session_id, user_id, messages, token_count, platform, project, profile, origin_client, trace, updated_at, last_access_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, datetime('now'), datetime('now'))
                    ON CONFLICT(session_id) DO UPDATE SET
                        messages=excluded.messages, token_count=excluded.token_count,
                        platform=excluded.platform,
                        origin_client=excluded.origin_client,
                        trace=excluded.trace,
                        project=excluded.project,
                        profile=excluded.profile,
                        updated_at=datetime('now'),
                        last_access_at=datetime('now')
                """, (session_id, user_id, json.dumps(messages, ensure_ascii=False),
                      token_count, platform, project, profile, origin_client or "",
                      trace))
            self._maybe_commit()

    @with_retry_on_busy()
    @_require_conn
    def search_knowledge_by_content(self, content: str,
                                    user_id: str = None,
                                    profile: str = None,
                                    project: str = None):
        """Find an existing knowledge row by exact content.

        Isolation (audit P1-1): when user_id/profile/project are supplied the
        lookup is scoped to that tenant, so one user's dedup can never key off
        (or skip writing because of) another user's/profile's/project's row.
        Callers that omit them keep the legacy global behaviour.
        """
        sql = "SELECT id, content FROM knowledge_memory WHERE content = ?"
        params: list = [content]
        if user_id is not None:
            sql += " AND user_id = ?"
            params.append(user_id)
        if profile is not None:
            sql += " AND profile = ?"
            params.append(profile)
        if project is not None:
            sql += " AND project = ?"
            params.append(project)
        sql += " LIMIT 1"
        with self._lock:
            row = self._conn.execute(sql, tuple(params)).fetchone()
            if row:
                return dict(row)
            return None

    @_require_conn
    def knowledge_parent_exists(self, parent_id: str, user_id: str = None,
                                profile: str = None, project: str = None) -> bool:
        """Return whether this parent already exists in the same scope.

        A parent id is content-derived. The scope must therefore participate in
        the existence check: the same user/content in two projects or profiles
        is two independent documents and must not suppress the second write.
        """
        if not parent_id:
            return False
        sql = "SELECT 1 FROM knowledge_memory WHERE (parent_id = ? OR id = ?)"
        params = [parent_id, parent_id]
        if user_id is not None:
            sql += " AND user_id = ?"
            params.append(user_id)
        if profile is not None:
            sql += " AND profile = ?"
            params.append(profile)
        if project is not None:
            sql += " AND project = ?"
            params.append(project)
        sql += " LIMIT 1"
        with self._lock:
            return bool(self._conn.execute(sql, tuple(params)).fetchone())

    @_require_conn
    def search_knowledge_fts(self, query: str, user_id: str = None,
                             project: str = None, profile: str = None,
                             tags: List[str] = None,
                             tags_match_all: bool = False,
                             limit: int = 5) -> List[Dict]:
        """DB-side knowledge candidates via FTS5/BM25.

        Returns the legacy agent-shaped dicts so the existing scoring/diversity
        layer can consume them unchanged. If FTS5 is unavailable or the query
        has no usable tokens, returns [] (caller falls back to legacy).
        """
        if not self._fts_enabled:
            return []
        is_cjk = self._has_cjk(query)
        if is_cjk:
            if not self._fts_trigram_available:
                return []
            match = self._trigram_match(query)
            if not match:
                return []
            active_fts = "knowledge_fts_trigram"
        else:
            tokens = _fts_query_terms(query)
            if not tokens:
                return []
            match = " OR ".join(f'"{t}"' for t in tokens)
            active_fts = "knowledge_fts"
        sql = (f"SELECT k.*, bm25({active_fts}) AS rank "
               f"FROM {active_fts} f JOIN knowledge_memory k ON k.rowid = f.rowid "
               f"WHERE {active_fts} MATCH ?")
        params: list = [match]
        scope, scope_params = _knowledge_scope_where(
            user_id, project, profile, prefix="f")
        for clause in scope:
            sql += " AND " + clause
        params.extend(scope_params)
        tag_clause, tag_params = _tag_filter_sql(
            tags, tags_match_all, column="k.tags")
        if tag_clause:
            sql += " AND " + tag_clause
            params.extend(tag_params)
        sql += " ORDER BY rank LIMIT ?"
        # Exact tag pushdown happens before LIMIT. The remaining multiplier
        # only absorbs parent deduplication after the SQL window is fetched.
        candidate_limit = (max(int(limit) * 8, 40) if tags
                           else max(int(limit) * 4, 20))
        params.append(candidate_limit)
        try:
            with self._lock:
                rows = self._conn.execute(sql, tuple(params)).fetchall()
        except sqlite3.DatabaseError as e:
            logger.warning("FTS query failed, falling back to legacy: %s", e)
            return []
        out = []
        seen_parents = set()
        wanted = [t.casefold() for t in (tags or [])]
        for r in rows:
            row = _knowledge_row_to_record(dict(r))
            row_tags = row.get("tags") or []
            row_tags_cf = [str(t).casefold() for t in row_tags]
            if wanted:
                matched = (all(t in row_tags_cf for t in wanted)
                           if tags_match_all else any(t in row_tags_cf for t in wanted))
                if not matched:
                    continue
            meta = row.get("metadata") or {}
            rank = float(row.get("rank") or 0.0)
            parent = str(meta.get("parent_id") or row.get("parent_id") or row.get("id", ""))
            if parent and parent in seen_parents:
                continue
            seen_parents.add(parent)
            # Keep BM25 ordering while landing in the same 0.5..1.0 range as
            # the legacy lexical scorer.
            row["relevance"] = _fts_relevance(rank)
            row["last_updated"] = row.get("updated_at", "")
            row["epistemic_mode"] = meta.get("epistemic_mode", "")
            row["epistemic_detail"] = meta.get("epistemic_detail", "")
            row["cognitive_pos"] = meta.get("cognitive_pos", "")
            out.append(row)
            if len(out) >= limit:
                break
        return out

    @_require_conn
    def search_knowledge_like(self, query: str, user_id: str = None,
                              project: str = None, profile: str = None,
                              tags: List[str] = None,
                              tags_match_all: bool = False,
                              limit: int = 5) -> List[Dict]:
        """DB-side lexical fallback for CJK and FTS-miss queries.

        Unlike the legacy fallback, this searches the complete table rather
        than the intentionally truncated hot-cache mirror. Scoping follows the
        legacy agent semantics: the requested user plus the global-default user,
        and exact project/profile values (NULL/empty remain legacy-compatible).
        """
        terms = _lexical_query_terms(query)
        if not terms:
            return []

        patterns = [f"%{_like_escape(t)}%" for t in terms]
        # Score in SQL over the whole scoped table, not over a recency window.
        # The previous ORDER BY updated_at DESC LIMIT 60 could drop an old row
        # that matched many query terms in favour of newer rows that matched
        # only the minimum. That is the same silent-recall failure the DB-side
        # path exists to remove.
        score_clause = " + ".join(
            "CASE WHEN content LIKE ? ESCAPE '\\' THEN 1 ELSE 0 END"
            for _ in terms)
        # P1-7 (v1.3.0 audit): the LIKE predicates used to be evaluated twice —
        # once in score_clause and once in an additional WHERE OR-chain over the
        # same columns with the same patterns. `lexical_hits >= minimum_hits`
        # (minimum_hits >= 1) is already true only for rows that match at least
        # one term, so the OR-chain removed nothing; it just doubled the number
        # of leading-wildcard scans. A differential run over 40k rows returned
        # identical result sets and cut the fallback cost by ~27%.
        params: list = list(patterns)
        # Reuse the shared scope builder so this path gets the same normalized
        # predicates (and the same expression index) as every other scoped read.
        # It also removes the bare `WHERE ` that appeared when no scope argument
        # was supplied: scope 1=1 keeps the SQL well-formed in that case.
        scope_where, scope_params = _knowledge_scope_where(user_id, project, profile)
        where_clauses: List[str] = list(scope_where)
        params.extend(scope_params)
        tag_clause, tag_params = _tag_filter_sql(tags, tags_match_all)
        if tag_clause:
            where_clauses.append(tag_clause)
            params.extend(tag_params)
        where_sql = " AND ".join(where_clauses) or "1=1"
        # Exact tag pushdown happens before LIMIT; leave room for parent dedup.
        candidate_limit = max(int(limit) * 12, 60)
        minimum_hits = 1 if len(terms) <= 2 else 2
        sql = (
            f"WITH candidates AS (SELECT *, ({score_clause}) AS lexical_hits "
            f"FROM knowledge_memory WHERE {where_sql}) "
            "SELECT * FROM candidates WHERE lexical_hits >= ? "
            "ORDER BY lexical_hits DESC, updated_at DESC LIMIT ?")
        params.extend((minimum_hits, candidate_limit))
        try:
            with self._lock:
                rows = self._conn.execute(sql, tuple(params)).fetchall()
        except sqlite3.DatabaseError as e:
            logger.warning("Lexical knowledge query failed, falling back: %s", e)
            return []

        wanted = [t.casefold() for t in (tags or [])]
        ranked = []
        seen_parents = set()
        for r in rows:
            row = _knowledge_row_to_record(dict(r))
            relevance, hits = _lexical_relevance(row.get("content"), terms)
            if hits < minimum_hits:
                continue
            row_tags_cf = [str(t).casefold() for t in (row.get("tags") or [])]
            if wanted:
                matched = (all(t in row_tags_cf for t in wanted)
                           if tags_match_all else any(t in row_tags_cf for t in wanted))
                if not matched:
                    continue
            meta = row.get("metadata") or {}
            parent = str(meta.get("parent_id") or row.get("parent_id")
                         or row.get("id", ""))
            if parent and parent in seen_parents:
                continue
            seen_parents.add(parent)
            row["relevance"] = relevance
            row["last_updated"] = row.get("updated_at", "")
            row["epistemic_mode"] = meta.get("epistemic_mode", "")
            row["epistemic_detail"] = meta.get("epistemic_detail", "")
            row["cognitive_pos"] = meta.get("cognitive_pos", "")
            ranked.append((hits, str(row.get("updated_at") or ""), row))

        ranked.sort(key=lambda item: (item[0], item[1]), reverse=True)
        return [item[2] for item in ranked[:limit]]

    # ── v1.3.2 (Phase 0): auxiliary FTS helpers & searches ────────────

    @staticmethod
    def _has_cjk(text: str) -> bool:
        return bool(re.search(r"[\u4e00-\u9fff\u3040-\u30ff\uac00-\ud7af]",
                              str(text or "")))

    @staticmethod
    def _trigram_match(query: str) -> str:
        """Build an FTS5 trigram MATCH expression from CJK/ASCII units.

        Trigram indexing only indexes 3-character sequences, so each CJK run
        is expanded into overlapping 3-grams and joined with OR; ASCII tokens
        of length >= 3 are quoted directly. Short queries with no 3-gram
        return "" so the caller falls back to lexical LIKE.
        """
        raw = str(query or "").strip().lower()
        if not raw:
            return ""
        terms: List[str] = []
        def add(t: str):
            if len(t) >= 3 and t not in terms:
                terms.append(t)
        for run in re.findall(r"[\u4e00-\u9fff\u3040-\u30ff\uac00-\ud7af]+", raw):
            for i in range(len(run) - 2):
                add(run[i:i + 3])
                if len(terms) >= 16:
                    break
            if len(terms) >= 16:
                break
        if len(terms) < 16:
            for tok in re.findall(r"[a-z0-9_]+", raw):
                add(tok)
                if len(terms) >= 24:
                    break
        if not terms:
            return ""
        return " OR ".join('"' + t.replace('"', '""') + '"' for t in terms)

    def _search_fts_rows(self, fts_name: str, table: str, query: str,
                         *, user_id: str = None, project: str = None,
                         profile: str = None, tags: List[str] = None,
                         tags_match_all: bool = False,
                         tags_col: str = None, limit: int = 5,
                         exact_user: bool = False) -> List[Dict]:
        """Generic scoped FTS5 query over an auxiliary table.

        Returns raw row dicts ordered by BM25 (with ``rank`` and ``_fts``
        keys) or [] when the index/query is unusable. CJK queries prefer the
        trigram shadow index; short CJK queries (<3 chars) return [] so the
        caller falls back to lexical LIKE.
        """
        if not self._fts_enabled or not self._aux_fts_enabled.get(fts_name, False):
            return []
        is_cjk = self._has_cjk(query)
        if is_cjk:
            if not self._fts_trigram_available:
                return []
            match = self._trigram_match(query)
            active_fts = f"{fts_name}_trigram"
        else:
            tokens = _fts_query_terms(query)
            if not tokens:
                return []
            match = " OR ".join(f'"{t}"' for t in tokens)
            active_fts = fts_name
        if not match:
            return []
        exists = self._conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
            (active_fts,)).fetchone()
        if not exists:
            return []
        sql = (f"SELECT t.*, bm25({active_fts}) AS rank "
               f"FROM {active_fts} f JOIN {table} t ON t.rowid = f.rowid "
               f"WHERE {active_fts} MATCH ?")
        params: list = [match]
        if user_id is not None:
            # Auxiliary tables (experience/task/research/notes/transcripts) are
            # strictly tenant-scoped. Unlike knowledge_memory, they never used
            # the global 'default' sharing rule (the legacy agents filter with
            # user_id == current_user), so reusing _knowledge_scope_where here
            # leaked default-tenant rows across users.
            sql += " AND t.user_id = ?"
            params.append(user_id)
        if project is not None:
            sql += " AND COALESCE(t.project, '') = ?"
            params.append(project)
        if profile is not None:
            sql += " AND COALESCE(t.profile, '') = ?"
            params.append(profile)
        if tags:
            tag_col_name = tags_col or "tags"
            tag_clause, tag_params = _tag_filter_sql(
                tags, tags_match_all, column=f"t.{tag_col_name}")
            if tag_clause:
                sql += " AND " + tag_clause
                params.extend(tag_params)
        sql += " ORDER BY rank LIMIT ?"
        params.append(max(int(limit) * 4, 20))
        try:
            with self._lock:
                rows = self._conn.execute(sql, tuple(params)).fetchall()
        except sqlite3.DatabaseError as e:
            logger.warning("Aux FTS %s query failed: %s", fts_name, e)
            return []
        out = []
        for r in rows:
            row = dict(r)
            row["_fts_rank"] = row.pop("rank", 0.0)
            out.append(row)
            if len(out) >= limit:
                break
        return out

    @_require_conn
    def search_experience_fts(self, query: str, user_id: str = None,
                              project: str = None, profile: str = None,
                              tags: List[str] = None,
                              tags_match_all: bool = False,
                              limit: int = 5) -> List[Dict]:
        """DB-side experience candidates via FTS5 (legacy-shaped dicts)."""
        rows = self._search_fts_rows(
            "experience_fts", "experience_memory", query,
            user_id=user_id, project=project, profile=profile,
            tags=tags, tags_match_all=tags_match_all, limit=limit)
        out = []
        for r in rows:
            raw_tags = _safe_json_loads(r.get("tags"), [])
            if not isinstance(raw_tags, list):
                raw_tags = []
            meta_raw = _safe_json_loads(r.get("metadata"), {})
            if not isinstance(meta_raw, dict):
                meta_raw = {}
            steps = _safe_json_loads(r.get("steps_sequence"), [])
            if not isinstance(steps, list):
                steps = []
            success = bool(r.get("success"))
            freq = int(r.get("frequency") or 0)
            task_type = r.get("task_type") or ""
            meta = {
                "domain": task_type,
                "trust_score": 0.5 if not success else min(0.95, 0.7 + 0.05 * freq),
                "tags": raw_tags,
                "task_status": "completed" if success else "failed",
                "origin_platform": r.get("origin_platform") or meta_raw.get("origin_platform", ""),
                "origin_client": r.get("origin_client") or meta_raw.get("origin_client", ""),
                "envelope": meta_raw.get("envelope"),
            }
            out.append({
                "id": r.get("id", ""),
                "user_id": r.get("user_id", ""),
                "task_type": task_type,
                "success": success,
                "steps": steps,
                "steps_sequence": steps,
                "summary": r.get("summary") or "",
                "frequency": freq,
                "relevance": _fts_relevance(r.get("_fts_rank", 0.0)),
                "domain": task_type,
                "metadata": meta,
                "project": r.get("project", "default"),
                "profile": r.get("profile", "default"),
                "session_id": r.get("session_id", ""),
                "tags": raw_tags,
                "created_at": r.get("created_at", ""),
                "last_access_at": r.get("last_access_at", ""),
            })
        return out

    @_require_conn
    def search_task_fts(self, query: str, user_id: str = None,
                        project: str = None, profile: str = None,
                        tags: List[str] = None,
                        tags_match_all: bool = False,
                        limit: int = 5) -> List[Dict]:
        """DB-side task candidates via FTS5 (task_history-shaped dicts)."""
        rows = self._search_fts_rows(
            "task_fts", "task_memory", query,
            user_id=user_id, project=project, profile=profile,
            tags=tags, tags_match_all=tags_match_all, limit=limit)
        out = []
        for r in rows:
            meta_raw = _safe_json_loads(r.get("metadata"), {})
            if not isinstance(meta_raw, dict):
                meta_raw = {}
            out.append({
                "id": r.get("id", ""),
                "task_id": meta_raw.get("task_id") or r.get("id", ""),
                "title": r.get("title") or "",
                "status": r.get("status") or "",
                "steps": _safe_json_loads(r.get("steps"), []),
                "created_at": r.get("created_at", ""),
                "updated_at": r.get("updated_at", ""),
                "project": r.get("project", "default"),
                "profile": r.get("profile", "default"),
                "session_id": r.get("session_id", ""),
                "session_title": r.get("session_title", ""),
                "origin_platform": r.get("origin_platform", ""),
                "origin_client": r.get("origin_client", ""),
                "tags": _safe_json_loads(r.get("tags"), []),
                "relevance": _fts_relevance(r.get("_fts_rank", 0.0)),
                "metadata": meta_raw,
            })
        return out

    @_require_conn
    def search_research_fts(self, query: str, user_id: str = None,
                            project: str = None, profile: str = None,
                            tags: List[str] = None,
                            tags_match_all: bool = False,
                            limit: int = 5) -> List[Dict]:
        """DB-side research paper candidates via FTS5."""
        rows = self._search_fts_rows(
            "research_fts", "research_papers", query,
            user_id=user_id, project=project, profile=profile,
            tags=tags, tags_match_all=tags_match_all,
            tags_col="keywords", limit=limit)
        out = []
        for r in rows:
            meta_raw = _safe_json_loads(r.get("metadata"), {})
            if not isinstance(meta_raw, dict):
                meta_raw = {}
            title = r.get("title") or ""
            out.append({
                "id": r.get("id", ""),
                "title": title,
                "authors": _safe_json_loads(r.get("authors"), []),
                "year": r.get("year"),
                "journal": r.get("journal") or "",
                "abstract": r.get("abstract") or "",
                "keywords": _safe_json_loads(r.get("keywords"), []),
                "key_points": _safe_json_loads(r.get("key_points"), []),
                "domain": r.get("domain") or "general",
                "paper_type": r.get("paper_type") or "theory",
                "importance_score": r.get("importance_score") if r.get("importance_score") is not None else 0.5,
                "relevance": _fts_relevance(r.get("_fts_rank", 0.0)),
                "created_at": r.get("created_at", ""),
                "last_access_at": r.get("last_access_at", ""),
                "origin_platform": r.get("origin_platform", ""),
                "origin_client": r.get("origin_client", ""),
                "project": r.get("project", "default"),
                "profile": r.get("profile", "default"),
                "metadata": meta_raw,
            })
        return out

    @_require_conn
    def search_notes_fts(self, query: str, user_id: str = None,
                         project: str = None, profile: str = None,
                         tags: List[str] = None,
                         tags_match_all: bool = False,
                         limit: int = 5) -> List[Dict]:
        """DB-side research note candidates via FTS5."""
        rows = self._search_fts_rows(
            "notes_fts", "research_notes", query,
            user_id=user_id, project=project, profile=profile,
            tags=tags, tags_match_all=tags_match_all, limit=limit)
        out = []
        for r in rows:
            out.append({
                "id": r.get("id", ""),
                "user_id": r.get("user_id", ""),
                "topic": r.get("topic") or "",
                "content": r.get("content") or "",
                "linked_papers": _safe_json_loads(r.get("linked_papers"), []),
                "tags": _safe_json_loads(r.get("tags"), []),
                "origin_platform": r.get("origin_platform", ""),
                "origin_client": r.get("origin_client", ""),
                "project": r.get("project", "default"),
                "profile": r.get("profile", "default"),
                "created_at": r.get("created_at", ""),
                "updated_at": r.get("updated_at", ""),
                "relevance": _fts_relevance(r.get("_fts_rank", 0.0)),
            })
        return out

    @_require_conn
    def load_knowledge_parents(self, user_id: str = None,
                               project: str = None, profile: str = None,
                               limit: int = 5) -> List[Dict]:
        """Load one canonical row per knowledge parent for session briefing.

        Chunk 0 keeps the parent id, while child chunks carry ``id:cN``. Querying
        only parent/unchunked rows prevents several chunks of one document from
        occupying multiple briefing slots. Ranking mirrors memory_briefing's
        historical cognitive/trust preference, with a plain-recency fallback for
        databases where JSON extraction is unavailable.
        """
        where = ["(parent_id IS NULL OR parent_id = '' OR id = parent_id)"]
        params: list = []
        # Same normalized scope predicate as the shared builder; the parent
        # column predicate stays first because it is the most selective.
        scope_where, scope_params = _knowledge_scope_where(user_id, project, profile)
        where.extend(scope_where)
        params.extend(scope_params)
        base = "SELECT * FROM knowledge_memory WHERE " + " AND ".join(where)
        sql = (
            base
            + " ORDER BY CASE WHEN json_extract(metadata, '$.cognitive_pos') = 'nok' "
              "THEN 0 ELSE 1 END, "
              "COALESCE(CAST(json_extract(metadata, '$.trust_score') AS REAL), "
              "trust_score, 0.5) DESC, updated_at DESC LIMIT ?"
        )
        try:
            with self._lock:
                rows = self._conn.execute(sql, tuple(params + [max(1, int(limit))])).fetchall()
        except sqlite3.OperationalError:
            # A malformed metadata JSON value can make json_extract fail. Use a
            # bounded recency fallback instead of dropping the briefing.
            try:
                with self._lock:
                    rows = self._conn.execute(
                        base + " ORDER BY updated_at DESC LIMIT ?",
                        tuple(params + [max(1, int(limit))])).fetchall()
            except sqlite3.OperationalError as e:
                logger.warning("Knowledge parent briefing query failed: %s", e)
                return []
        return [_knowledge_row_to_record(r) for r in rows]

    def _knowledge_records_where(self, user_id: str = None,
                                 project: str = None, profile: str = None,
                                 domain: str = None,
                                 parents_only: bool = False):
        where, params = _knowledge_scope_where(user_id, project, profile)
        if domain:
            # Keep parity with the legacy agent, which treats metadata.category
            # as the domain when present.
            where.append(
                "(domain = ? OR (CASE WHEN json_valid(metadata) "
                "THEN json_extract(metadata, '$.category') ELSE '' END) = ?)")
            params.extend([domain, domain])
        if parents_only:
            where.append("(parent_id IS NULL OR parent_id = '' OR id = parent_id)")
        return where, params

    @_require_conn
    def load_knowledge_records(self, user_id: str = None,
                               project: str = None, profile: str = None,
                               domain: str = None, limit: int = None,
                               parents_only: bool = False) -> List[Dict]:
        """Load scoped knowledge rows from the full DB, not the hot mirror.

        Governance/export callers use this instead of ``knowledge_agent.store``
        so data outside the FTS hot-cache window remains visible. Scope follows
        the legacy tenant semantics; ``default`` project/profile are exact
        values, not shared buckets.
        """
        where, params = self._knowledge_records_where(
            user_id, project, profile, domain, parents_only)
        sql = "SELECT * FROM knowledge_memory"
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY updated_at DESC LIMIT ?"
        lim = max(1, int(limit or self._load_limit))
        with self._lock:
            rows = self._conn.execute(sql, tuple(params + [lim])).fetchall()
        return [_knowledge_row_to_record(r) for r in rows]

    @_require_conn
    def count_knowledge_records(self, user_id: str = None,
                                project: str = None, profile: str = None,
                                domain: str = None,
                                parents_only: bool = False) -> int:
        """Count scoped knowledge rows (or parents) across the full table."""
        where, params = self._knowledge_records_where(
            user_id, project, profile, domain, parents_only)
        sql = "SELECT COUNT(*) AS cnt FROM knowledge_memory"
        if where:
            sql += " WHERE " + " AND ".join(where)
        with self._lock:
            row = self._conn.execute(sql, tuple(params)).fetchone()
        return int(row["cnt"]) if row else 0

    @_require_conn
    def get_hot_knowledge_topics(self, threshold: int = 3,
                                 limit: int = 10) -> List[str]:
        """Aggregate hot domains/tags across the complete knowledge table."""
        threshold = max(1, int(threshold))
        counts: Dict[str, int] = {}
        with self._lock:
            rows = self._conn.execute(
                "SELECT domain, COUNT(*) AS cnt FROM knowledge_memory "
                "WHERE domain IS NOT NULL AND domain NOT IN ('', 'general') "
                "GROUP BY domain HAVING COUNT(*) >= ?",
                (threshold,)).fetchall()
            for row in rows:
                counts[str(row["domain"])] = int(row["cnt"])
            try:
                tag_rows = self._conn.execute(
                    "SELECT MIN(CAST(j.value AS TEXT)) AS tag, COUNT(*) AS cnt "
                    "FROM knowledge_memory k, json_each("
                    "CASE WHEN json_valid(k.tags) THEN k.tags ELSE '[]' END) j "
                    "WHERE j.type = 'text' AND CAST(j.value AS TEXT) <> '' "
                    "GROUP BY LOWER(CAST(j.value AS TEXT)) "
                    "HAVING COUNT(*) >= ?",
                    (threshold,)).fetchall()
                for row in tag_rows:
                    counts[f"_tag:{row['tag']}"] = int(row["cnt"])
            except sqlite3.OperationalError:
                # Domain aggregation remains useful if JSON1 is unavailable.
                pass
        hot = [topic for topic, count in counts.items() if count >= threshold]
        hot.sort(key=lambda topic: (-counts[topic], topic))
        return hot[:max(1, int(limit))]

    @_require_conn
    def get_knowledge_content(self, user_id: str, domain: str = "",
                             limit: int = 500) -> List[str]:
        """Return recent knowledge `content` strings (DB fallback for the core-term
        "known corpus" builder). Used only when the in-memory store is too small
        (cold start / eviction) to build a complete known-term set.
        """
        with self._lock:
            if not self._conn:
                return []
            if domain:
                rows = self._conn.execute(
                    "SELECT content FROM knowledge_memory WHERE user_id=? AND domain=? "
                    "ORDER BY created_at DESC LIMIT ?",
                    (user_id, domain, limit)).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT content FROM knowledge_memory WHERE user_id=? "
                    "ORDER BY created_at DESC LIMIT ?",
                    (user_id, limit)).fetchall()
            return [r["content"] for r in rows if r["content"]]

    @with_retry_on_busy()
    @_require_conn
    def save_hit(self, user_id: str, hit: bool, task_type: str = ""):
        """Record one binary retrieval-hit for RL significance verification."""
        with self._lock:
            self._conn.execute(
                "INSERT INTO hit_history (user_id, hit, task_type) VALUES (?,?,?)",
                (user_id, 1 if hit else 0, task_type or "")
            )
            self._maybe_commit()

    @_require_conn
    def get_hit_history(self, user_id: str, limit: int = 50,
                        task_type: str = None) -> List[Dict]:
        with self._lock:
            if task_type is not None:
                rows = self._conn.execute(
                    "SELECT hit, task_type, ts FROM hit_history WHERE user_id=? "
                    "AND task_type=? ORDER BY ts DESC, id DESC LIMIT ?",
                    (user_id, task_type, limit)).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT hit, task_type, ts FROM hit_history WHERE user_id=? "
                    "ORDER BY ts DESC, id DESC LIMIT ?",
                    (user_id, limit)).fetchall()
        return [dict(r) for r in rows]

    @with_retry_on_busy()
    @_require_conn
    def save_context_trace(self, session_id: str, trace: Dict) -> bool:
        """Update only the trace column of an existing context row.

        Recuris absorption #2: the retrieval trace is written after a
        retrieval without re-writing the messages payload. Returns False when
        the session row does not exist (caller decides whether to create it).
        """
        with self._lock:
            cursor = self._conn.execute(
                """UPDATE context_memory SET trace=?, updated_at=datetime('now')
                   WHERE session_id=?""",
                (json.dumps(trace, ensure_ascii=False), session_id),
            )
            self._maybe_commit()
            return cursor.rowcount > 0

    @with_retry_on_busy()
    @_require_conn
    def save_knowledge(self, knowledge_id: str, domain: str, content: str,
                       metadata: Dict = None, trust_score: float = 0.5,
                       entry_type: str = "fact", prerequisites: List = None,
                       output_template: str = "", user_id: str = "default",
                       project: str = "default", session_id: str = "",
                       session_title: str = "", tags: List = None,
                       profile: str = "default", language: str = "",
                       origin_platform: str = None, origin_client: str = None,
                       parent_id: str = "", chunk_index: int = 0,
                       chunk_total: int = 1):
        with self._lock:
            _acc = 0
            _acc_explicit = 0
            _m = metadata or {}
            if isinstance(_m, dict):
                _raw_acc = _m.get("access_count", 0)
                if isinstance(_raw_acc, (int, float)) and int(_raw_acc) > 0:
                    _acc = int(_raw_acc)
                    _acc_explicit = 1
            # Ownership guard: `id` is the global primary key, so replaying the
            # same id under a different user/project used to silently rewrite
            # the original row's project/tags and leave user_id pointing at the
            # previous owner — a cross-tenant data drift. Detect it here and
            # refuse instead (the ON CONFLICT WHERE clause below is the second
            # line of defence for a concurrent writer in another process).
            _existing = self._conn.execute(
                "SELECT user_id, content FROM knowledge_memory WHERE id=?",
                (knowledge_id,)).fetchone()
            if _existing is not None and _existing["user_id"] != user_id:
                raise ValueError(
                    f"knowledge id {knowledge_id!r} belongs to user "
                    f"{_existing['user_id']!r}; refusing overwrite by "
                    f"{user_id!r}"
                )
            # An access bump means "this memory was used again". A re-write of
            # identical content is not a use, so only count real changes; an
            # explicit metadata value wins outright.
            _content_changed = 1 if (
                _existing is not None
                and (_existing["content"] or "") != (content or "")
            ) else 0
            cursor = self._conn.execute("""
                INSERT INTO knowledge_memory (id, domain, content, metadata, trust_score,
                    entry_type, prerequisites, output_template, user_id, project, profile,
                    session_id, session_title, tags, language, access_count,
                    origin_platform, origin_client, parent_id, chunk_index, chunk_total,
                    updated_at, last_access_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, datetime('now'), datetime('now'))
                ON CONFLICT(id) DO UPDATE SET
                    content=excluded.content, metadata=excluded.metadata,
                    trust_score=excluded.trust_score, domain=excluded.domain,
                    tags=excluded.tags, project=excluded.project,
                    session_id=excluded.session_id, session_title=excluded.session_title,
                    language=excluded.language,
                    entry_type=excluded.entry_type,
                    prerequisites=excluded.prerequisites,
                    output_template=excluded.output_template,
                    origin_platform=excluded.origin_platform,
                    origin_client=excluded.origin_client,
                    parent_id=excluded.parent_id,
                    chunk_index=excluded.chunk_index,
                    chunk_total=excluded.chunk_total,
                    access_count=CASE
                        WHEN ? = 1 THEN MAX(knowledge_memory.access_count, ?)
                        WHEN ? = 1 THEN knowledge_memory.access_count + 1
                        ELSE knowledge_memory.access_count
                    END,
                    updated_at=datetime('now'),
                    last_access_at=datetime('now')
                WHERE knowledge_memory.user_id = excluded.user_id
            """, (knowledge_id, domain, content, json.dumps(metadata or {}), trust_score,
                  entry_type, json.dumps(prerequisites or []), output_template,
                  user_id, project, profile, session_id, session_title,
                  json.dumps(tags or []), language, _acc,
                  origin_platform or "", origin_client or "",
                  parent_id or "", int(chunk_index), int(chunk_total),
                  _acc_explicit, _acc, _content_changed))
            if cursor.rowcount == 0:
                raise ValueError(
                    f"knowledge id {knowledge_id!r} is owned by another user; "
                    f"update refused"
                )
            self._maybe_commit()

    @with_retry_on_busy()
    @_require_conn
    def save_knowledge_batch(self, rows: List[Dict]) -> int:
        """Batch upsert knowledge rows in one lock acquisition.

        v1.3.2 (Phase 0): mirrors save_knowledge semantics (ownership guard,
        explicit-access_count priority, content-change access bump) while
        doing ONE owner SELECT and ONE executemany — chunked ingestion was
        previously N sequential SELECT+upsert round-trips per document.
        """
        rows = [r for r in (rows or []) if isinstance(r, dict) and r.get("knowledge_id")]
        if not rows:
            return 0
        # Reject intra-batch cross-tenant duplicate ids before touching the DB,
        # and collapse same-owner duplicates (last occurrence wins) so the
        # returned count matches the rows actually written.
        dedup: Dict[str, Dict] = {}
        batch_owners: Dict[str, str] = {}
        for r in rows:
            kid = r["knowledge_id"]
            user_id = r.get("user_id", "default")
            prev_owner = batch_owners.get(kid)
            if prev_owner is not None and prev_owner != user_id:
                raise ValueError(
                    f"knowledge id {kid!r} appears multiple times in batch "
                    f"with different users ({prev_owner!r} vs {user_id!r})"
                )
            batch_owners[kid] = user_id
            dedup[kid] = r
        rows = list(dedup.values())
        with self._lock:
            # Ownership guard in one query.
            ids = [r["knowledge_id"] for r in rows]
            existing = {}
            for start in range(0, len(ids), 400):
                chunk = ids[start:start + 400]
                ph = ",".join("?" * len(chunk))
                q = self._conn.execute(
                    f"SELECT id, user_id, content FROM knowledge_memory WHERE id IN ({ph})",
                    tuple(chunk))
                for row in q.fetchall():
                    existing[row["id"]] = row
            params = []
            for r in rows:
                kid = r["knowledge_id"]
                user_id = r.get("user_id", "default")
                meta = r.get("metadata") or {}
                _acc = 0
                _acc_explicit = 0
                if isinstance(meta, dict):
                    try:
                        raw_acc = int(meta.get("access_count", 0) or 0)
                    except (TypeError, ValueError):
                        raw_acc = 0
                    if raw_acc > 0:
                        _acc = raw_acc
                        _acc_explicit = 1
                ex = existing.get(kid)
                if ex is not None and ex["user_id"] != user_id:
                    raise ValueError(
                        f"knowledge id {kid!r} belongs to user {ex['user_id']!r}; "
                        f"refusing overwrite by {user_id!r}"
                    )
                content = r.get("content", "")
                content_changed = 1 if (
                    ex is not None and (ex["content"] or "") != (content or "")
                ) else 0
                params.append((
                    kid, r.get("domain", "general"), content,
                    json.dumps(meta), r.get("trust_score", 0.5),
                    r.get("entry_type", "fact"),
                    json.dumps(r.get("prerequisites") or []),
                    r.get("output_template", ""),
                    user_id, r.get("project", "default"),
                    r.get("profile", "default"), r.get("session_id", ""),
                    r.get("session_title", ""),
                    json.dumps(r.get("tags") or []),
                    r.get("language", ""), _acc,
                    r.get("origin_platform") or "",
                    r.get("origin_client") or "",
                    r.get("parent_id") or "",
                    int(r.get("chunk_index", 0) or 0),
                    int(r.get("chunk_total", 1) or 1),
                    _acc_explicit, _acc, content_changed,
                ))
            cursor = self._conn.executemany("""
                INSERT INTO knowledge_memory (id, domain, content, metadata, trust_score,
                    entry_type, prerequisites, output_template, user_id, project, profile,
                    session_id, session_title, tags, language, access_count,
                    origin_platform, origin_client, parent_id, chunk_index, chunk_total,
                    updated_at, last_access_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, datetime('now'), datetime('now'))
                ON CONFLICT(id) DO UPDATE SET
                    content=excluded.content, metadata=excluded.metadata,
                    trust_score=excluded.trust_score, domain=excluded.domain,
                    tags=excluded.tags, project=excluded.project,
                    session_id=excluded.session_id, session_title=excluded.session_title,
                    language=excluded.language,
                    entry_type=excluded.entry_type,
                    prerequisites=excluded.prerequisites,
                    output_template=excluded.output_template,
                    origin_platform=excluded.origin_platform,
                    origin_client=excluded.origin_client,
                    parent_id=excluded.parent_id,
                    chunk_index=excluded.chunk_index,
                    chunk_total=excluded.chunk_total,
                    access_count=CASE
                        WHEN ? = 1 THEN MAX(knowledge_memory.access_count, ?)
                        WHEN ? = 1 THEN knowledge_memory.access_count + 1
                        ELSE knowledge_memory.access_count
                    END,
                    updated_at=datetime('now'),
                    last_access_at=datetime('now')
                WHERE knowledge_memory.user_id = excluded.user_id
            """, params)
            self._maybe_commit()
            # executemany rowcount is the number of rows actually inserted or
            # updated; fall back to the unique batch size when the driver does
            # not report it.
            if cursor is not None and getattr(cursor, "rowcount", -1) is not None and cursor.rowcount >= 0:
                return int(cursor.rowcount)
            return len(params)

    @with_retry_on_busy()
    @_require_conn
    def save_research_paper(self, paper_id: str, title: str, authors: List = None,
                            year: int = None, journal: str = None, abstract: str = "",
                            keywords: List = None, domain: str = "general",
                            paper_type: str = "theory", key_points: List = None,
                            importance_score: float = 0.5, metadata: Dict = None,
                            project: str = "default", user_id: str = "default",
                            profile: str = "default",
                            origin_platform: str = None, origin_client: str = None):
        with self._lock:
            self._conn.execute("""
                INSERT INTO research_papers (id, title, authors, year, journal,
                    abstract, keywords, domain, paper_type, key_points,
                    importance_score, metadata, project, profile, user_id,
                    origin_platform, origin_client, last_access_at)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,datetime('now'))
                ON CONFLICT(id) DO UPDATE SET
                    title=excluded.title, authors=excluded.authors, year=excluded.year,
                    journal=excluded.journal, abstract=excluded.abstract,
                    keywords=excluded.keywords, domain=excluded.domain,
                    paper_type=excluded.paper_type, key_points=excluded.key_points,
                    importance_score=excluded.importance_score,
                    metadata=excluded.metadata, project=excluded.project,
                    profile=excluded.profile, user_id=excluded.user_id,
                    origin_platform=excluded.origin_platform,
                    origin_client=excluded.origin_client,
                    last_access_at=datetime('now')
            """, (paper_id, title, json.dumps(authors or []), year, journal, abstract,
                  json.dumps(keywords or []), domain, paper_type, json.dumps(key_points or []),
                  importance_score, json.dumps(metadata or {}), project, profile, user_id,
                  origin_platform or "", origin_client or ""))
            self._maybe_commit()

    @with_retry_on_busy()
    @_require_conn
    def save_research_note(self, note_id: str, user_id: str, topic: str,
                           content: str, linked_papers: List = None, tags: List = None,
                           project: str = "default", profile: str = "default",
                           origin_platform: str = None, origin_client: str = None):
        with self._lock:
            self._conn.execute("""
                INSERT INTO research_notes (id, user_id, topic, content, linked_papers, tags, project, profile, origin_platform, origin_client)
                VALUES (?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(id) DO UPDATE SET
                    content=excluded.content,
                    linked_papers=excluded.linked_papers, tags=excluded.tags,
                    topic=excluded.topic, project=excluded.project,
                    profile=excluded.profile, user_id=excluded.user_id,
                    origin_platform=excluded.origin_platform,
                    origin_client=excluded.origin_client,
                    updated_at=datetime('now')
            """, (note_id, user_id, topic, content,
                  json.dumps(linked_papers or []), json.dumps(tags or []),
                  project, profile, origin_platform or "", origin_client or ""))
            self._maybe_commit()

    # ═══════════════════════════════════════════════════
    # SEARCH
    # ═══════════════════════════════════════════════════

    @_require_conn
    def search_context(self, user_id: str, query: str = None,
                        platform: str = None, limit: int = 3,
                        profile: str = "default") -> List[Dict]:
        # v1.2.20: retrieval-trace rows carry messages=[] and share this table
        # with conversation rows. Because the query is ORDER BY updated_at
        # LIMIT ?, a freshly-written trace row always outranks the previous
        # turn's conversation row and consumes one context slot (default
        # context_limit=2 -> only 1 real row, 0 when a project filter drops
        # the other). Trace rows are write-only evidence, never context, so
        # exclude empty payloads at the source.
        where = ("WHERE user_id = ? AND profile = ? "
                 "AND messages NOT IN ('[]', '')")
        params = [user_id, profile]
        if platform:
            where += " AND platform = ?"
            params.append(platform)
        if query:
            # Escape LIKE wildcards to prevent unintended broad matching
            safe_query = query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            where += " AND messages LIKE ? ESCAPE '\\'"
            params.append(f"%{safe_query}%")
        with self._lock:
            rows = self._conn.execute(
                f"SELECT * FROM context_memory {where} ORDER BY updated_at DESC LIMIT ?",
                params + [limit]).fetchall()
        return [{k: (_safe_json_loads(r[k], []) if k == "messages" else r[k])
                 for k in r.keys()} for r in rows]
    @_require_conn
    def context_exists(self, session_id: str) -> bool:
        """True when a context row already exists for this (stable) session key.

        Used by the client hook handlers for idempotent per-turn storage: the
        hook computes a deterministic session key from the turn fingerprint and
        skips the write when the row is already present (Stop + SessionEnd must
        not duplicate the same turn). Reaches only the public connection under
        the store lock.
        """
        with self._lock:
            row = self._conn.execute(
                "SELECT 1 FROM context_memory WHERE session_id=? LIMIT 1",
                (session_id,)).fetchone()
            return bool(row)

    @with_retry_on_busy()
    @_require_conn
    def save_rl_weights(self, user_id: str, weights: Dict[str, float],
                        profile: str = "default"):
        with self._lock:
            existing = self._get_user_raw(user_id, profile)
            if existing:
                self._conn.execute("""
                    UPDATE user_memory SET preferences = json_set(
                        CASE WHEN json_type(preferences) IS NULL THEN '{}' ELSE preferences END,
                        '$.rl_weights', json(?)
                    ), last_updated = datetime('now'), last_access_at = datetime('now')
                    WHERE user_id = ? AND profile = ?
                """, (json.dumps(weights), user_id, profile))
            else:
                self._conn.execute("""
                    INSERT INTO user_memory (user_id, preferences, profile, last_updated, last_access_at)
                    VALUES (?, json_object('rl_weights', json(?)), ?, datetime('now'), datetime('now'))
                """, (user_id, json.dumps(weights), profile))
            self._maybe_commit()

    @_require_conn
    def load_rl_weights(self, user_id: str, profile: str = None) -> Optional[Dict[str, float]]:
        with self._lock:
            if profile:
                row = self._conn.execute(
                    "SELECT preferences FROM user_memory WHERE user_id = ? AND profile = ?",
                    (user_id, profile),
                ).fetchone()
            else:
                row = self._conn.execute(
                    "SELECT preferences FROM user_memory WHERE user_id = ?", (user_id,)
                ).fetchone()
        if row:
            try:
                prefs = json.loads(row["preferences"])
                rlw = prefs.get("rl_weights")
                return rlw if isinstance(rlw, dict) else None
            except (json.JSONDecodeError, TypeError):
                pass
        return None

    # ── Transcripts (v1.1.0) ─────────────────────────────

    @with_retry_on_busy()
    @_require_conn
    def save_transcript(self, session_id: str, user_id: str, messages: List,
                        project: str = "default", profile: str = "default",
                        origin_platform: str = None, origin_client: str = None):
        with self._lock:
            self._conn.execute("""
                INSERT INTO session_transcripts (session_id, user_id, project, profile, messages, origin_platform, origin_client, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, datetime('now'))
                ON CONFLICT(session_id) DO UPDATE SET
                    messages=excluded.messages, updated_at=datetime('now'),
                    origin_platform=excluded.origin_platform,
                    origin_client=excluded.origin_client
            """, (session_id, user_id, project, profile,
                  json.dumps(messages, ensure_ascii=False),
                  origin_platform or "", origin_client or ""))
            self._maybe_commit()

    @with_retry_on_busy()
    @_require_conn
    def save_transcript_summary(self, session_id: str, summary: str,
                                key_decisions: List = None, user_id: str = None):
        with self._lock:
            # INSERT OR IGNORE then UPDATE, so a summary for a missing
            # transcript row is not silently lost (no bare UPDATE no-op).
            # user_id is persisted when supplied so a summary-only row is not
            # invisible to user-scoped transcript searches.
            self._conn.execute("""
                INSERT OR IGNORE INTO session_transcripts
                (session_id, user_id, messages, updated_at)
                VALUES (?, ?, '[]', datetime('now'))
            """, (session_id, user_id))
            self._conn.execute("""
                UPDATE session_transcripts
                SET compressed_summary=?, key_decisions=?,
                    updated_at=datetime('now')
                WHERE session_id=?
            """, (summary, json.dumps(key_decisions or []), session_id))
            self._maybe_commit()

    @_require_conn
    def _get_recent_session_count(self, user_id: str, days: int = 7) -> int:
        """Count distinct sessions for a user in the last N days."""
        try:
            with self._lock:
                cursor = self._conn.execute(
                    "SELECT COUNT(DISTINCT session_id) FROM session_transcripts "
                    "WHERE user_id=? AND julianday(created_at) >= julianday(datetime('now', ?))",
                    (user_id, f"-{days} days")
                )
                return cursor.fetchone()[0]
        except Exception:
            return 0

    @_require_conn
    def search_transcripts(self, query: str, user_id: str = None,
                           project: str = None, limit: int = 5,
                           profile: str = None) -> List[Dict]:
        # v1.3.2 (Phase 0): FTS first, then merge LIKE matches for FTS misses
        # (substrings / tokenization-gap queries) and fall back fully on FTS
        # unavailability. Scope predicates are strict for both paths.
        fts_rows = []
        if getattr(self, "_fts_enabled", False):
            try:
                fts_rows = self._search_fts_rows(
                    "transcripts_fts", "session_transcripts", query,
                    user_id=user_id, project=project, profile=profile,
                    limit=limit, exact_user=True)
                for r in fts_rows:
                    r.pop("_fts_rank", None)
            except Exception as exc:
                logger.debug("transcripts FTS failed, falling back to LIKE: %s", exc)
                fts_rows = []
        if len(fts_rows) >= limit:
            return fts_rows[:limit]
        # Escape LIKE wildcards to prevent unintended broad matching
        safe_query = query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        where_parts = []
        params = []
        if user_id:
            where_parts.append("user_id=?")
            params.append(user_id)
        if project:
            where_parts.append("project=?")
            params.append(project)
        if profile is not None:
            where_parts.append("COALESCE(profile, '')=?")
            params.append(profile)
        w = " WHERE " + " AND ".join(where_parts) + " AND " if where_parts else " WHERE "
        sql = f"SELECT * FROM session_transcripts{w}(messages LIKE ? ESCAPE '\\' OR compressed_summary LIKE ? ESCAPE '\\')"
        params += [f"%{safe_query}%", f"%{safe_query}%"]
        sql += f" ORDER BY updated_at DESC LIMIT ?"
        params.append(max(1, int(limit)))
        with self._lock:
            rows = self._conn.execute(sql, params).fetchall()
        like_rows = [dict(r) for r in rows]
        if not fts_rows:
            return like_rows
        seen = {r.get("session_id") for r in fts_rows}
        merged = list(fts_rows)
        for r in like_rows:
            if r.get("session_id") in seen:
                continue
            seen.add(r.get("session_id"))
            merged.append(r)
            if len(merged) >= limit:
                break
        return merged[:limit]

    @staticmethod
    def _transcript_text(content) -> str:
        if isinstance(content, str):
            return content
        if content is None:
            return ""
        try:
            return json.dumps(content, ensure_ascii=False)
        except Exception:
            return str(content)

    @staticmethod
    def _transcript_snippets(messages: List, query: str = "",
                             max_snippets: int = 3,
                             snippet_chars: int = 200) -> List[Dict[str, str]]:
        q = str(query or "").strip().casefold()
        terms = [t for t in q.split() if t]
        snippets: List[Dict[str, str]] = []
        for idx, msg in enumerate(messages):
            if not isinstance(msg, dict):
                continue
            content = SqliteStore._transcript_text(msg.get("content", ""))
            lower = content.casefold()
            matched = bool(q and (q in lower or any(t in lower for t in terms)))
            if not matched:
                continue
            pos = lower.find(q) if q and q in lower else 0
            start = max(0, pos - max(0, snippet_chars // 3))
            text = content[start:start + snippet_chars]
            snippets.append({
                "index": idx,
                "role": str(msg.get("role", "")),
                "content": text,
            })
            if len(snippets) >= max_snippets:
                break
        return snippets

    @staticmethod
    def _transcript_session_meta(row: Dict, query: str = "") -> Dict:
        row = dict(row)
        raw_messages = row.pop("messages", None)
        messages = _safe_json_loads(raw_messages, [])
        if not isinstance(messages, list):
            messages = []
        summary = row.pop("compressed_summary", "") or ""
        decisions = _safe_json_loads(row.pop("key_decisions", None), [])
        if not isinstance(decisions, list):
            decisions = []
        row.update({
            "message_count": len(messages),
            "has_summary": bool(str(summary).strip()),
            "summary_preview": str(summary)[:300],
            "key_decisions_count": len(decisions),
        })
        if query:
            row["snippets"] = SqliteStore._transcript_snippets(messages, query)
        return row

    @_require_conn
    def list_sessions(self, user_id: str, project: str = None,
                      profile: str = None, limit: int = 20,
                      offset: int = 0) -> List[Dict]:
        if not user_id:
            return []
        limit = max(1, min(int(limit), 100))
        offset = max(0, int(offset))
        where_parts = ["user_id=?"]
        params: List[Any] = [user_id]
        if project is not None:
            where_parts.append("COALESCE(project, '')=?")
            params.append(project)
        if profile is not None:
            where_parts.append("COALESCE(profile, '')=?")
            params.append(profile)
        sql = (
            "SELECT session_id, user_id, project, profile, messages, "
            "compressed_summary, key_decisions, created_at, updated_at, "
            "origin_platform, origin_client FROM session_transcripts "
            f"WHERE {' AND '.join(where_parts)} "
            "ORDER BY updated_at DESC, session_id DESC LIMIT ? OFFSET ?"
        )
        params.extend([limit, offset])
        with self._lock:
            rows = self._conn.execute(sql, tuple(params)).fetchall()
        return [self._transcript_session_meta(dict(r)) for r in rows]

    @_require_conn
    def read_session(self, session_id: str, user_id: str,
                     project: str = None, profile: str = None,
                     offset: int = 0, limit: int = 100,
                     max_chars_per_message: int = 2000,
                     max_total_chars: int = 16000) -> Optional[Dict]:
        if not session_id or not user_id:
            return None
        limit = max(1, min(int(limit), 200))
        offset = max(0, int(offset))
        max_chars_per_message = max(64, min(int(max_chars_per_message), 10000))
        max_total_chars = max(256, min(int(max_total_chars), 100000))
        where_parts = ["session_id=?", "user_id=?"]
        params: List[Any] = [session_id, user_id]
        if project is not None:
            where_parts.append("COALESCE(project, '')=?")
            params.append(project)
        if profile is not None:
            where_parts.append("COALESCE(profile, '')=?")
            params.append(profile)
        sql = (
            "SELECT session_id, user_id, project, profile, messages, "
            "compressed_summary, key_decisions, created_at, updated_at, "
            "origin_platform, origin_client FROM session_transcripts "
            f"WHERE {' AND '.join(where_parts)}"
        )
        with self._lock:
            row = self._conn.execute(sql, tuple(params)).fetchone()
        if row is None:
            return None
        row = dict(row)
        messages = _safe_json_loads(row.pop("messages", None), [])
        if not isinstance(messages, list):
            messages = []
        summary = row.pop("compressed_summary", "") or ""
        decisions = _safe_json_loads(row.pop("key_decisions", None), [])
        if not isinstance(decisions, list):
            decisions = []
        page = messages[offset:offset + limit]
        out_messages: List[Dict[str, Any]] = []
        total_chars = 0
        truncated = False
        for rel_idx, msg in enumerate(page):
            if not isinstance(msg, dict):
                continue
            content = self._transcript_text(msg.get("content", ""))
            content_truncated = False
            if len(content) > max_chars_per_message:
                content = content[:max_chars_per_message]
                content_truncated = True
            remaining = max_total_chars - total_chars
            if remaining <= 0:
                truncated = True
                break
            if len(content) > remaining:
                content = content[:remaining]
                content_truncated = True
            if content_truncated:
                truncated = True
            out_messages.append({
                "index": offset + rel_idx,
                "role": str(msg.get("role", "")),
                "content": content,
                "truncated": content_truncated,
            })
            total_chars += len(content)
        if offset + len(out_messages) < len(messages):
            truncated = True
        row.update({
            "message_count": len(messages),
            "offset": offset,
            "returned": len(out_messages),
            "messages": out_messages,
            "truncated": truncated,
            "has_summary": bool(str(summary).strip()),
            "summary_preview": str(summary)[:300],
            "key_decisions_count": len(decisions),
        })
        return row

    @_require_conn
    def search_sessions(self, query: str, user_id: str,
                        project: str = None, profile: str = None,
                        limit: int = 10, offset: int = 0) -> List[Dict]:
        if not query or not user_id:
            return []
        limit = max(1, min(int(limit), 50))
        offset = max(0, int(offset))
        rows = self.search_transcripts(
            query, user_id=user_id, project=project, profile=profile,
            limit=limit + offset)
        rows = rows[offset:offset + limit]
        return [self._transcript_session_meta(dict(r), query=query)
                for r in rows]

    # ── Reflection ───────────────────────────────────────

    @with_retry_on_busy()
    @_require_conn
    def save_reflection(self, data: dict):
        with self._lock:
            # P1-3 note (v1.2.14 review): reflections are introspection
            # products with no external client, so origin_client stays empty
            # (transparent to any client filter); the transport lives in the
            # legacy `platform` column, which query_memory reads for
            # reflections. No envelope is attached by design.
            ref = data.get("reflection", {})
            # Recuris absorption #1: the component attribution (primary_owner/
            # failure_type) rides the meta JSON so reflections can be grouped
            # and queried by owner without a schema migration.
            _meta = dict(data.get("meta", {})) if isinstance(data.get("meta"), dict) else {}
            if ref.get("primary_owner"):
                _meta.setdefault("primary_owner", ref["primary_owner"])
            if ref.get("failure_type"):
                _meta.setdefault("failure_type", ref["failure_type"])
            if ref.get("attribution"):
                _meta.setdefault("attribution", ref["attribution"])
            # P1-2 (v1.2.16 audit): idempotent reflection write. The id is
            # unique per reflection (native + fallback use uuid/time_ns()), and
            # _process_reflection is the single writer, so a real collision is
            # not expected — but if one ever occurs, INSERT OR IGNORE preserves
            # the first (already-persisted) reflection instead of OR REPLACE
            # silently wiping it with a replay of the same id.
            self._conn.execute(
                """INSERT OR IGNORE INTO reflections
                (id, user_id, platform, source_episodic_ids,
                 key_insights, user_preferences, procedural_rules,
                 new_knowledge, importance_scores, forget_suggestions,
                 confidence, meta, created_at)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    data.get("id", ""),
                    data.get("user_id", ""),
                    data.get("platform", "default"),
                    json.dumps(data.get("source_episodic_ids", [])),
                    json.dumps(ref.get("key_insights", [])),
                    json.dumps(ref.get("user_preferences", [])),
                    json.dumps(ref.get("procedural_rules", [])),
                    json.dumps(ref.get("new_knowledge", [])),
                    json.dumps(ref.get("importance_scores", {})),
                    json.dumps(ref.get("forget_suggestions", [])),
                    ref.get("confidence", 0.0),
                    json.dumps(_meta),
                    _norm_ts(data.get("created_at")) or _norm_ts(datetime.now(timezone.utc)),
                ),
            )
            self._maybe_commit()

    # ── Daily reflection quota (P5-B): per-(user, date) counters ──

    @with_retry_on_busy()
    @_require_conn
    def get_daily_reflection_count(self, user_id: str, date: str) -> int:
        """Return how many reflections this user has consumed on the given UTC
        date (ISO yyyy-mm-dd). Missing row → 0."""
        with self._lock:
            row = self._conn.execute(
                "SELECT count FROM reflection_daily_count WHERE user_id=? AND date=?",
                (user_id, date),
            ).fetchone()
            return int(row["count"]) if row else 0

    @with_retry_on_busy()
    @_require_conn
    def increment_daily_reflection_count(self, user_id: str, date: str,
                                         limit: int = None):
        """Atomically consume one unit of the daily reflection quota.

        With ``limit`` (audit P1-4, reflection side): the limit check and the
        consume are a SINGLE conditional upsert, so two processes sharing the
        DB can no longer both pass a separate check and both increment past
        the limit. Returns ``(new_count, allowed)``.

        With ``limit=None`` the legacy unconditional increment runs (backward
        compatible with existing callers/tests) and returns the new count.
        """
        with self._lock:
            if limit is None:
                self._conn.execute(
                    """INSERT INTO reflection_daily_count (user_id, date, count)
                       VALUES (?, ?, 1)
                       ON CONFLICT(user_id, date) DO UPDATE SET count = count + 1""",
                    (user_id, date),
                )
                self._maybe_commit()
                row = self._conn.execute(
                    "SELECT count FROM reflection_daily_count WHERE user_id=? AND date=?",
                    (user_id, date),
                ).fetchone()
                return int(row["count"]) if row else 1
            cur = self._conn.execute(
                """INSERT INTO reflection_daily_count (user_id, date, count)
                   VALUES (?, ?, 1)
                   ON CONFLICT(user_id, date) DO UPDATE SET count = count + 1
                   WHERE reflection_daily_count.count < ?""",
                (user_id, date, limit),
            )
            allowed = cur.rowcount > 0
            self._maybe_commit()
            row = self._conn.execute(
                "SELECT count FROM reflection_daily_count WHERE user_id=? AND date=?",
                (user_id, date),
            ).fetchone()
            return (int(row["count"]) if row else 1, allowed)

    @with_retry_on_busy()
    @_require_conn
    def decrement_daily_reflection_count(self, user_id: str, date: str) -> int:
        """Refund one reserved quota unit (floor 0).

        Pairs with the ``limit`` form of increment_daily_reflection_count: a
        reserved reflection that fails to produce a consumable result returns
        its slot so failed attempts never consume quota."""
        with self._lock:
            self._conn.execute(
                """UPDATE reflection_daily_count SET count = count - 1
                   WHERE user_id=? AND date=? AND count > 0""",
                (user_id, date),
            )
            self._maybe_commit()
            row = self._conn.execute(
                "SELECT count FROM reflection_daily_count WHERE user_id=? AND date=?",
                (user_id, date),
            ).fetchone()
            return int(row["count"]) if row else 0

    @_require_conn
    def get_recent_episodic(self, user_id: str, count: int = 8,
                            profile: str = None) -> List[Dict]:
        where = "user_id=?"
        params = [user_id]
        if profile:
            where += " AND profile=?"
            params.append(profile)
        with self._lock:
            rows = self._conn.execute(
                f"SELECT id, user_id, title, status, steps, created_at, project, tags, session_id, profile, metadata "
                f"FROM task_memory WHERE {where} ORDER BY created_at DESC LIMIT ?",
                params + [count],
            ).fetchall()
            records = []
            for r in rows:
                rec = dict(r)
                meta = _safe_json_loads(rec.get("metadata"), {})
                if isinstance(meta, dict) and meta.get("task_id"):
                    rec["task_id"] = meta["task_id"]
                records.append(rec)
        # Enrich with content summary from experience_memory for reflection engine
        # M-R8 fix: batch all session lookups into a single WHERE ... IN query
        # instead of one query per record (N+1). Same (user, session) → summary
        # mapping for any session that may repeat across tasks.
        sids = sorted({r.get("session_id", "") for r in records if r.get("session_id")})
        exp_by_sid = {}
        if sids:
            placeholders = ",".join("?" * len(sids))
            with self._lock:
                exp_rows = self._conn.execute(
                    f"SELECT session_id, summary FROM experience_memory "
                    f"WHERE user_id=? AND session_id IN ({placeholders}) "
                    f"ORDER BY created_at DESC, id ASC",
                    [user_id] + sids,
                ).fetchall()
            for er in exp_rows:
                # P10 fix: previous code had no ORDER BY, so which row "won" the
                # map overwrite was unspecified (whichever SQLite returned last).
                # With explicit DESC ordering, the first row per (user, session)
                # is the most recent; keep it with first-wins semantics so the
                # reflection engine is guaranteed the freshest summary.
                exp_by_sid.setdefault(er["session_id"], er["summary"])
        for rec in records:
            sid = rec.get("session_id", "")
            if sid and sid in exp_by_sid:
                rec["content"] = exp_by_sid[sid]
            else:
                rec["content"] = rec.get("title", "")
        # v1.3.2 (Phase 0): attach persisted retrieval traces (trace rows are
        # keyed `<session>:trace` or `<task_id>:trace` under
        # stable_memory_key(user_id, ...)). Batch lookup, strictly scoped to
        # this user; never fails the caller.
        trace_ids = sorted({
            tid for rec in records
            for tid in (rec.get("session_id"), rec.get("task_id"), rec.get("id"))
            if tid
        })
        traces = {}
        try:
            traces = self.get_retrieval_traces_batch(user_id, trace_ids)
        except Exception:
            logger.debug("get_recent_episodic trace batch failed", exc_info=True)
        for rec in records:
            for key in (rec.get("session_id"), rec.get("task_id"), rec.get("id")):
                tr = traces.get(key) if key else None
                if tr:
                    rec["trace"] = tr
                    break
        return records

    @_require_conn
    def get_gate_paired_samples(self, user_id: str):
        """Return ``(base_items, cand_items)`` for the reflection admission gate.

        v1.3.2 has no per-entry before/after hit-event log, so no trustworthy
        paired sample exists yet. Returning ``None`` keeps the gate honest
        (``insufficient``) instead of fabricating a comparison; a future schema
        (or a store override/test double) can implement the same interface.
        """
        return None

    @_require_conn
    def get_retrieval_traces_batch(self, user_id: str,
                                   session_ids: List[str]) -> Dict[str, Dict]:
        """Batch-load persisted retrieval traces for *user_id*'s sessions.

        v1.3.2 (Phase 0): the trace row created by _persist_retrieval_trace is
        keyed by stable_memory_key(user_id, f"{session_id}:trace"). This is the
        first consumer of that data in the reflection loop. Only a compact,
        bounded subset of the trace is returned (never raw messages).
        """
        sids = [str(s) for s in (session_ids or []) if s]
        if not sids or not self._conn:
            return {}
        key_to_sid = {
            stable_memory_key(user_id, f"{sid}:trace"): sid for sid in sids
        }
        keys = list(key_to_sid.keys())
        placeholders = ",".join("?" * len(keys))
        with self._lock:
            rows = self._conn.execute(
                f"SELECT session_id, trace FROM context_memory "
                f"WHERE user_id=? AND session_id IN ({placeholders})",
                [user_id] + keys,
            ).fetchall()
        out: Dict[str, Dict] = {}
        for row in rows:
            sid = key_to_sid.get(row["session_id"])
            if not sid:
                continue
            raw = _safe_json_loads(row["trace"], {})
            if not isinstance(raw, dict) or not raw:
                continue
            retrieved = raw.get("retrieved") or []
            if isinstance(retrieved, list):
                retrieved = retrieved[:20]
            out[sid] = {
                "schema": raw.get("schema", ""),
                "query": str(raw.get("query") or "")[:200],
                "retrieved": retrieved,
                "retrieved_counts_by_source": raw.get("retrieved_counts_by_source") or {},
                "top_n": raw.get("top_n", 0),
                "captured_at": raw.get("captured_at", ""),
            }
        return out

    # ── Structured provenance query (v1.2.14) ──────────────

    # memory_type → (table, captured-column, content column, id column)
    # context/transcript key on session_id; everything else on id.
    QUERY_TABLES = {
        "knowledge": ("knowledge_memory", "created_at", "content", "id"),
        "experience": ("experience_memory", "created_at", "summary", "id"),
        "task": ("task_memory", "created_at", "title", "id"),
        "context": ("context_memory", "created_at", "messages", "session_id"),
        "research": ("research_papers", "created_at", "title", "id"),
        "note": ("research_notes", "updated_at", "topic", "id"),
        "transcript": ("session_transcripts", "created_at", "messages", "session_id"),
        "reflection": ("reflections", "created_at", "key_insights", "id"),
    }

    def _table_columns(self, table: str) -> set:
        """Cached column-name set for a table (P0-1 v1.2.17 review).

        The memory tables do NOT share one schema (reflections has no profile
        column, several tables have no tags/origin columns). Query predicates
        must be gated on the real columns or they raise OperationalError, which
        query_memory() treats as "skip this table" — silently dropping whole
        memory types. Uses PRAGMA table_info, cached per (connection, table).
        """
        cache = getattr(self, "_column_cache", None)
        if cache is None:
            cache = self._column_cache = {}
        if table in cache:
            return cache[table]
        # P1-7 (v1.3.0 audit): the cache dict and the connection are both
        # shared between threads — take the lock so a PRAGMA never interleaves
        # with another thread's statement, and so two threads cannot race on
        # the cache write. The lock is re-entrant, so callers that already
        # hold it (query_memory) are unaffected.
        with self._lock:
            if table in cache:
                return cache[table]
            try:
                rows = self._conn.execute(
                    f"PRAGMA table_info({table})").fetchall()
                cols = {r[1] for r in rows}
            except sqlite3.Error:
                cols = set()
            cache[table] = cols
        return cols

    def _query_rows(self, type_name: str, table: str, captured_col: str,
                    content_col: str, id_col: str,
                    user_id: str, profile: str, project: str,
                    tags, tags_match_all: bool,
                    origin_platform: str, origin_client: str,
                    date_from: str, date_to: str, limit: int) -> List[Dict]:
        """Run one structured provenance query against a single table.

        Every filter is a bound parameter; tags are matched in Python
        (case-insensitive, OR/AND) since JSON-array membership is not indexable.
        origin filters use the origin_* columns; the legacy `platform` column
        answers transport queries on context/reflections.
        """
        cols = self._table_columns(table)
        where = ["user_id = ?"]
        params: list = [user_id]
        # P0-1 (v1.2.17 review): reflections has no profile column and several
        # tables (context_transcripts, research_papers, reflections) have no
        # tags column. Referencing a missing column raised OperationalError,
        # which query_memory swallowed as "skip this table" — so tagged queries
        # silently dropped whole memory types. Gate every optional predicate on
        # the table's actual columns instead of assuming a uniform schema.
        if profile and "profile" in cols:
            where.append("profile = ?")
            params.append(profile)
        if project:
            where.append("project = ?")
            params.append(project)
        # Transport: origin_platform where it exists, legacy platform elsewhere.
        # (P0-1 v1.2.17: also gate on the column actually existing.)
        transport_col = "origin_platform" if "origin_platform" in cols else "platform"
        if origin_platform and transport_col in cols:
            # Observation fix (v1.2.14 review): rows whose transport is the
            # migration-era 'default' placeholder (or empty) count as
            # "no origin" and pass any transport filter, consistent with the
            # "empty record origin passes" rule everywhere else.
            where.append(
                f"({transport_col} = ? OR {transport_col} = '' OR {transport_col} = 'default')")
            params.append(origin_platform)
        if origin_client and "origin_client" in cols:
            where.append("origin_client = ?")
            params.append(origin_client)
        if date_from:
            where.append(f"date({captured_col}) >= date(?)")
            params.append(date_from)
        if date_to:
            where.append(f"date({captured_col}) <= date(?)")
            params.append(date_to)
        # P1-1 (v1.2.16 audit) + P0-1/P1-5 (v1.2.17 review): the SQL LIMIT
        # previously applied BEFORE the Python-side tags filter, so a sparse tag
        # (say 1 row tagged 'audit' in 150) was systematically missed whenever
        # the newest `limit` rows didn't include it. The predicate is now pushed
        # into SQL, but ONLY for tables that actually own a tags column, and the
        # json_each call is guarded by json_valid so a legacy non-JSON value
        # cannot abort the whole table. AND semantics are expressed exactly in
        # SQL (one EXISTS per tag) so the LIMIT window can never starve them.
        has_tags_col = "tags" in cols
        if tags and has_tags_col:
            _tag_vals = [t.strip() for t in tags or []
                         if isinstance(t, str) and t.strip()]
            if _tag_vals:
                if tags_match_all:
                    # Every tag must be present → AND of per-tag EXISTS.
                    for t in _tag_vals:
                        where.append(
                            "(CASE WHEN json_valid(tags) THEN EXISTS ("
                            "SELECT 1 FROM json_each(tags) "
                            "WHERE LOWER(json_each.value) = LOWER(?)) ELSE 0 END)")
                        params.append(t)
                else:
                    # Any tag present → OR across tags; a tag matches either the
                    # raw JSON string or one array element.
                    or_parts = []
                    for t in _tag_vals:
                        or_parts.append(
                            "(LOWER(tags) LIKE LOWER(?) OR "
                            "(CASE WHEN json_valid(tags) THEN EXISTS ("
                            "SELECT 1 FROM json_each(tags) "
                            "WHERE LOWER(json_each.value) LIKE LOWER(?)) ELSE 0 END))")
                        pat = f"%{t}%"
                        params.extend([pat, pat])
                    where.append(f"({' OR '.join(or_parts)})")
        _TAG_FETCH_MULTIPLIER = 2
        # Exact SQL pushdown means no starvation; the small multiplier only
        # absorbs rows whose JSON string escapes a LIKE (rare). Keep a floor so
        # limit=1 still gets a usable window.
        fetch_limit = (max(limit, 1) * _TAG_FETCH_MULTIPLIER
                       if (tags and has_tags_col) else max(limit, 1))
        rows = self._conn.execute(
            f"SELECT * FROM {table} WHERE {' AND '.join(where)} "
            f"ORDER BY {captured_col} DESC LIMIT ?",
            params + [fetch_limit],
        ).fetchall()
        from core.provenance import tags_match
        results = []
        for r in rows:
            rec = {k: (_safe_json_loads(r[k], []) if k in ("tags",) else r[k])
                   for k in r.keys()}
            if not tags_match(rec.get("tags"), tags, tags_match_all):
                continue
            envelope = rec.get("metadata")
            try:
                import json as _json
                envelope = _json.loads(envelope) if isinstance(envelope, str) else envelope
                envelope = (envelope or {}).get("envelope")
            except Exception:
                envelope = None
            results.append({
                "memory_type": type_name,
                "id": rec.get(id_col, ""),
                "content": str(rec.get(content_col, "") or "")[:400],
                "tags": rec.get("tags") or [],
                "project": rec.get("project", ""),
                "origin_platform": rec.get(transport_col, "") or rec.get("origin_platform", ""),
                "origin_client": rec.get("origin_client", ""),
                "created_at": rec.get(captured_col, ""),
                "envelope": envelope,
            })
            if len(results) >= limit:
                break
        return results

    @_require_conn
    def query_memory(self, memory_type: str = "all",
                     user_id: str = "", profile: str = "default",
                     project: str = None, tags: List = None,
                     tags_match_all: bool = False,
                     origin_platform: str = None, origin_client: str = None,
                     date_from: str = None, date_to: str = None,
                     limit: int = 20) -> List[Dict]:
        """Structured provenance query across memory tables (v1.2.14).

        Unlike search/retrieve this applies NO relevance scoring — it answers
        "which memories match these exact source predicates", e.g. one day's
        memories from one client in one project. Results are merged across the
        selected tables and ordered by captured time (newest first). Every
        filter is a bound parameter.
        """
        if memory_type == "all":
            types = list(self.QUERY_TABLES.keys())
        else:
            types = [t.strip() for t in memory_type.split(",") if t.strip()]
            unknown = [t for t in types if t not in self.QUERY_TABLES]
            if unknown:
                raise ValueError(f"Unknown memory_type: {unknown} "
                                 f"(expected one of {list(self.QUERY_TABLES)} or 'all')")
        per_table = max(1, int(limit))
        merged: List[Dict] = []
        with self._lock:
            for t in types:
                table, captured_col, content_col, id_col = self.QUERY_TABLES[t]
                try:
                    merged.extend(self._query_rows(
                        t, table, captured_col, content_col, id_col,
                        user_id or "", profile, project,
                        tags, tags_match_all,
                        origin_platform, origin_client,
                        date_from, date_to, per_table))
                except sqlite3.OperationalError:
                    # A table without the origin columns (pre-migration) is
                    # skipped rather than failing the whole query.
                    continue
        merged.sort(key=lambda r: _ts_sort_key(r.get("created_at", "")), reverse=True)
        return merged[:limit]

    # ── Delete operations ──────────────────────────────────

    MEMORY_TABLES = {
        "user": "user_memory",
        "task": "task_memory",
        "experience": "experience_memory",
        "context": "context_memory",
        "knowledge": "knowledge_memory",
        "paper": "research_papers",
        "note": "research_notes",
        "reflection": "reflections",
        "transcript": "session_transcripts",
    }

    @staticmethod
    def _chunked(seq, size=400):
        for i in range(0, len(seq), size):
            yield seq[i:i + size]

    def _delete_memory_states(self, memory_type: str, ids) -> int:
        """Remove lifecycle rows for the given memory ids (audit P2-2).

        memory_states has no user/profile column, so it must be cleaned by the
        ids actually being deleted. Deletion is best-effort: a missing table or
        odd id must never abort the caller's delete.
        """
        ids = [i for i in ids if i]
        if not ids:
            return 0
        total = 0
        try:
            for chunk in self._chunked(ids):
                ph = ",".join("?" for _ in chunk)
                cur = self._conn.execute(
                    f"DELETE FROM memory_states WHERE memory_type=? AND memory_id IN ({ph})",
                    (memory_type, *chunk),
                )
                total += cur.rowcount
        except sqlite3.OperationalError:
            pass
        return total

    def _delete_evolution_edges(self, knowledge_ids) -> int:
        """Remove knowledge_evolution edges touching the given knowledge ids.

        knowledge_evolution has no user/profile column, so it is cleaned by the
        knowledge ids being removed (audit P2-2).
        """
        ids = [i for i in knowledge_ids if i]
        if not ids:
            return 0
        total = 0
        try:
            for chunk in self._chunked(ids):
                ph = ",".join("?" for _ in chunk)
                cur = self._conn.execute(
                    f"DELETE FROM knowledge_evolution WHERE source_id IN ({ph}) "
                    f"OR target_id IN ({ph})",
                    (*chunk, *chunk),
                )
                total += cur.rowcount
        except sqlite3.OperationalError:
            pass
        return total

    def _delete_context_archive(self, session_ids) -> int:
        """Remove evicted context messages archived for the given sessions.

        context_archive is keyed by session_id and indexed on it; deleting the
        archived messages whenever the source context rows expire (or are
        deleted) keeps the archive from accumulating ghost sessions (P1-4).
        Best-effort like its peers.
        """
        ids = [i for i in session_ids if i]
        if not ids:
            return 0
        total = 0
        try:
            for chunk in self._chunked(ids):
                ph = ",".join("?" for _ in chunk)
                cur = self._conn.execute(
                    f"DELETE FROM context_archive WHERE session_id IN ({ph})",
                    chunk,
                )
                total += cur.rowcount
        except sqlite3.OperationalError:
            pass
        return total

    @with_retry_on_busy()
    @_require_conn
    def delete_memory(self, memory_type: str, memory_id: str) -> bool:
        """Delete a single memory record by type and ID."""
        table = self.MEMORY_TABLES.get(memory_type)
        if not table:
            raise ValueError(f"Unknown memory type: {memory_type}")
        id_col = "id"
        if memory_type == "user":
            # user_memory's key is (user_id, profile) — there is NO "id" column.
            # Routing user deletes through `id` would raise
            # "no such column: id". Match all profiles for the user; callers
            # that need a single profile should use delete_user_memories(profile=).
            id_col = "user_id"
        elif memory_type == "context":
            id_col = "session_id"
        elif memory_type == "transcript":
            id_col = "session_id"
        # P1-7 (v1.3.0 audit): row delete + cascade were committed together
        # only by luck (two statements, one commit). One transaction makes the
        # lifecycle/evolution cascade inseparable from the row it describes.
        with self.transaction():
            cursor = self._conn.execute(
                f"DELETE FROM {table} WHERE {id_col}=?", (memory_id,)
            )
            deleted = cursor.rowcount > 0
            # Cascade to auxiliary tables that key off the deleted id.
            self._delete_memory_states(memory_type, [memory_id])
            if memory_type == "knowledge":
                self._delete_evolution_edges([memory_id])
            return deleted

    @with_retry_on_busy()
    @_require_conn
    def delete_task(self, user_id: str, task_id: str) -> bool:
        """Delete a task by (user_id, task_id), reconstructing the stable key.

        B5/B6 closure: callers that know the pair no longer need to reproduce
        the (delimiter-ambiguous) composite id — this resolves the key the same
        way save_task/create_task do, so the row is always addressable.
        """
        with self._lock:
            cursor = self._conn.execute(
                "DELETE FROM task_memory WHERE id=?",
                (stable_memory_key(user_id, task_id),),
            )
            self._maybe_commit()
            return cursor.rowcount > 0

    @with_retry_on_busy()
    @_require_conn
    def delete_user_memories(self, user_id: str, profile: str = None) -> Dict[str, int]:
        """Delete all memory records for a user. Returns counts per table.

        Profile isolation (audit P1-3): only `reflections` lacks a profile
        column. `session_transcripts` DOES have one, so a profile-scoped delete
        must not fall through to an unrestricted user-wide delete for it.

        Cascade (audit P2-2): auxiliary tables without a user/profile column
        (`memory_states`, `knowledge_evolution`) are cleaned by the ids of the
        rows actually being removed; `hit_history` and `reflection_daily_count`
        are removed by user_id.
        """
        results = {}
        # P1-3 (v1.2.16 audit): `reflections` is the only memory table without
        # a profile column, so a profile-scoped delete previously fell through
        # to an UNRESTRICTED user-wide delete — deleting every profile's
        # reflections for a user at once. A profile-scoped delete now skips
        # reflections (the table is inherently user-scoped); only an explicit
        # user-wide delete (profile=None) touches them. This matches the
        # per-profile isolation contract of every other table and of
        # delete_memory, and is deliberately conservative: it never silently
        # drops more than the caller asked for.
        _NO_PROFILE_TABLES = {"reflections"}

        def _ids(table: str, id_col: str = "id"):
            """Collect ids in the same scope as the upcoming DELETE."""
            sql = f"SELECT {id_col} FROM {table} WHERE user_id=?"
            params: tuple = (user_id,)
            if profile and table not in _NO_PROFILE_TABLES:
                sql += " AND profile=?"
                params = (user_id, profile)
            return tuple(r[0] for r in self._conn.execute(sql, params).fetchall())

        # P1-7 (v1.3.0 audit): same atomicity defect as delete_expired — the
        # nine table deletes and their cascades committed piecemeal, so a
        # mid-way failure left a user's data half-erased. One transaction now.
        with self.transaction():
            # 1. Collect ids to cascade before deleting anything.
            knowledge_ids = _ids("knowledge_memory")
            state_ids = {
                "user": (user_id,),
                "task": _ids("task_memory"),
                "experience": _ids("experience_memory"),
                "context": _ids("context_memory", id_col="session_id"),
                "knowledge": knowledge_ids,
                "paper": _ids("research_papers"),
            }

            # 2. Delete main tables.
            for key, table in self.MEMORY_TABLES.items():
                if profile and table in _NO_PROFILE_TABLES:
                    # P1-3: table has no profile column — skipping prevents an
                    # unrestricted user-wide delete of every profile's rows.
                    results[key] = 0
                    continue
                if profile and table not in _NO_PROFILE_TABLES:
                    cursor = self._conn.execute(
                        f"DELETE FROM {table} WHERE user_id=? AND profile=?",
                        (user_id, profile),
                    )
                else:
                    cursor = self._conn.execute(
                        f"DELETE FROM {table} WHERE user_id=?", (user_id,)
                    )
                results[key] = cursor.rowcount

            # 3. Cascade to auxiliary tables.
            removed_states = 0
            for mtype, ids in state_ids.items():
                removed_states += self._delete_memory_states(mtype, ids)
            results["memory_states"] = removed_states
            results["knowledge_evolution"] = self._delete_evolution_edges(knowledge_ids)
            # P2-4 (v1.2.17 review): the context rows are gone but their
            # evicted-message archive was left behind (a ghost session the user
            # believes they erased). Cascade it, mirroring delete_expired.
            ctx_ids = state_ids.get("context", [])
            if ctx_ids:
                results["context_archive"] = self._delete_context_archive(ctx_ids)
            try:
                cur = self._conn.execute(
                    "DELETE FROM hit_history WHERE user_id=?", (user_id,))
                results["hit_history"] = cur.rowcount
            except sqlite3.OperationalError:
                results["hit_history"] = 0
            try:
                cur = self._conn.execute(
                    "DELETE FROM reflection_daily_count WHERE user_id=?", (user_id,))
                results["reflection_daily_count"] = cur.rowcount
            except sqlite3.OperationalError:
                results["reflection_daily_count"] = 0

            # transaction() commits on clean exit / rolls back on error.
        return results

    @_require_conn
    def delete_expired(self, ttl_config: Dict[str, int]) -> Dict[str, int]:
        """Delete records older than TTL per type. Returns counts per table.

        Uses last_access_at if available, falls back to updated_at/created_at
        for legacy records created before the last_access_at field was added.
        """
        # Fallback timestamp columns per table (used when last_access_at is
        # absent or empty). Every table in MEMORY_TABLES must have an entry so
        # the delete never references a non-existent column.
        _FALLBACK_TS = {
            "user_memory": "last_updated",
            "task_memory": "updated_at",
            "context_memory": "updated_at",
            "knowledge_memory": "updated_at",
            "research_papers": "created_at",
            "experience_memory": "created_at",
            "research_notes": "updated_at",
            "reflections": "created_at",
            "session_transcripts": "updated_at",
        }
        results = {}
        # P1-4 (v1.2.16 audit): track which rows each delete actually removed so
        # auxiliary tables (memory_states / knowledge_evolution, keyed by memory
        # id with no user/profile column) can be cascaded here just as
        # delete_memory() does. Previously delete_expired() only dropped the
        # main rows, leaving orphan lifecycle rows and phantom state counts.
        deleted_by_type: Dict[str, List[str]] = {}
        id_col_for = {
            "user_memory": "user_id",
            "task_memory": "id",
            "context_memory": "session_id",
            "knowledge_memory": "id",
            "research_papers": "id",
            "experience_memory": "id",
            "research_notes": "id",
            "reflections": "id",
            "session_transcripts": "session_id",
        }
        # P1-7 (v1.3.0 audit): the main-row deletes plus the lifecycle /
        # evolution / archive cascades below were committed piecemeal, so a
        # failure halfway (a locked table, a malformed id, a crashed process)
        # left the user with a partially swept database and lifecycle counters
        # that no longer matched. The whole sweep is one transaction now:
        # either every expired row and its cascade lands, or nothing does.
        # `transaction()` is re-entrant per thread, so an outer batch still
        # owns the commit; here it is the outermost.
        with self.transaction():
            for key, days in ttl_config.items():
                if days <= 0:
                    continue
                table = self.MEMORY_TABLES.get(key)
                if not table:
                    continue
                # Discover actual columns present: some tables only have a
                # fallback timestamp column (no last_access_at), so we cannot
                # write a fixed CASE expression.
                cols = {r["name"] for r in self._conn.execute(
                    f"PRAGMA table_info({table})").fetchall()}
                fallback = _FALLBACK_TS.get(table, "")
                has_ts = fallback in cols
                # P1-5 (v1.2.16 audit): compare via julianday() instead of a raw
                # string '<' against datetime('now',...). The string compare on
                # ISO-8601 timestamps ("2026-07-01T08:16:26...", written by older
                # versions) is always GREATER than the space-separated SQLite
                # format ("2026-08-17 12:37:02") because 'T'(0x54) > ' '(0x20),
                # so TTL deletion never fired for ISO rows (verified against the
                # real reflections/knowledge_memory data). julianday() parses
                # both formats as instants and compares as real numbers.
                #
                # P1-6 (v1.2.17 review): julianday() returns NULL for a value it
                # cannot parse (empty string, "not-a-date", truncated garbage),
                # and `NULL < x` is NULL — never true — so such rows were never
                # deleted, leaking forever. Treat an unparseable timestamp as
                # expired: `_expired(expr)` is true when the value is missing OR
                # dates before the cutoff.
                def _cutoff_expr() -> str:   # now - N days as a julian day
                    # P1-6 (v1.2.17 review): the numbered placeholder ?1 lets a
                    # single bound "-N days" serve every branch of the CASE
                    # below — plain `?` would require one binding per occurrence,
                    # and the two _expired() calls would raise
                    # ProgrammingError("Incorrect number of bindings").
                    return "julianday(datetime('now', ?1))"

                def _expired(expr: str) -> str:
                    # P1-7 (v1.3.0 audit): an unparseable timestamp used to
                    # count as expired, i.e. one malformed value (legacy
                    # garbage, a truncated ISO string, a hand-edited row) meant
                    # the row was HARD DELETED on the next TTL sweep — silent,
                    # unrecoverable data loss caused by a parse failure. Now
                    # only a timestamp that parses AND dates before the cutoff
                    # is expired; unparseable rows are kept and reported.
                    j = f"julianday({expr})"
                    return f"({j} IS NOT NULL AND {j} < {_cutoff_expr()})"

                if "last_access_at" in cols and has_ts:
                    where_sql = (
                        f"(CASE WHEN last_access_at = '' THEN "
                        f"{_expired(fallback)} "
                        f"ELSE {_expired('last_access_at')} END)")
                elif "last_access_at" in cols:
                    # A blank last_access_at with no fallback column: treat the
                    # row as expired rather than keeping it forever.
                    where_sql = f"(last_access_at = '' OR {_expired('last_access_at')})"
                elif has_ts:
                    where_sql = _expired(fallback)
                else:
                    logger.warning(
                        "delete_expired: table %s has no last_access_at or "
                        "fallback timestamp column; skipping", table)
                    results[key] = 0
                    continue
                # P1-4: collect the ids about to be removed so their lifecycle
                # rows can be cascaded; id_col_for has no key for tables lacking
                # a usable id column — fall back to no id collection there.
                id_col = id_col_for.get(table)
                expired_ids = []
                if id_col:
                    try:
                        rows = self._conn.execute(
                            f"SELECT {id_col} FROM {table} WHERE {where_sql}",
                            (f"-{days} days",),
                        ).fetchall()
                        expired_ids = [r[0] for r in rows]
                    except sqlite3.OperationalError:
                        expired_ids = []
                cursor = self._conn.execute(
                    f"DELETE FROM {table} WHERE {where_sql}",
                    (f"-{days} days",),
                )
                results[key] = cursor.rowcount
                if id_col and expired_ids:
                    deleted_by_type[table] = expired_ids

            # P1-4: cascade lifecycle rows for every table we actually removed
            # from. knowledge_evolution touches knowledge ids; memory_states
            # keys by (memory_type, memory_id); context_archive keys by
            # session_id (cleaned for expired context rows).
            evolution_ids = deleted_by_type.get("knowledge_memory", [])
            for table, ids in deleted_by_type.items():
                mem_type = next(
                    (k for k, t in self.MEMORY_TABLES.items() if t == table), None)
                if mem_type:
                    self._delete_memory_states(mem_type, ids)
                if table == "context_memory":
                    # P1-3 (v1.2.17 review): context_archive holds EVICTED
                    # messages for a session; the expired ids are context_memory
                    # rows. Deleting the archive whenever ANY row of a session
                    # expired wiped the archive of sessions that still have live
                    # rows (multiple context rows share one session_id). Only
                    # purge the archive for sessions with NO remaining
                    # context_memory row — i.e. fully gone.
                    live = set()
                    try:
                        for chunk in self._chunked(ids):
                            ph = ",".join("?" for _ in chunk)
                            live.update(
                                r[0] for r in self._conn.execute(
                                    f"SELECT DISTINCT session_id FROM context_memory "
                                    f"WHERE session_id IN ({ph})", chunk).fetchall())
                    except sqlite3.OperationalError:
                        live = set(ids)   # err conservative: keep the archive
                    gone = [i for i in ids if i not in live]
                    if gone:
                        self._delete_context_archive(gone)
            if evolution_ids:
                self._delete_evolution_edges(evolution_ids)

            # transaction() commits on clean exit / rolls back on error; the
            # former explicit _maybe_commit() here is what made the sweep
            # non-atomic.
        return results

    def close(self):
        if self._conn:
            lock_held = False
            try:
                if self._lock:
                    acquired = self._lock.acquire(timeout=10)
                    if not acquired:
                        logger.warning("close: lock acquire timed out, forcing close without checkpoint")
                    else:
                        lock_held = True
                if lock_held:
                    self._conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                    self._conn.execute("PRAGMA optimize")
            except Exception:
                pass
            finally:
                if lock_held:
                    try:
                        self._lock.release()
                    except RuntimeError:
                        pass
                self._conn.close()
                self._conn = None
                self._lock = None

    # ── Schema diagnostics ──────────────────────────────────────

    @_require_conn
    def get_schema_version(self) -> int:
        """Return the applied schema version from PRAGMA user_version."""
        # P1-7 (v1.3.0 audit): read under the lock like every other access to
        # the shared connection.
        with self._lock:
            row = self._conn.execute("PRAGMA user_version").fetchone()
        return int(row[0]) if row else 0

    @_require_conn
    def get_table_names(self) -> List[str]:
        """Return product tables, excluding SQLite internals and FTS shadows."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT name FROM sqlite_master "
                "WHERE type='table' AND name NOT LIKE 'sqlite_%' "
                "AND name NOT LIKE '%_fts%' ORDER BY name"
            ).fetchall()
        return [str(row[0]) for row in rows]

    def check_migration_status(self) -> Dict[str, Any]:
        """Diagnostics: check migration status for debugging and reports"""
        if not self._conn:
            return {"schema_version": None, "tables": {}, "error": "not connected"}
        # P1-7 (v1.3.0 audit): this runs several statements across multiple
        # tables; without the lock a concurrent writer could interleave and the
        # report would mix rows from different batches.
        with self._lock:
            return self._check_migration_status_locked()

    def _check_migration_status_locked(self) -> Dict[str, Any]:
        current_version = self._conn.execute(
            "PRAGMA user_version"
        ).fetchone()[0]
        result = {
            "schema_version": current_version,
            "latest_version": LATEST_SCHEMA_VERSION,
            "tables": {},
        }
        for table in _PROFILE_TABLES:
            cursor = self._conn.execute(f"PRAGMA table_info({table})")
            columns = [row[1] for row in cursor.fetchall()]
            has_profile = "profile" in columns
            if has_profile:
                cursor = self._conn.execute(
                    f"SELECT COUNT(*) as total, "
                    f"SUM(CASE WHEN profile='default' THEN 1 ELSE 0 END) as default_count, "
                    f"COUNT(DISTINCT profile) as profile_count "
                    f"FROM {table}"
                )
                row = cursor.fetchone()
                result["tables"][table] = {
                    "has_profile": True,
                    "total_rows": row[0],
                    "default_rows": row[1] if row[1] is not None else 0,
                    "distinct_profiles": row[2],
                }
            else:
                result["tables"][table] = {"has_profile": False}
        return result

    # ── Memory state lifecycle ───────────────────────────

    @with_retry_on_busy()
    @_require_conn
    def save_memory_state(self, memory_type: str, memory_id: str, state: str,
                          reason: str = "", source: str = "system"):
        """Record a memory state transition (upsert on duplicate key)."""
        with self._lock:
            prev = self._conn.execute(
                "SELECT state FROM memory_states WHERE memory_type=? AND memory_id=? "
                "ORDER BY state_changed_at DESC LIMIT 1",
                (memory_type, memory_id)
            ).fetchone()
            previous = prev["state"] if prev else ""
            self._conn.execute(
                "INSERT INTO memory_states (memory_type, memory_id, state, reason, previous_state, source) "
                "VALUES (?,?,?,?,?,?) "
                "ON CONFLICT(memory_type, memory_id) DO UPDATE SET "
                "state=excluded.state, reason=excluded.reason, "
                "previous_state=memory_states.state, state_changed_at=datetime('now')",
                (memory_type, memory_id, state, reason, previous, source)
            )
            self._maybe_commit()

    @with_retry_on_busy()
    @_require_conn
    def get_memory_state(self, memory_type: str, memory_id: str) -> str:
        """Return the current state of a memory record, defaulting to 'active'.

        UNIQUE(memory_type, memory_id) guarantees at most one row,
        so no ORDER BY/LIMIT is needed.
        """
        with self._lock:
            row = self._conn.execute(
                "SELECT state FROM memory_states WHERE memory_type=? AND memory_id=?",
                (memory_type, memory_id)
            ).fetchone()
        return row["state"] if row else "active"

    @_require_conn
    def get_memory_stats(self) -> Dict[str, Any]:
        """Aggregate memory counts by type and state for the health report."""
        stats = {}
        # P1-7 (v1.3.0 audit): nine statements over six tables — hold the lock
        # for the whole aggregate so the report is a consistent snapshot.
        with self._lock:
            for mem_type in ("knowledge", "experience", "task", "context", "user", "paper"):
                row = self._conn.execute(
                    "SELECT state, COUNT(*) as cnt FROM memory_states "
                    "WHERE memory_type=? "
                    "GROUP BY state ORDER BY cnt DESC",
                    (mem_type,)
                ).fetchall()
                stats[mem_type] = {r["state"]: r["cnt"] for r in row}
                stats[mem_type].setdefault("active", 0)
                stats[mem_type].setdefault("stale", 0)
                stats[mem_type].setdefault("archived", 0)
            # 7-day growth: count records created in the last 7 days (from original tables, not state changes)
            growth_queries = {
                "knowledge": "SELECT COUNT(*) AS cnt FROM knowledge_memory WHERE julianday(created_at) >= julianday(datetime('now', '-7 days'))",
                "experience": "SELECT COUNT(*) AS cnt FROM experience_memory WHERE julianday(created_at) >= julianday(datetime('now', '-7 days'))",
                "task": "SELECT COUNT(*) AS cnt FROM task_memory WHERE julianday(created_at) >= julianday(datetime('now', '-7 days'))",
            }
            for mem_type, sql in growth_queries.items():
                row = self._conn.execute(sql).fetchone()
                stats[f"{mem_type}_7d_growth"] = row["cnt"] if row else 0
        return stats

    # ── Knowledge evolution (P2-1) ──────────────────────────

    @with_retry_on_busy()
    @_require_conn
    def save_evolution(self, source_id: str, target_id: str, relation_type: str,
                       confidence: float = 0.5, reason: str = "",
                       detection_method: str = "jaccard",
                       origin_agent: str = "", origin_session_id: str = "",
                       origin_turn: int = 0):
        """Record a knowledge evolution relationship.

        origin_agent / origin_session_id / origin_turn populate the provenance
        columns (migration v9) so evolution records can be traced back to the
        agent/session/turn that produced them. Default empty/0 keeps backward
        compatibility for callers that don't track provenance.
        """
        with self._lock:
            self._conn.execute(
                "INSERT INTO knowledge_evolution (source_id, target_id, relation_type, "
                "confidence, reason, detection_method, origin_agent, origin_session_id, origin_turn) "
                "VALUES (?,?,?,?,?,?,?,?,?)",
                (source_id, target_id, relation_type, confidence, reason,
                 detection_method, origin_agent, origin_session_id, origin_turn)
            )
            self._maybe_commit()

    @_require_conn
    def get_evolution_chain(self, knowledge_id: str, limit: int = 10) -> List[Dict]:
        """Return evolution chain for a knowledge entry (both as source and target)."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM knowledge_evolution WHERE source_id=? OR target_id=? "
                "ORDER BY created_at DESC LIMIT ?",
                (knowledge_id, knowledge_id, limit)
            ).fetchall()
        return [dict(r) for r in rows]

    @_require_conn
    def count_evolution_for(self, knowledge_id: str) -> int:
        """Count evolution records touching a knowledge entry (source or target).

        H-3 fix: wraps the raw query memory_agent._get_flags used to run against
        the private `_conn` so DB access stays inside SqliteStore's locking /
        decorator discipline.
        """
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) as cnt FROM knowledge_evolution "
                "WHERE source_id=? OR target_id=?",
                (knowledge_id, knowledge_id)
            ).fetchone()
            return int(row["cnt"]) if row else 0

    @_require_conn
    def count_reflections(self) -> int:
        """Count persisted reflection records.

        H-3 fix: wraps the raw query compute_autoreflection_score used to run
        against the private `_conn` so DB access stays behind the store API.
        """
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) as cnt FROM reflections"
            ).fetchone()
            return int(row["cnt"]) if row else 0

    @_require_conn
    def get_latest_reflection(self, user_id: str) -> Optional[Dict]:
        """Return the most recent reflection for a user, or None.

        V8-3/V8-9 fix: gives memory._query_archive_data a public store-API
        path to the latest reflection instead of raw _conn SQL, and scopes the
        lookup to the user so archives never leak another user's reflection.
        """
        with self._lock:
            row = self._conn.execute(
                "SELECT confidence, key_insights, new_knowledge FROM reflections "
                "WHERE user_id=? ORDER BY created_at DESC LIMIT 1",
                (user_id,),
            ).fetchone()
            if not row:
                return None
            return {
                "confidence": row["confidence"],
                "key_insights": row["key_insights"] or "",
                "new_knowledge": row["new_knowledge"] or "",
            }

class _TransactionContext:
    """Internal transaction context manager.

    Wraps BEGIN IMMEDIATE so a batch of saves is atomic. When batch-active,
    save_* methods defer their auto-commit so a later failure rolls back all
    earlier writes (fixes loss of atomicity from per-save commits).

    Re-entrant per thread: a nested ``with store.transaction()`` joins the
    outer batch instead of issuing a second BEGIN (which SQLite rejects), and
    only the outermost exit commits/rolls back and releases the lock.
    """

    def __init__(self, conn, lock, batch_setter=None, depth_state=None,
                 batch_getter=None):
        self.conn = conn
        self.lock = lock
        self._set_batch = batch_setter  # callable(True/False) or None
        self._depth_state = depth_state
        self._batch_getter = batch_getter
        self._nested = False

    def __enter__(self):
        if self._batch_getter is not None and self._batch_getter():
            # Already inside a transaction on this thread: join it. The outer
            # context owns COMMIT/ROLLBACK and the lock (RLock is re-entrant,
            # but we intentionally do not acquire a second time).
            self._nested = True
            return self
        self.lock.acquire()
        try:
            # Python's sqlite3 legacy isolation mode opens an implicit
            # transaction before the first DML statement and keeps it open
            # until commit(). A caller that ran a bare `_conn.execute(...)` —
            # a diagnostic migration, a legacy helper, a test fixture — leaves
            # one pending, and BEGIN IMMEDIATE below then fails with "cannot
            # start a transaction within a transaction", aborting the whole
            # batch. Flush the pending unit of work first: those rows were
            # committed by the trailing _maybe_commit() in the old code path
            # anyway, so the outcome is unchanged while the failure becomes
            # impossible and the stray write is visible in the log. The lock is
            # held here, so no other thread can have a live transaction.
            if self.conn.in_transaction:
                logger.warning(
                    "transaction(): committing a statement left open by the "
                    "caller before BEGIN"
                )
                self.conn.commit()
            self.conn.execute("BEGIN IMMEDIATE TRANSACTION")
        except Exception:
            # If BEGIN fails (e.g. a transaction is already open) the caller's
            # `with` body never runs and __exit__ is not invoked, so the lock
            # acquired above must be released here or it leaks forever.
            self.lock.release()
            raise
        if self._set_batch:
            self._set_batch(True)
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        if self._nested:
            return False
        try:
            if self._set_batch:
                self._set_batch(False)
            if exc_type is None:
                self.conn.commit()
            else:
                self.conn.rollback()
        finally:
            self.lock.release()
        return False
