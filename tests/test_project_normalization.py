import importlib.util
import json
import sqlite3
from pathlib import Path

import pytest

from core.provenance import (
    normalize_project_path,
    parse_project_reference,
    project_display_name,
    resolve_project_reference,
)


def _load_migration_module():
    path = Path(__file__).resolve().parent.parent / "scripts" / "canonicalize_projects.py"
    spec = importlib.util.spec_from_file_location("canonicalize_projects", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_project_resolver_paths_aliases_and_display():
    assert normalize_project_path("/mnt/d/xxx/yyy/project-a/") == "/mnt/d/xxx/yyy/project-a"
    assert normalize_project_path(r"D:\xxx\yyy\project-a") == "D:/xxx/yyy/project-a"
    assert normalize_project_path("xxx/yyy/./project-a/") == "xxx/yyy/project-a"

    assert resolve_project_reference("", default="default") == "default"
    assert resolve_project_reference("project-a") == "project-a"
    assert resolve_project_reference("project-a(/mnt/d/xxx/yyy/project-a)") == "/mnt/d/xxx/yyy/project-a"
    assert resolve_project_reference("/mnt/e/xxx/yyy/project-a/") == "/mnt/e/xxx/yyy/project-a"
    assert resolve_project_reference("project-a(/mnt/d/a(b)/project-a)") == "/mnt/d/a(b)/project-a"

    aliases = {
        "project-a": "/mnt/d/xxx/yyy/project-a",
        "parent/project-a": "/mnt/d/xxx/yyy/project-a",
        r"D:\xxx\yyy\project-a": "/mnt/d/xxx/yyy/project-a",
    }
    assert resolve_project_reference("project-a", aliases=aliases) == "/mnt/d/xxx/yyy/project-a"
    assert resolve_project_reference("parent/project-a", aliases=aliases) == "/mnt/d/xxx/yyy/project-a"
    assert resolve_project_reference(r"D:\xxx\yyy\project-a", aliases=aliases) == "/mnt/d/xxx/yyy/project-a"
    assert resolve_project_reference("D:/xxx/yyy/project-a", aliases=aliases) == "/mnt/d/xxx/yyy/project-a"
    assert resolve_project_reference("legacy-name", aliases=aliases) == "legacy-name"

    long_path = "/mnt/d/" + "x" * 90 + "/project-a"
    assert resolve_project_reference(long_path) == long_path
    assert len(resolve_project_reference(long_path)) > 64

    assert parse_project_reference("project-a(/mnt/d/xxx/yyy/project-a)") == (
        "/mnt/d/xxx/yyy/project-a", "project-a")
    assert project_display_name("/mnt/d/xxx/yyy/project-a") == "project-a"
    assert project_display_name(
        "/mnt/d/xxx/yyy/project-a", aliases=aliases) == "project-a"
    assert project_display_name("project-a(/mnt/d/xxx/yyy/project-a)") == "project-a"


def test_entrypoints_use_project_resolver(monkeypatch):
    import adapters.hooks_api as hooks
    import adapters.mcp_common as mcp
    import adapters.http_api as http

    canonical = "/mnt/d/xxx/yyy/project-a"
    aliases = {"project-a": canonical, "parent/project-a": canonical}
    monkeypatch.setattr(hooks, "_project_aliases", lambda: aliases)
    assert hooks._resolve_project({"project": "project-a"}) == canonical
    assert hooks._resolve_project({"project": "project-a(/mnt/e/xxx/yyy/project-a)"}) == "/mnt/e/xxx/yyy/project-a"
    assert hooks._resolve_project({"cwd": "/mnt/e/xxx/yyy/project-a"}) == "/mnt/e/xxx/yyy/project-a"
    long_path = "/mnt/e/" + "y" * 90 + "/project-a"
    assert hooks._resolve_project({"project": long_path}) == long_path

    monkeypatch.setattr(mcp, "_project_aliases", lambda: aliases)
    assert mcp._resolve_project("project-a") == canonical
    assert mcp._resolve_project("/mnt/e/xxx/yyy/project-a") == "/mnt/e/xxx/yyy/project-a"

    captured = []

    def fake_post(path, body):
        captured.append(body)
        return {"results": []}

    monkeypatch.setattr(mcp, "_api_post", fake_post)
    mcp.handle_tool_call("echomind_query", {"user_id": "u"})
    assert captured[-1]["project"] is None
    mcp.handle_tool_call("echomind_query", {
        "user_id": "u", "project": "project-a(/mnt/e/xxx/yyy/project-a)"})
    assert captured[-1]["project"] == "/mnt/e/xxx/yyy/project-a"

    class FakeCfg:
        def get_project_aliases(self):
            return aliases

        def get_top_level(self, key, default=None):
            if key == "default_project":
                return "default"
            return default

        def get_section(self, section):
            return {}

    monkeypatch.setattr(http, "get_config_manager", lambda: FakeCfg())
    assert http._resolve_http_project("project-a") == canonical
    assert http._resolve_optional_http_project(None) is None
    assert http._resolve_optional_http_project("") is None
    assert http._resolve_optional_http_project("/mnt/e/xxx/yyy/project-a") == "/mnt/e/xxx/yyy/project-a"

    seen = {}

    def fake_query_memory(**kwargs):
        seen.clear()
        seen.update(kwargs)
        return []

    monkeypatch.setattr(http.memory_agent, "query_memory", fake_query_memory)
    http.api_query_memory(http.QueryRequest(user_id="u", project=None), auth=None)
    assert seen["project"] is None
    http.api_query_memory(http.QueryRequest(user_id="u", project="project-a"), auth=None)
    assert seen["project"] == canonical


def test_project_migration_dry_run_apply_and_idempotence(tmp_path):
    from core.storage.sqlite_store import SqliteStore

    db_path = tmp_path / "migration.db"
    canonical = "/mnt/d/xxx/yyy/project-a"
    old1 = "project-a"
    old2 = "parent/project-a"
    aliases = {old1: canonical, old2: canonical}

    store = SqliteStore(db_path=str(db_path))
    store.connect()
    store.ensure_tables()
    store.save_knowledge(
        "k1", "general", "alpha unique knowledge content",
        metadata={"project": old1, "envelope": {"schema": "envelope-v1", "project": old1}},
        user_id="u", project=old1, profile="default", session_id="s1")
    store.save_experience(
        "u", "coding", True, [], "experience summary alpha",
        experience_id="e1", project=old2, profile="default")
    store.save_task(
        "u", "t1", "migration task", "completed", [],
        project=old1, profile="default")
    store.save_context(
        "ctx1", "u", [{"role": "user", "content": "context alpha"}],
        project=old2, profile="default")
    store.save_research_paper(
        "p1", "paper alpha", [], 2026, "arXiv", "abstract",
        [], "general", "theory", [], 0.5,
        metadata={"project": old1, "envelope": {"project": old1}},
        project=old1, user_id="u", profile="default")
    store.save_research_note(
        "n1", "u", "topic", "note alpha", [], [], project=old2, profile="default")
    store.save_transcript(
        "tr1", "u", [{"role": "user", "content": "transcript alpha"}],
        project=old1, profile="default")
    store.close()

    mod = _load_migration_module()

    dry = mod.build_report(str(db_path), aliases, apply=False)
    assert dry["mode"] == "dry-run"
    assert dry["mapping"] == {old1: canonical, old2: canonical}
    assert dry["rows_changed"] == 0
    assert dry["backup"] is None
    assert dry["metadata_updates"]["knowledge_memory"] >= 1

    applied = mod.build_report(
        str(db_path), aliases, apply=True, backup_dir=str(tmp_path / "backups"))
    assert applied["mode"] == "apply"
    assert applied["backup"] and Path(applied["backup"]).exists()
    assert applied["rows_changed"] >= 7
    assert applied["mapping"] == {old1: canonical, old2: canonical}

    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    try:
        for table in mod.PROJECT_TABLES:
            values = {r["project"] for r in conn.execute(
                f"SELECT DISTINCT project FROM {table}").fetchall()}
            assert values == {canonical}, f"{table}: {values}"
        meta = json.loads(conn.execute(
            "SELECT metadata FROM knowledge_memory WHERE id='k1'").fetchone()[0])
        assert meta["project"] == canonical
        assert meta["envelope"]["project"] == canonical
    finally:
        conn.close()

    check = SqliteStore(db_path=str(db_path))
    check.connect()
    check.ensure_tables()
    hits = check.search_knowledge_fts(
        "alpha unique knowledge content", user_id="u",
        project=canonical, profile="default")
    assert [h["id"] for h in hits] == ["k1"]
    tr = check.search_transcripts(
        "transcript alpha", user_id="u", project=canonical, profile="default")
    assert [r["session_id"] for r in tr] == ["tr1"]
    check.close()

    second = mod.build_report(
        str(db_path), aliases, apply=True, backup_dir=str(tmp_path / "backups"))
    assert second["rows_changed"] == 0
    assert second["mapping"] == {}
