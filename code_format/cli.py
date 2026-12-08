import json
import sys
import os
from datetime import datetime, timezone

# Support both direct run and import from core
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from core.memory_agent import MainMemoryAgent
from core.chunking import chunk_text
from core.storage.rows import _safe_json_loads

ACTIONS = ("read", "write", "query", "reindex")
_EXPERIENCE_KEYS = ("location", "success", "summary")


def _usage():
    print("Usage: echomind-cli [read|write] <user_id> <project_id> [file_path]")
    print("       echomind-cli query <user_id> [project_id] [--tags a,b] [--tags-all]")
    print("                          [--origin-client c] [--origin-platform p] [--profile p]")
    print("                          [--type t] [--from YYYY-MM-DD] [--to YYYY-MM-DD] [--limit n]")
    print("       echomind-cli reindex [--rechunk] [--dry-run] [--limit n] [--chunk-chars n]")


def _read(agent, user_id, project_id):
    user_mem = agent.user_agent.get(user_id)
    exp_mem = agent.experience_agent.find_similar_tasks(
        task_context=f"code style: {user_mem.get('preferences', {}).get('code_style', 'standard')}",
        task_type="code_review",
        min_success_rate=0.6,
        user_id=user_id,
    )

    result = {
        "user_id": user_id,
        "project_id": project_id,
        "preferences": user_mem.get("preferences", {}),
        "experience": [
            {
                "action": "fix",
                "location": "unknown",
                "summary": m["summary"],
                "success": m["success"],
                "created_at": datetime.now(timezone.utc).isoformat(),
            }
            for m in exp_mem
        ],
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }
    print(json.dumps(result, indent=2, ensure_ascii=False))


def _write(agent, user_id):
    try:
        data = json.load(sys.stdin)
    except json.JSONDecodeError as e:
        print(f"error: invalid JSON on stdin: {e}", file=sys.stderr)
        sys.exit(1)
    if not isinstance(data, dict):
        print("error: stdin JSON must be an object with 'preferences'/'experience'",
              file=sys.stderr)
        sys.exit(1)
    if "preferences" in data:
        if not isinstance(data["preferences"], dict):
            print("error: 'preferences' must be an object", file=sys.stderr)
            sys.exit(1)
        # v1.2.20: pass the FLAT payload plus an explicit platform. Previously
        # the already-nested in-memory shape was handed to save_user() WITHOUT
        # a platform; that branch wrapped it again, writing
        # {"_default": {"_default": {...}}} so every preference became
        # invisible to _extract_platform_prefs afterwards.
        agent.user_agent.update(
            user_id, "preferences", data["preferences"],
            source="code_cli", platform="code_cli",
        )
        # Persist the updated user row: user_agent.update only mutates the
        # in-memory store, so without this the CLI write was lost on exit.
        _mem = agent.user_agent.store.get(agent.user_agent._key(user_id))
        agent.db.save_user(
            user_id,
            preferences=data["preferences"], platform="code_cli",
            habits=getattr(_mem, "habits", {}) if _mem else {},
            history=getattr(_mem, "history", []) if _mem else [],
        )
    if "experience" in data:
        if not isinstance(data["experience"], list):
            print("error: 'experience' must be a list", file=sys.stderr)
            sys.exit(1)
        for exp in data["experience"]:
            if not isinstance(exp, dict) or any(k not in exp for k in _EXPERIENCE_KEYS):
                missing = [k for k in _EXPERIENCE_KEYS
                           if not isinstance(exp, dict) or k not in exp]
                print(f"error: experience entry missing keys {missing}: {exp!r}",
                      file=sys.stderr)
                sys.exit(1)
            eid = agent.experience_agent.store_experience(
                user_id=user_id,
                task_id=f"code_{exp['location']}",
                task_type="code_review",
                success=exp["success"],
                steps=[exp["summary"]],
                summary=exp["summary"],
            )
            # Mirror to SQLite (the in-memory store alone is not persistence).
            agent.db.save_experience(
                user_id=user_id,
                task_type="code_review",
                success=exp["success"],
                steps=[exp["summary"]],
                summary=exp["summary"],
                experience_id=eid,
            )
    print(json.dumps({"status": "written"}))


def _reindex(agent, argv):
    """Optional one-time re-chunk of legacy long knowledge rows.

    Chunking applies to new writes automatically; this command is for existing
    rows. It is deliberately opt-in (not run at startup) so a large DB cannot
    block service boot.
    """
    do_rechunk = "--rechunk" in argv
    dry_run = "--dry-run" in argv
    # 0 means all eligible rows. The command is opt-in, and re-running it is
    # safe because rows already carrying parent_id/chunk metadata are skipped.
    limit = 0
    chunk_chars = getattr(agent, "_chunk_chars", 1500)
    try:
        for i, a in enumerate(argv):
            if a == "--limit" and i + 1 < len(argv):
                limit = max(0, int(argv[i + 1]))
            if a == "--chunk-chars" and i + 1 < len(argv):
                chunk_chars = max(256, int(argv[i + 1]))
    except (TypeError, ValueError):
        result = {"status": "failed", "rows": 0, "chunks": 0,
                  "failed": 0, "errors": [],
                  "hint": "--limit/--chunk-chars must be integers"}
        print(json.dumps(result))
        return result
    result = {"status": "noop", "rows": 0, "chunks": 0,
              "chunk_chars": chunk_chars, "limit": limit,
              "failed": 0, "errors": []}
    if not do_rechunk:
        result["hint"] = "pass --rechunk to split legacy long rows"
        print(json.dumps(result))
        return result
    db = agent.db

    def _chunk_plan(row):
        content = row.get("content") or ""
        if row.get("parent_id") not in (None, ""):
            return None
        if len(content) <= chunk_chars:
            return None
        chunks = chunk_text(content, max_len=chunk_chars)
        return chunks if len(chunks) > 1 else None

    sql = (
        "SELECT id FROM knowledge_memory "
        "WHERE (parent_id IS NULL OR parent_id = '') AND length(content) > ? "
        "ORDER BY updated_at DESC")
    params = [chunk_chars]
    if limit:
        sql += " LIMIT ?"
        params.append(limit)
    rows = db._conn.execute(sql, tuple(params)).fetchall()
    changed = chunks_total = failed = 0
    errors = []
    for r in rows:
        rid = r["id"]
        if dry_run:
            row = dict(db._conn.execute(
                "SELECT * FROM knowledge_memory WHERE id=?", (rid,)).fetchone() or {})
            chunks = _chunk_plan(row)
            if not chunks:
                continue
            changed += 1
            chunks_total += len(chunks)
            continue
        try:
            with db.transaction():
                fetched = db._conn.execute(
                    "SELECT * FROM knowledge_memory WHERE id=?", (rid,)).fetchone()
                if not fetched:
                    continue
                row = dict(fetched)
                chunks = _chunk_plan(row)
                if not chunks:
                    continue
                parent_id = row.get("id") or ""
                if not parent_id:
                    continue
                base_meta = _safe_json_loads(row.get("metadata"), {})
                if not isinstance(base_meta, dict):
                    base_meta = {}
                tags = _safe_json_loads(row.get("tags"), [])
                if not isinstance(tags, list):
                    tags = []
                prereq = _safe_json_loads(row.get("prerequisites"), [])
                if not isinstance(prereq, list):
                    prereq = []

                meta0 = dict(base_meta)
                meta0.update({"parent_id": parent_id, "chunk_index": 0,
                              "chunk_total": len(chunks)})
                # Drop stale child chunks from a previous partial reindex and
                # update the original row in place as c0 (preserving its
                # timestamps/counters).
                db._conn.execute(
                    "DELETE FROM knowledge_memory WHERE parent_id=? AND id<>?",
                    (parent_id, parent_id))
                db._conn.execute(
                    "UPDATE knowledge_memory SET content=?, metadata=?, "
                    "parent_id=?, chunk_index=0, chunk_total=? WHERE id=?",
                    (chunks[0], json.dumps(meta0, ensure_ascii=False),
                     parent_id, len(chunks), parent_id))

                trust = row.get("trust_score")
                if trust is None:
                    trust = 0.5
                for ci in range(1, len(chunks)):
                    cid = f"{parent_id}:c{ci}"
                    meta = dict(base_meta)
                    meta.update({"parent_id": parent_id, "chunk_index": ci,
                                 "chunk_total": len(chunks)})
                    db.save_knowledge(
                        knowledge_id=cid, domain=row.get("domain") or "general",
                        content=chunks[ci], metadata=meta,
                        trust_score=trust,
                        entry_type=row.get("entry_type") or "fact",
                        prerequisites=prereq,
                        output_template=row.get("output_template") or "",
                        user_id=row.get("user_id") or "default",
                        project=row.get("project") or "default",
                        session_id=row.get("session_id") or "",
                        session_title=row.get("session_title") or "",
                        tags=tags, profile=row.get("profile") or "default",
                        language=row.get("language") or "",
                        origin_platform=row.get("origin_platform") or "",
                        origin_client=row.get("origin_client") or "",
                        parent_id=parent_id, chunk_index=ci,
                        chunk_total=len(chunks))
                    # save_knowledge refreshes updated_at/last_access_at and
                    # increments access_count on conflict; restore the source
                    # row's temporal signal so a reindex does not make old
                    # knowledge look newly written/accessed.
                    db._conn.execute(
                        "UPDATE knowledge_memory SET created_at=?, updated_at=?, "
                        "last_access_at=?, last_verified_at=?, half_life_days=?, "
                        "access_count=0 WHERE id=?",
                        (row.get("created_at"), row.get("updated_at"),
                         row.get("last_access_at"), row.get("last_verified_at"),
                         row.get("half_life_days"), cid))
            changed += 1
            chunks_total += len(chunks)
        except Exception as exc:
            failed += 1
            if len(errors) < 10:
                errors.append({"id": rid, "error": str(exc)})

    if dry_run:
        status = "dry-run"
    elif failed == 0:
        status = "ok"
    elif changed:
        status = "partial"
    else:
        status = "failed"
    result.update(status=status, rows=changed,
                  chunks=chunks_total, failed=failed, errors=errors)
    print(json.dumps(result))
    return result


def _query(agent, argv):
    """Structured provenance query (v1.2.14): --project --tags --tags-all
    --origin-client --origin-platform --type --from --to --limit."""
    # Positional args stop at the first --option so unknown options are
    # rejected below instead of being consumed as the project id.
    positional = []
    idx = 0
    while idx < len(argv) and not argv[idx].startswith("--"):
        positional.append(argv[idx])
        idx += 1
    if not positional:
        print("error: query requires <user_id>", file=sys.stderr)
        sys.exit(1)
    opts = {"user_id": positional[0],
            "project": positional[1] if len(positional) > 1 else None,
            "memory_type": "all", "tags": None, "tags_match_all": False,
            "profile": "default",
            "origin_client": None, "origin_platform": None,
            "date_from": None, "date_to": None, "limit": 20}
    i = idx
    while i < len(argv):
        key = argv[i]
        if key == "--tags" and i + 1 < len(argv):
            opts["tags"] = [t for t in argv[i + 1].split(",") if t.strip()]
            i += 2
        elif key == "--tags-all":
            opts["tags_match_all"] = True
            i += 1
        elif key in ("--origin-client", "--origin-platform", "--type",
                     "--profile", "--from", "--to", "--limit") and i + 1 < len(argv):
            opts[{"--origin-client": "origin_client",
                  "--origin-platform": "origin_platform",
                  "--type": "memory_type",
                  "--profile": "profile",
                  "--from": "date_from",
                  "--to": "date_to",
                  "--limit": "limit"}[key]] = argv[i + 1]
            i += 2
        else:
            print(f"error: unknown option '{key}'", file=sys.stderr)
            sys.exit(1)
    results = agent.query_memory(
        memory_type=opts["memory_type"], user_id=opts["user_id"],
        profile=opts["profile"],
        project=opts["project"], tags=opts["tags"],
        tags_match_all=opts["tags_match_all"],
        origin_platform=opts["origin_platform"],
        origin_client=opts["origin_client"],
        date_from=opts["date_from"], date_to=opts["date_to"],
        limit=int(opts["limit"]),
    )
    from core.provenance import format_origin_line
    print(json.dumps({"count": len(results), "results": [
        {**r, "origin_line": format_origin_line(r.get("envelope"), r.get("created_at", ""))}
        for r in results
    ]}, indent=2, ensure_ascii=False, default=str))


def main():
    action = sys.argv[1]
    if action not in ACTIONS:
        print(f"error: unknown action '{action}' (expected one of {', '.join(ACTIONS)})",
              file=sys.stderr)
        _usage()
        sys.exit(1)

    # P2-2 fix (v1.2.14 review): query takes <user_id> plus options — it must
    # not be gated behind the read/write 3-argument requirement.
    if action == "reindex":
        agent = MainMemoryAgent()
        try:
            agent.enable_persistence()
            result = _reindex(agent, sys.argv[2:])
        finally:
            try:
                agent.disable_persistence()
            except Exception:
                pass
        if result.get("failed", 0) > 0:
            sys.exit(1)
        return

    if action == "query":
        if len(sys.argv) < 3:
            print("error: query requires <user_id>", file=sys.stderr)
            sys.exit(1)
        agent = MainMemoryAgent()
        try:
            agent.enable_persistence()
            _query(agent, sys.argv[2:])
        finally:
            try:
                agent.disable_persistence()
            except Exception:
                pass
        return

    if len(sys.argv) < 4:
        _usage()
        sys.exit(1)

    user_id = sys.argv[2]
    project_id = sys.argv[3]

    # P3.6: try/finally so an error mid-run still closes the DB connection
    # (the old form leaked the connection and skipped the WAL checkpoint).
    agent = MainMemoryAgent()
    try:
        agent.enable_persistence()
        if action == "read":
            _read(agent, user_id, project_id)
        else:
            _write(agent, user_id)
    finally:
        try:
            agent.disable_persistence()
        except Exception:
            pass


if __name__ == "__main__":
    main()
