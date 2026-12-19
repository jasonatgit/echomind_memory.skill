# Client integrations — Hermes, Claude Code & OpenCode

> A blog version of this guide is available at
> [blog/echomind-client-integrations-article-en.md](../blog/echomind-client-integrations-article-en.md).

EchoMind exposes its memory in two layers:

1. **MCP tools** (always available): `echomind_retrieve`, `echomind_store`,
   `echomind_search`, `echomind_feedback`, `echomind_reflect`,
   `echomind_query`, `echomind_delete`, `echomind_health`.
2. **Automatic memory hooks** (this page): a thin client plugin recalls memory
   at session start and on each prompt, and stores completed turns — without
   the model deciding to call a tool.

Claude Code and OpenCode talk to the local EchoMind HTTP service (default
`http://127.0.0.1:8005`); Hermes integrates in-process through its native
MemoryProvider. No memory leaves the machine by default; see
[PRIVACY.md](PRIVACY.md).

```
Client plugin/hook ──HTTP──> /api/hooks/{claude|opencode} ──> retrieve_for_task / store
        │                                                        │
        └── MCP tools (explicit calls) ──────────────────────────┘
```

The hook endpoints are **fail-open**: if EchoMind is down or a payload is
malformed, the client continues without memory and the turn is never failed.
Client-side waits are capped (2–3 s recall, 10 s store).

---

## Three client integrations

| Client | Integration | Auto recall | Auto store | Pre-compaction | Version |
|---|---|---|---|---|---|
| **Hermes Agent** | Native MemoryProvider | ✅ `prefetch` | ✅ `sync_turn` | ✅ `on_pre_compress` | v0.23.3 |
| **Claude Code** | Plugin + hooks | ✅ SessionStart / UserPromptSubmit | ✅ Stop / SessionEnd | ✅ PreCompact | 2.1.x |
| **OpenCode** | V1/V2 plugin | ✅ context hook | ✅ session.idle | ✅ compaction | 1.19.x / 2.x |

## Hermes Agent (v0.23.3, native)

Hermes is EchoMind's deepest and longest-standing integration: instead of hook
scripts, it runs as a **MemoryProvider plugin** inside Hermes' agent loop.

### Lifecycle

| Lifecycle | EchoMind behavior |
|---|---|
| `initialize` | Opens/loads SQLite; resolves `hermes_home` / `agent_identity` (profile) / `default_user` / `project` |
| `prefetch` (before each turn) | Recalls and injects relevant memory |
| `sync_turn` (after each turn) | Stores the turn (`extract_knowledge=false` to avoid per-turn knowledge pollution) |
| `on_session_end` | Stores the session tail |
| `on_pre_compress` | Preserves memory before compaction |
| Tools | All 8 `echomind_*` MCP tools remain available |

### v0.23.x adaptation (EchoMind v1.2.20; the `MemoryProvider` contract is byte-identical through v0.23.3)

- **MemoryProvider subclass** — works with the default in-process loader and `plugins.isolation: host` (the parent proxies it as a subclass).
- **Per-profile isolation (#140058)** — each provider instance owns its `ConfigManager` and `LLMClient`, so multiple profiles in one gateway cannot overwrite each other's endpoint/API key.
- **Context-aware background threads** — auto-reflection runs through `spawn_context_thread`, preserving the profile's `HERMES_HOME` and secret scope.
- **Optional hooks** — `recall_status()`, `identity_signature()` (gateway cache busting), `unavailable_reason()`.
- **Identity provenance** — `turn_author`, `user_id_alt`, `gateway_session_key`, `chat_*` are recorded in provenance (never rebind identity).
- **LLM auto-sync** — reads `model.default` / `model.base_url` / `model.provider` and `providers.<name>.*`, expands `${ENV}`, and only accepts OpenAI-compatible providers.
- **Auth** — HTTP/MCP support `ECHOMIND_API_KEY`; the secret written by `hermes memory setup` is read correctly.

### Install / activate

```bash
# 1. install the plugin (or use your plugin directory)
cp -r . ~/.hermes/plugins/echomind/

# 2. enable it as Hermes' memory provider
hermes config set memory.provider echomind

# 3. restart the local HTTP service if you use it
systemctl --user restart echomind.service
```

Hermes v0.20+ can also discover it via `register(ctx)`; `initialize` receives
`hermes_home`, `agent_identity`, `user_id` and related scope kwargs.

### Version status

- **v0.23.1–v0.23.3** — adapted (contract-identical; current support verified against v0.23.3).
- Older Hermes — still works; the v0.23.x multiplex isolation and new hooks require EchoMind v1.2.20+.
- Hermes does not use `/api/hooks/*`; those endpoints serve Claude Code / OpenCode only.

## Claude Code (v2.1.x)

Plugin directory: [`integrations/claude-code/`](../integrations/claude-code/)

### Install

```bash
# 1. start EchoMind
python main.py            # or: systemctl --user start echomind.service
curl http://127.0.0.1:8005/health

# 2. load the plugin for a session (development)
claude --plugin-dir /path/to/echomind_memory.skill/integrations/claude-code
```

For a persistent install, add the directory to a Claude Code marketplace, or
copy it into your plugins location and enable it with `/plugin`. On Claude Code
2.1.275+ a marketplace install is:

```
/plugin install echomind-memory --marketplace <owner>/<repo>
```

### Hooks

| Event | Transport | Endpoint/behavior |
|---|---|---|
| `SessionStart` (`startup`/`resume`/`clear`/`compact`/`fork`) | command (`scripts/echomind_hook.py`) | `POST /api/hooks/claude` → memory briefing in `additionalContext` |
| `UserPromptSubmit` | command | recall the submitted prompt → `additionalContext` |
| `Stop` | command | store the completed turn (idempotent) |
| `PreCompact` (`manual`/`auto`) | command | store the transcript tail |
| `SessionEnd` | command | store the last turn (fallback) |

All five events run through the same stdlib script, which reads the event JSON
from stdin, honours `ECHOMIND_URL` and the identity overrides below, and posts
the payload. A single transport keeps the URL, credentials and identity
configuration identical for every event (`url` fields in hook JSON cannot read
the client environment). Recall calls are capped at 3 s; store calls at 10 s.
The script always prints a JSON object and exits 0, so a memory outage cannot fail
the turn.

### Configuration

| Env var | Default | Meaning |
|---|---|---|
| `ECHOMIND_URL` | `http://127.0.0.1:8005` | service base URL |
| `ECHOMIND_API_KEY` | — | sent as `X-API-Key` by MCP and hooks |
| `ECHOMIND_HOOK_PROJECT` | basename(`cwd`) | project scope |
| `ECHOMIND_HOOK_USER` | EchoMind `default_user` | user scope |
| `ECHOMIND_HOOK_PROFILE` | `default` | profile scope |

### Verify

```bash
claude plugin validate integrations/claude-code
claude mcp list          # echomind should connect
# inside a session:
/hooks                   # SessionStart / UserPromptSubmit / Stop registered
```

Windows: the hooks run `python3`; edit `hooks/hooks.json` to
`python`/`py` if that is your interpreter.

---

## OpenCode (1.19.x)

Plugin directory: [`integrations/opencode/echomind-memory/`](../integrations/opencode/echomind-memory/)

The plugin is a **dual V1/V2** package: the default export has both a V1
`server()` function and a V2 `setup(ctx)`. It has no runtime dependency on either
plugin package.

### Install

```jsonc
// ~/.config/opencode/opencode.jsonc  (OpenCode 1.19.x)
{
  "plugin": ["/absolute/path/to/integrations/opencode/echomind-memory"]
}
```

OpenCode 1.19.x accepts the singular `plugin` key with string paths (or
`[path, options]` tuples). Local plugin paths must be **directories**. OpenCode
also discovers plugins under `~/.config/opencode/plugins/` and
`.opencode/plugins/`.

> The `setup(ctx)` V2 path is experimental: the V2 plugin API
> (`ctx.session.hook`, `ctx.event.subscribe({types})`) is **not shipped in
> 1.19.x**. The plugin detects this and stays inert. A `plugins` +
> `{package: ...}` configuration is not supported by 1.19.x.

Keep the MCP tools as well:

```jsonc
{
  "mcp": {
    "echomind": {
      "type": "remote",
      "url": "http://127.0.0.1:8005/mcp",
      "enabled": true,
      "headers": { "X-API-Key": "{env:ECHOMIND_API_KEY}" }
    }
  }
}
```

### Behavior

| Capability | V1 (`@opencode-ai/plugin`) | V2 (`@opencode/plugin`) |
|---|---|---|
| Recall on prompt | `chat.message` | `session.hook("prompt")` |
| Inject context | `experimental.chat.system.transform` | `session.hook("context")` |
| Store on idle | `event` → `session.idle` | `ctx.event.subscribe({types:["session.idle"]})` |
| Compaction | `experimental.session.compacting` | `session.hook("compaction")` |

Recall is fetched once per prompt (2 s cap) and injected into the next model
request as a `<echomind-memory>` block (not persisted into history). Stores are
idempotent by turn (the last message id); each idle sends only messages added
since the previous store, and compaction reuses the same turn key, so it cannot
write a second row.

The expected V1 fallback is **silent**. Set `ECHOMIND_DEBUG=1` for OpenCode
log/console diagnostics, or `ECHOMIND_TOAST=1` for one 2-second outage toast at
most every 10 minutes (the V1 fallback never toasts).

### Configuration

`ECHOMIND_URL`, `ECHOMIND_API_KEY`, `ECHOMIND_HOOK_PROJECT`,
`ECHOMIND_HOOK_USER`, `ECHOMIND_HOOK_PROFILE`, `ECHOMIND_DEBUG`,
`ECHOMIND_TOAST` (same meanings as Claude Code). The plugin sends `project`
only when `ECHOMIND_HOOK_PROJECT` is set; otherwise the server's
`hooks.project` / `default_project` applies. Failures are debug-logged only
(`ECHOMIND_DEBUG=1`); optionally a 2-second outage toast at most every 10
minutes (`ECHOMIND_TOAST=1`).

### Version status

| OpenCode | Plugin API | Status |
|---|---|---|
| 1.19.x (V1 loader, 1.19.6 = last 1.x) | `@opencode-ai/plugin` | runtime-tested (1.19.5; 1.19.6 is a patch) |
| 2.x (V2 GA, `@opencode/plugin` 2.4.x) | `setup(ctx)` | implemented; runtime verification pending an OpenCode 2 upgrade |

The `tsconfig.json` is loose and does not depend on `@opencode-ai/plugin`, so
`npm run typecheck` is a syntax check, not a check against the real V2 API.

---

## Server hook endpoints

> These endpoints serve Claude Code / OpenCode only. Hermes uses the native MemoryProvider in-process and does not go through HTTP hooks.

### `POST /api/hooks/claude`

Accepts a Claude Code hook payload and returns the hook JSON Claude reads.

```json
// SessionStart / UserPromptSubmit response
{
  "hookSpecificOutput": {
    "hookEventName": "UserPromptSubmit",
    "additionalContext": "<echomind-memory>…</echomind-memory>"
  }
}
```

Store-only events (`Stop`, `PreCompact`, `SessionEnd`) return `{}`.

### `POST /api/hooks/opencode`

| Action | Request | Response |
|---|---|---|
| `recall` | `{action, query, session_id, project, profile}` | `{"context": "...", "count": 3}` |
| `briefing` | `{action, session_id, project, profile}` | `{"context": "...", "count": 5}` |
| `store` | `{action, session_id, turn, messages, project, profile, extract_knowledge}` | `{"status": "stored\|duplicate\|empty\|error"}` |

Both endpoints require `X-API-Key` when `server.api_key` or
`ECHOMIND_API_KEY` is configured. Context is capped by
`hooks.max_context_chars` (default 8000).

> **v1.3.2 (Phase 0):** Hooks also persist a redacted full-transcript delta into `session_transcripts` (tenant/client scoped); Claude Code keeps `tool_use`/`tool_result` summaries. Config: `hooks.capture_transcript` (default true), `hooks.redact_secrets` (default true), `hooks.transcript_max_messages` (default 200).

---

## Troubleshooting

| Symptom | Check |
|---|---|
| No memory injected | Is `curl http://127.0.0.1:8005/health` OK? `claude --debug=hooks` / OpenCode logs |
| 403 on hooks/MCP | `ECHOMIND_API_KEY` set but not exported in the client's environment |
| Duplicate turns | Confirm the client sends stable `session_id`/message ids; the server dedups by turn fingerprint |
| Hooks silent on Windows | `python3` not on PATH — change the hook command to `python` |
