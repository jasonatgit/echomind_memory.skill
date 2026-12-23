import pytest
import urllib.parse


def test_storage_list_read_search_scope_and_pagination(sqlite_store):
    store = sqlite_store
    store.save_transcript(
        "s1", "alice",
        [{"role": "user", "content": "first alpha detail"},
         {"role": "assistant", "content": "answer alpha one " + "x" * 80}],
        project="p1", profile="default")
    store.save_transcript(
        "s2", "alice",
        [{"role": "user", "content": "second alpha detail"}],
        project="p1", profile="default")
    store.save_transcript(
        "s-work", "alice",
        [{"role": "user", "content": "alpha work profile"}],
        project="p1", profile="work")
    store.save_transcript(
        "s-bob", "bob",
        [{"role": "user", "content": "alpha other user"}],
        project="p1", profile="default")
    store.save_transcript(
        "s-p2", "alice",
        [{"role": "user", "content": "alpha other project"}],
        project="p2", profile="default")
    store.save_transcript_summary("s1", "alpha summary for session one", user_id="alice")

    rows = store.list_sessions("alice", project="p1", profile="default", limit=1, offset=0)
    assert len(rows) == 1
    rows2 = store.list_sessions("alice", project="p1", profile="default", limit=1, offset=1)
    assert len(rows2) == 1
    assert rows[0]["session_id"] != rows2[0]["session_id"]
    listed_ids = {r["session_id"] for r in store.list_sessions(
        "alice", project="p1", profile="default", limit=10)}
    assert listed_ids == {"s1", "s2"}
    meta = next(r for r in store.list_sessions(
        "alice", project="p1", profile="default", limit=10) if r["session_id"] == "s1")
    assert meta["message_count"] == 2
    assert meta["summary_preview"].startswith("alpha summary")
    assert "messages" not in meta

    found = store.search_sessions(
        "alpha", "alice", project="p1", profile="default", limit=10)
    assert {r["session_id"] for r in found} == {"s1", "s2"}
    assert all("messages" not in r for r in found)
    assert all(r.get("snippets") for r in found)

    store._fts_enabled = False
    found_like = store.search_sessions(
        "alpha", "alice", project="p1", profile="default", limit=10)
    assert {r["session_id"] for r in found_like} == {"s1", "s2"}

    assert store.read_session("s1", "bob", project="p1", profile="default") is None
    assert store.read_session("s1", "alice", project="p1", profile="work") is None
    assert store.read_session("s1", "alice", project="p2", profile="default") is None

    read = store.read_session(
        "s1", "alice", project="p1", profile="default",
        offset=1, limit=1, max_chars_per_message=5)
    assert read is not None
    assert read["message_count"] == 2
    assert read["offset"] == 1
    assert read["returned"] == 1
    assert read["truncated"] is True
    assert read["messages"][0]["index"] == 1
    assert read["messages"][0]["role"] == "assistant"
    assert len(read["messages"][0]["content"]) == 64
    store.close()


def test_agent_session_tools_delegate(memory_agent):
    memory_agent.db.save_transcript(
        "a1", "alice",
        [{"role": "user", "content": "agent session needle"}],
        project="p1", profile="default")
    rows = memory_agent.list_sessions("alice", project="p1", profile="default")
    assert [r["session_id"] for r in rows] == ["a1"]
    found = memory_agent.search_sessions(
        "needle", "alice", project="p1", profile="default")
    assert [r["session_id"] for r in found] == ["a1"]
    read = memory_agent.read_session("a1", "alice", project="p1", profile="default")
    assert read["messages"][0]["content"] == "agent session needle"
    assert memory_agent.list_sessions("alice", project="p2", profile="default") == []


def test_mcp_session_tools_hidden_and_disabled(monkeypatch):
    import adapters.mcp_common as mcp
    monkeypatch.setattr(mcp, "_session_tools_enabled", lambda: False)
    names = {t["name"] for t in mcp.handle_tools_list()["tools"]}
    assert "echomind_sessions_list" not in names
    assert "echomind_sessions_search" not in names
    assert "echomind_sessions_read" not in names
    out = mcp.handle_tool_call("echomind_sessions_list", {"user_id": "alice"})
    assert "disabled" in out["content"][0]["text"]


def test_mcp_session_tools_enabled_scope_and_format(monkeypatch):
    import adapters.mcp_common as mcp
    monkeypatch.setattr(mcp, "_session_tools_enabled", lambda: True)
    names = {t["name"] for t in mcp.handle_tools_list()["tools"]}
    assert {
        "echomind_sessions_list",
        "echomind_sessions_search",
        "echomind_sessions_read",
    }.issubset(names)

    calls = []

    def fake_get(path):
        calls.append(path)
        if path.startswith("/api/memory/sessions?"):
            return {"results": [{
                "session_id": "s1", "message_count": 2,
                "updated_at": "2026-12-23 10:00:00",
                "summary_preview": "alpha summary",
            }]}
        if "/sessions/search?" in path:
            return {"results": [{
                "session_id": "s1", "message_count": 2,
                "updated_at": "2026-12-23 10:00:00",
                "snippets": [{"index": 0, "role": "user", "content": "alpha detail"}],
            }]}
        if "/sessions/" in path:
            return {"session": {
                "session_id": "s1", "message_count": 2,
                "offset": 0, "returned": 1, "truncated": True,
                "messages": [{"index": 0, "role": "user", "content": "alpha detail"}],
            }}
        return {"error": "unexpected"}

    monkeypatch.setattr(mcp, "_api_get", fake_get)
    args = {"user_id": "alice", "project": "p1", "profile": "default", "limit": 5}
    out = mcp.handle_tool_call("echomind_sessions_list", args)
    assert "s1" in out["content"][0]["text"]
    qs = urllib.parse.parse_qs(urllib.parse.urlparse(calls[0]).query)
    assert qs["user_id"] == ["alice"]
    assert qs["project"] == ["p1"]
    assert qs["limit"] == ["5"]

    out = mcp.handle_tool_call("echomind_sessions_search", {**args, "query": "alpha"})
    assert "alpha detail" in out["content"][0]["text"]
    qs = urllib.parse.parse_qs(urllib.parse.urlparse(calls[1]).query)
    assert qs["q"] == ["alpha"]

    out = mcp.handle_tool_call("echomind_sessions_read", {**args, "session_id": "s1"})
    assert "truncated=True" in out["content"][0]["text"]
    assert "alpha detail" in out["content"][0]["text"]


@pytest.fixture
def api_client(tmp_path, monkeypatch):
    import adapters.http_api as http_api
    from core.storage.sqlite_store import SqliteStore
    from fastapi.testclient import TestClient

    old_db = http_api.memory_agent.db
    old_persist = http_api.memory_agent._persistence_enabled
    db = SqliteStore(db_path=str(tmp_path / "api_sessions.db"))
    db.connect()
    db.ensure_tables()
    http_api.memory_agent.db = db
    http_api.memory_agent._persistence_enabled = True

    class FakeCfg:
        enabled = False

        def get_section(self, section):
            if section == "retrieval":
                return {"session_tools": {
                    "enabled": self.enabled,
                    "default_limit": 20,
                    "max_limit": 100,
                    "max_messages": 100,
                    "max_chars_per_message": 2000,
                    "max_total_chars": 16000,
                }}
            if section == "server":
                return {"api_key": ""}
            return {}

        def get_top_level(self, key, default=None):
            if key == "default_project":
                return "default"
            return default

    cfg = FakeCfg()
    monkeypatch.setattr(http_api, "get_config_manager", lambda: cfg)
    with TestClient(http_api.app) as client:
        yield client, db, cfg
    try:
        db.close()
    except Exception:
        pass
    http_api.memory_agent.db = old_db
    http_api.memory_agent._persistence_enabled = old_persist


def test_http_session_endpoints_gated_scoped_and_readonly(api_client):
    client, db, cfg = api_client
    db.save_transcript(
        "http-s1", "alice",
        [{"role": "user", "content": "http alpha needle"}],
        project="p1", profile="default")
    db.save_transcript(
        "http-bob", "bob",
        [{"role": "user", "content": "http alpha needle"}],
        project="p1", profile="default")

    assert client.get("/api/memory/sessions?user_id=alice&project=p1").status_code == 403

    cfg.enabled = True
    listed = client.get("/api/memory/sessions?user_id=alice&project=p1")
    assert listed.status_code == 200
    assert listed.json()["results"][0]["session_id"] == "http-s1"

    searched = client.get("/api/memory/sessions/search", params={
        "q": "alpha", "user_id": "alice", "project": "p1"})
    assert searched.status_code == 200
    assert searched.json()["results"][0]["session_id"] == "http-s1"

    read = client.get("/api/memory/sessions/http-s1", params={
        "user_id": "alice", "project": "p1"})
    assert read.status_code == 200
    assert read.json()["session"]["messages"][0]["content"] == "http alpha needle"

    wrong_user = client.get("/api/memory/sessions/http-s1", params={
        "user_id": "bob", "project": "p1"})
    assert wrong_user.status_code == 404
    wrong_project = client.get("/api/memory/sessions", params={
        "user_id": "alice", "project": "p2"})
    assert wrong_project.status_code == 200
    assert wrong_project.json()["results"] == []
