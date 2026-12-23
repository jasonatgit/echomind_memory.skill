## API Endpoints (HTTP Mode)

| Method | Endpoint | Description |
|------|------|------|
| `POST` | `/api/memory/retrieve` | Retrieve task memory (supports project, session_id, profile filtering) |
| `POST` | `/api/memory/store` | Store conversation context (supports project, session_id, correction, profile) |
| `POST` | `/api/memory/feedback` | Record feedback for RL optimization |
| `POST` | `/api/memory/sync-code` | Sync project code style memory |
| `GET` | `/api/memory/search-sessions` | Search session transcripts |
| `GET` | `/api/memory/health` | Memory health report (briefing + states + flags) |
| `POST` | `/api/memory/{type}/{id}/state` | Set memory lifecycle state |
| `POST` | `/api/memory/cleanup` | TTL-based memory cleanup |
| `DELETE` | `/api/memory/{type}/{id}` | Delete single memory record |
| `POST` | `/api/memory/delete-user` | Delete all user memories |
| `POST` | `/api/memory/query` | Structured provenance query (project/tags/origin/date predicates, no scoring) |
| `POST` | `/api/research/paper` | Add research paper |
| `POST` | `/api/research/note` | Add research note |
| `GET` | `/api/knowledge/{id}/evolution` | Query knowledge evolution chain |
| `GET` | `/api/config` | Read current configuration |
| `POST` | `/api/config/parameter` | Set runtime config parameter (section whitelist; `api_key` is protected) |
| `POST` | `/api/config/reload` | Reload configuration from disk |
| `POST` | `/api/reflect` | Self-reflection (two-phase: build prompt or process result, supports profile) |
| `POST` | `/api/hooks/claude` | Claude Code hook endpoint (automatic recall/store; fail-open) |
| `POST` | `/api/hooks/opencode` | OpenCode plugin endpoint (recall / briefing / store) |
| `POST` | `/mcp` | MCP JSON-RPC endpoint (Streamable HTTP; notifications return an empty 202). Requires the same `X-API-Key` as `/api/*` when `server.api_key` or `ECHOMIND_API_KEY` is configured (open when neither is set) |
| `GET` | `/health` | Liveness only, no auth: returns `status` and `storage`; no DB filename or version |
| `GET` | `/ready` | Readiness: 200 only when required tables and latest schema are present; 503 otherwise (v1.3.0). Returns 503 with `reason=auth_misconfigured` when a `${VAR}` API-key reference is unresolved |
| `GET` | `/metrics` | Prometheus text metrics: uptime, version, memory/FTS rows, DB bytes (v1.3.0) |

> **Auth modes:** an explicitly empty `server.api_key` (and no env key) means auth is off. A literal key or resolvable `${VAR}` enables it. An unresolved `${VAR}` is a misconfiguration: protected API/MCP/hook routes return **401**, `/ready` returns **503** (`auth_misconfigured`), and `/docs`, `/redoc`, `/openapi.json` return **404**. Auth is never silently disabled by a typo.

> **Error semantics (v1.2.13+):** `DELETE /api/memory/{type}/{id}` returns **400** for an unknown memory type (previously 500). `/api/reflect` returns **429** when the per-user daily reflection limit is reached and **400** for a parse failure / low-confidence result — failed reflections refund their quota slot and never consume the daily limit.

> **MCP client identity (v1.2.15+):** the origin client captured at `initialize` is scoped per HTTP connection by the `Mcp-Session-Id` header (or `X-Session-Id`); `X-Client-Name` sets it per request. Concurrent clients are no longer cross-attributed. The stdio gateway attributes per process (one connection per process).

### Key Request Parameters

#### POST /api/memory/retrieve
| Parameter | Type | Required | Default | Description |
|-----------|------|:---:|---------|-------------|
| `user_id` | string | ✅ | | User identifier |
| `query` | string | ✅ | | Search/retrieval query |
| `task_id` | string | | | Ongoing task ID |
| `platform` | string | | | Platform tag (hermes, http, etc.) |
| `max_results` | integer | | 5 | Max memories to return |
| `project` | string | | "default" | Project identifier for isolation |
| `session_id` | string | | "" | Session identifier for context grouping |
| `profile` | string | | "default" | User profile for memory isolation |
| `tags` | array | | [] | Tag filter (case-insensitive; OR by default) |
| `tags_match_all` | boolean | | false | True requires every tag to match (AND) |
| `origin_platform` | string | | | Transport filter (mcp/http/hermes/cli) |
| `origin_client` | string | | | Producing client filter (claude-code/opencode/...) |

##### Retrieval evidence (v1.3.0)

`POST /api/memory/retrieve`, MCP `echomind_retrieve` and Hermes prefetch also return an `evidence` block:

| Field | Type | Meaning |
|------|------|---------|
| `sufficiency` | float | Deterministic 0–1 score: `0.50*coverage + 0.30*top_importance + 0.15*diversity + 0.05*confidence`; stale evidence is discounted |
| `coverage` | float | Fraction of query content units found in supporting memory |
| `abstain_recommended` | boolean | Advisory: `sufficiency < retrieval.evidence_threshold` (default 0.30) |
| `reason` | string | `strong`, `low_coverage`, `no_match`, or `stale_conflict` |
| `support_ids` | array | Up to 8 supporting memory IDs |

This is an explainable heuristic, not a verifier. Clients should use it as an abstention hint, especially when no independent answer check exists.

#### POST /api/memory/store
| Parameter | Type | Required | Default | Description |
|-----------|------|:---:|---------|-------------|
| `user_id` | string | ✅ | | User identifier |
| `task_id` | string | ✅ | | Task identifier |
| `context` | array | ✅ | | Conversation messages (role/content pairs) |
| `task_status` | string | ✅ | | completed / failed / pending |
| `success` | boolean | | false | Whether task succeeded |
| `experience_summary` | string | | | Quick summary |
| `platform` | string | | | Platform tag |
| `title` | string | | | Task title |
| `project` | string | | "default" | Project identifier |
| `session_id` | string | | "" | Session identifier |
| `correction` | boolean | | false | True if user is correcting agent |
| `profile` | string | | "default" | User profile |
| `tags` | array | | [] | Caller tags (priority); auto topic tags fill the rest |
| `origin_client` | string | | | Producing client (claude-code/opencode/...); stored with the record's provenance |
| `turn` | integer | | 0 | Turn index in the source session; recorded on knowledge-evolution rows as `origin_turn` (v1.2.15) |
| `extract_knowledge` | boolean | | true | When false, the assistant reply is not stored as a knowledge entry (task/context/experience are still stored). Used by the Hermes per-turn hook to avoid knowledge pollution (v1.2.20) |

#### POST /api/memory/delete-user
| Parameter | Type | Required | Default | Description |
|-----------|------|:---:|---------|-------------|
| `user_id` | string | ✅ | | User identifier |
| `profile` | string | | | Delete only this profile; omit to delete all profiles for the user (v1.2.20) |
| `confirm` | string | ✅ | | Must equal `user_id` (v1.2.22); mismatch/missing returns 400 |

The in-memory retrieval caches are purged and reloaded, so deleted memories are not returned before a restart.
**Breaking in v1.2.22:** existing clients must add `confirm=<user_id>`.

#### POST /api/memory/query
Structured provenance query (v1.2.14) — exact source predicates, **no relevance scoring**. Results merge across the selected memory tables, newest first. One day's memories: `date_from` = `date_to` = `YYYY-MM-DD`.

| Parameter | Type | Required | Default | Description |
|-----------|------|:---:|---------|-------------|
| `user_id` | string | ✅ | | User identifier |
| `profile` | string | | "default" | User profile |
| `memory_type` | string | | "all" | knowledge/experience/task/context/research/transcript/reflection, comma-separated, or "all" |
| `project` | string | | | Project scope |
| `tags` | array | | [] | Tag filter (case-insensitive) |
| `tags_match_all` | boolean | | false | True requires every tag (AND) |
| `origin_platform` | string | | | Transport filter (mcp/http/hermes/cli) |
| `origin_client` | string | | | Producing client filter |
| `date_from` / `date_to` | string | | | Inclusive date bounds (YYYY-MM-DD) |
| `limit` | integer | | 20 | Max records |

Unknown `memory_type` values return **400**. Each result carries `memory_type`, `id`, `content`, `tags`, `project`, `origin_platform`, `origin_client`, `created_at`, and the full provenance `envelope`.

#### POST /api/reflect
| Parameter | Type | Required | Default | Description |
|-----------|------|:---:|---------|-------------|
| `user_id` | string | ✅ | | User identifier |
| `count` | integer | | 8 | Number of recent records to reflect on |
| `platform` | string | | "http" | Platform tag |
| `record_ids` | array | | | Specific record IDs to reflect on |
| `llm_response` | string | | | LLM response for Phase 2 (omit for Phase 1 prompt) |
| `profile` | string | | "default" | User profile |

> Client setup: see [INTEGRATIONS.md](INTEGRATIONS.md) or the
> [blog article](../blog/echomind-client-integrations-article-en.md).

#### POST /api/hooks/claude
Endpoint used by the Claude Code plugin. It accepts a Claude Code hook payload
and returns the hook JSON Claude reads. All failures return `{}` (HTTP 200), so
a memory outage cannot fail the conversation.

| Field | Meaning |
|---|---|
| `hook_event_name` | `SessionStart`, `UserPromptSubmit`, `Stop`, `PreCompact`, `SessionEnd`, `SubagentStop` |
| `session_id` | Claude session id (used for idempotent per-turn storage) |
| `cwd` | Project mapping source (basename by default) |
| `prompt` | Present on `UserPromptSubmit` |
| `transcript_path` | JSONL transcript for store events; `SubagentStop` prefers `agent_transcript_path` |

Optional identity headers (used when the payload omits the field):
`X-Echomind-User`, `X-Echomind-Profile`, `X-Echomind-Project`. This lets client
plugins forward `ECHOMIND_HOOK_*` without putting them in the payload.

```json
// SessionStart / UserPromptSubmit response
{
  "hookSpecificOutput": {
    "hookEventName": "UserPromptSubmit",
    "additionalContext": "<echomind-memory>…</echomind-memory>"
  }
}
```

Store-only events return `{}`. Injected context is capped by
`hooks.max_context_chars` (default 8000; Claude's own limit is 10000).

#### POST /api/hooks/opencode
Endpoint used by the OpenCode plugin.

| Action | Request | Response |
|---|---|---|
| `recall` | `{"action":"recall","query":"…","session_id":"…","project":"…","profile":"default"}` | `{"context":"…","count":3}` |
| `briefing` | `{"action":"briefing","session_id":"…","project":"…","profile":"default"}` | `{"context":"…","count":5}` |
| `store` | `{"action":"store","session_id":"…","turn":"<message id>","messages":[…],"extract_knowledge":false}` | `{"status":"stored\|duplicate\|empty\|error"}` |

Unknown actions return `{"context":"","count":0,"error":"…"}`. Hook stores are
recorded with transport `platform="http"` and `origin_client` = `claude-code` /
`opencode`; they do not generate experience entries or infer user preferences.

Both hook endpoints require `X-API-Key` when `server.api_key` or
`ECHOMIND_API_KEY` is configured. Non-object JSON bodies are accepted and
answered with the same empty fail-open responses.

> **v1.3.2 (Phase 0):** Hooks additionally persist a redacted full-transcript
delta into `session_transcripts` (`stable_memory_key(user_id, f"{client}:{session_id}")`),
redact hook-captured context messages, and Claude Code preserves
`tool_use`/`tool_result` summaries. Config:
`hooks.capture_transcript` (default true), `hooks.redact_secrets` (default true),
`hooks.transcript_max_messages` (default 200). `/api/reflect` `phase: done`
responses also include `trace_used`, `retrieval_traces`, and `gate`.

### MCP Tools

The MCP protocol exposes the following tools (via `POST /mcp` or `mcp_gateway.py` stdio):

| Tool | Description |
|------|-------------|
| `echomind_retrieve` | Search long-term memory by query (supports project/session_id/profile, tags, origin) |
| `echomind_store` | Store interaction into memory (supports project/session_id/profile, caller tags, origin_client, turn) |
| `echomind_search` | Search session transcripts by keyword |
| `echomind_feedback` | Provide positive/negative feedback on retrieval |
| `echomind_reflect` | Trigger reflection (Phase 1: build prompt; Phase 2 with llm_response: commit) |
| `echomind_query` | Structured provenance query by exact predicates: project, tags (OR/AND), origin_client/origin_platform, date range, memory type — no relevance scoring |
| `echomind_delete` | Delete a memory entry |
| `echomind_health` | Health check |

### Readiness, metrics, and reindex (v1.3.0)

- `GET /ready` reports `status`, table counts, missing required tables, schema version and `fts_enabled`; it returns **503** unless every required table exists at `LATEST_SCHEMA_VERSION`.
- `GET /metrics` emits Prometheus text: `echomind_up`, `echomind_uptime_seconds`, `echomind_info{version}`, `echomind_memory_rows{table}`, `echomind_fts_rows`, and `echomind_db_bytes`.
- Every response carries `X-Request-ID`. A valid client-supplied ID is echoed; otherwise a UUID is generated, and the ID is included in slow/error logs.
- `echomind reindex --rechunk` (CLI) re-chunks legacy long rows without changing parent IDs; use `--dry-run` to preview. Existing rows are not auto-rechunked on upgrade.

> **v1.3.2 (Phase 0) new config keys:** `llm.retry_attempts/retry_base_sleep/retry_max_sleep/circuit_fail_threshold/circuit_cooldown_s`; `reflection.gate_mode` (`shadow`) / `gate_enforce` (`false`) / `min_confidence` (0.65); `retrieval.near_dup.enabled/similarity_threshold`, `retrieval.fts_all_tables`, `retrieval.fts_trigram_enabled`; `hooks.capture_transcript/redact_secrets/transcript_max_messages`.