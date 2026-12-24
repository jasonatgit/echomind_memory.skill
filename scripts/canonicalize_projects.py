#!/usr/bin/env python3
"""Targeted project canonicalization migration (dry-run by default)."""

import argparse
import json
import os
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Tuple

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.config_manager import get_config_manager
from core.provenance import resolve_project_reference

PROJECT_TABLES = [
    "knowledge_memory",
    "experience_memory",
    "task_memory",
    "context_memory",
    "research_papers",
    "research_notes",
    "session_transcripts",
]

METADATA_TABLES = [
    "knowledge_memory",
    "experience_memory",
    "task_memory",
    "research_papers",
]

FTS_TABLES = [
    "knowledge_fts",
    "knowledge_fts_trigram",
    "experience_fts",
    "experience_fts_trigram",
    "task_fts",
    "task_fts_trigram",
    "research_fts",
    "research_fts_trigram",
    "notes_fts",
    "notes_fts_trigram",
    "transcripts_fts",
    "transcripts_fts_trigram",
]


def _open_db(path: str, readonly: bool = False) -> sqlite3.Connection:
    if readonly:
        resolved = Path(path).expanduser().resolve()
        conn = sqlite3.connect(f"file:{resolved}?mode=ro", uri=True, timeout=30)
    else:
        conn = sqlite3.connect(str(Path(path).expanduser()), timeout=30)
    conn.row_factory = sqlite3.Row
    return conn


def _table_exists(conn: sqlite3.Connection, table: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
        (table,),
    ).fetchone()
    return row is not None


def _table_columns(conn: sqlite3.Connection, table: str) -> List[str]:
    return [row[1] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()]


def _collect_mapping(conn: sqlite3.Connection, aliases: Dict[str, str],
                     tables: List[str]) -> Tuple[Dict[str, str], Dict[str, Any]]:
    mapping: Dict[str, str] = {}
    report: Dict[str, Any] = {}
    for table in tables:
        if not _table_exists(conn, table) or "project" not in _table_columns(conn, table):
            continue
        rows = conn.execute(
            f"SELECT project, COUNT(*) AS count FROM {table} "
            "WHERE project IS NOT NULL AND TRIM(project) != '' "
            "GROUP BY project ORDER BY project"
        ).fetchall()
        entries = []
        for row in rows:
            old = str(row["project"])
            canonical = resolve_project_reference(old, aliases=aliases, default="default")
            entries.append({
                "old": old,
                "canonical": canonical,
                "rows": int(row["count"]),
                "will_change": canonical != old,
            })
            if canonical != old:
                mapping[old] = canonical
        report[table] = entries
    return mapping, report


def _update_metadata_value(value: Any, canonical: str) -> Tuple[Any, bool]:
    if not isinstance(value, dict):
        return value, False
    changed = False
    if "project" in value and value.get("project") != canonical:
        value["project"] = canonical
        changed = True
    env = value.get("envelope")
    if isinstance(env, dict) and "project" in env and env.get("project") != canonical:
        env["project"] = canonical
        changed = True
    inner = value.get("metadata")
    if isinstance(inner, dict):
        if "project" in inner and inner.get("project") != canonical:
            inner["project"] = canonical
            changed = True
        inner_env = inner.get("envelope")
        if isinstance(inner_env, dict) and "project" in inner_env and inner_env.get("project") != canonical:
            inner_env["project"] = canonical
            changed = True
    return value, changed


def _metadata_changes(conn: sqlite3.Connection, mapping: Dict[str, str],
                      tables: List[str], apply: bool = False) -> Dict[str, int]:
    counts: Dict[str, int] = {}
    if not mapping:
        return counts
    placeholders = ",".join("?" for _ in mapping)
    old_values = list(mapping.keys())
    for table in tables:
        if not _table_exists(conn, table):
            continue
        cols = _table_columns(conn, table)
        if "metadata" not in cols or "project" not in cols:
            continue
        rows = conn.execute(
            f"SELECT rowid, project, metadata FROM {table} "
            f"WHERE project IN ({placeholders})", old_values
        ).fetchall()
        changed_count = 0
        for row in rows:
            raw = row["metadata"]
            if not raw:
                continue
            try:
                meta = json.loads(raw)
            except Exception:
                continue
            canonical = mapping.get(str(row["project"]), str(row["project"]))
            updated, changed = _update_metadata_value(meta, canonical)
            if not changed:
                continue
            changed_count += 1
            if apply:
                conn.execute(
                    f"UPDATE {table} SET metadata=? WHERE rowid=?",
                    (json.dumps(updated, ensure_ascii=False), row["rowid"]),
                )
        counts[table] = changed_count
    return counts


def _find_duplicates(conn: sqlite3.Connection, mapping: Dict[str, str]) -> Dict[str, List[Dict[str, Any]]]:
    out: Dict[str, List[Dict[str, Any]]] = {}
    specs = [
        ("knowledge_memory", "content"),
        ("experience_memory", "summary"),
    ]
    if not mapping:
        return out
    placeholders = ",".join("?" for _ in mapping)
    old_values = list(mapping.keys())
    for table, key_col in specs:
        if not _table_exists(conn, table):
            continue
        cols = _table_columns(conn, table)
        required = {"user_id", "profile", "project", key_col}
        if not required.issubset(cols):
            continue
        rows = conn.execute(
            f"SELECT user_id, profile, project, {key_col} AS key_value FROM {table} "
            f"WHERE project IN ({placeholders})", old_values
        ).fetchall()
        groups: Dict[Tuple[str, str, str, str], int] = {}
        for row in rows:
            target = mapping.get(str(row["project"]), str(row["project"]))
            key = (str(row["user_id"] or ""), str(row["profile"] or "default"),
                   target, str(row["key_value"] or ""))
            groups[key] = groups.get(key, 0) + 1
        duplicates = [
            {"user_id": k[0], "profile": k[1], "project": k[2],
             "content_preview": k[3][:160], "count": count}
            for k, count in groups.items() if count > 1
        ]
        if duplicates:
            out[table] = duplicates
    return out


def _backup_db(db_path: str, backup_dir: str) -> str:
    backup_path = Path(backup_dir).expanduser()
    backup_path.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    target = backup_path / f"projects-migration-{stamp}.db"
    src = sqlite3.connect(str(Path(db_path).expanduser()))
    dst = sqlite3.connect(str(target))
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()
    return str(target)


def _rebuild_fts(conn: sqlite3.Connection) -> List[str]:
    rebuilt = []
    for table in FTS_TABLES:
        if _table_exists(conn, table):
            conn.execute(f"INSERT INTO {table}({table}) VALUES('rebuild')")
            rebuilt.append(table)
    return rebuilt


def _resolve_db_path(explicit: str, config_path: str = None) -> str:
    if explicit:
        return os.path.expanduser(explicit)
    try:
        cfg = get_config_manager(config_path) if config_path else get_config_manager()
        configured = cfg.get_section("db").get("path")
        if configured:
            return os.path.expanduser(str(configured))
    except Exception:
        pass
    return os.path.expanduser("~/.echomind/memory.db")


def _load_aliases(config_path: str = None) -> Dict[str, str]:
    try:
        cfg = get_config_manager(config_path) if config_path else get_config_manager()
        return cfg.get_project_aliases()
    except Exception:
        return {}


def build_report(db_path: str, aliases: Dict[str, str],
                 apply: bool = False, backup_dir: str = None) -> Dict[str, Any]:
    backup = None
    if apply:
        backup = _backup_db(db_path, backup_dir or "~/.echomind/backups")
    conn = _open_db(db_path, readonly=not apply)
    try:
        mapping, tables = _collect_mapping(conn, aliases, PROJECT_TABLES)
        metadata_counts = _metadata_changes(conn, mapping, METADATA_TABLES, apply=False)
        duplicates = _find_duplicates(conn, mapping)
        changed = 0
        rebuilt = []
        if apply and mapping:
            conn.execute("BEGIN IMMEDIATE")
            try:
                _metadata_changes(conn, mapping, METADATA_TABLES, apply=True)
                for table in PROJECT_TABLES:
                    if not _table_exists(conn, table) or "project" not in _table_columns(conn, table):
                        continue
                    for old, canonical in mapping.items():
                        cur = conn.execute(
                            f"UPDATE {table} SET project=? WHERE project=?",
                            (canonical, old),
                        )
                        changed += int(cur.rowcount or 0)
                rebuilt = _rebuild_fts(conn)
                conn.commit()
            except Exception:
                conn.rollback()
                raise
        return {
            "db": str(Path(db_path).expanduser()),
            "mode": "apply" if apply else "dry-run",
            "aliases": len(aliases),
            "backup": backup,
            "mapping": mapping,
            "tables": tables,
            "metadata_updates": metadata_counts,
            "duplicates": duplicates,
            "rows_changed": changed,
            "fts_rebuilt": rebuilt,
        }
    finally:
        conn.close()


def main(argv: List[str] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Canonicalize project values using project_scope.aliases. Dry-run by default."
    )
    parser.add_argument("--db", default="", help="SQLite DB path (default: config db.path)")
    parser.add_argument("--config", default=None, help="Optional EchoMind config path")
    parser.add_argument("--apply", action="store_true", help="Apply changes (default: dry-run)")
    parser.add_argument("--backup-dir", default="~/.echomind/backups",
                        help="Backup directory for --apply")
    args = parser.parse_args(argv)

    db_path = _resolve_db_path(args.db, args.config)
    aliases = _load_aliases(args.config)
    report = build_report(db_path, aliases, apply=args.apply, backup_dir=args.backup_dir)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
