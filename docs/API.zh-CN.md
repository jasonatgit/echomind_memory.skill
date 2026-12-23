## API 端点（HTTP 模式）

| 方法 | 端点 | 说明 |
|------|------|------|
| `POST` | `/api/memory/retrieve` | 检索任务记忆 |
| `POST` | `/api/memory/store` | 存储对话上下文 |
| `POST` | `/api/memory/query` | 结构化来源查询（project/tags/来源/日期谓词，无评分） |
| `POST` | `/api/memory/feedback` | 记录反馈用于 RL 优化 |
| `POST` | `/api/memory/sync-code` | 同步项目代码风格记忆 |
| `GET` | `/api/memory/search-sessions` | 搜索会话转录 |
| `GET` | `/api/memory/health` | 记忆健康报告（简报 + 状态 + flags） |
| `POST` | `/api/memory/{type}/{id}/state` | 设置记忆生命周期状态 |
| `POST` | `/api/memory/cleanup` | 基于 TTL 的记忆清理 |
| `DELETE` | `/api/memory/{type}/{id}` | 删除单条记忆 |
| `POST` | `/api/memory/delete-user` | 删除用户全部记忆 |
| `POST` | `/api/research/paper` | 添加研究论文 |
| `POST` | `/api/research/note` | 添加研究笔记 |
| `GET` | `/api/knowledge/{id}/evolution` | 查询知识演化链 |
| `GET` | `/api/config` | 读取当前配置 |
| `POST` | `/api/config/parameter` | 设置运行时配置参数（section 白名单；`api_key` 受保护） |
| `POST` | `/api/config/reload` | 从磁盘重载配置 |
| `POST` | `/api/reflect` | 自我反思 |
| `POST` | `/api/hooks/claude` | Claude Code Hook 端点（自动召回/落库；fail-open） |
| `POST` | `/api/hooks/opencode` | OpenCode 插件端点（recall / briefing / store） |
| `POST` | `/mcp` | MCP JSON-RPC 端点（远程；通知返回空 202）。配置 `server.api_key` 或 `ECHOMIND_API_KEY` 时与 `/api/*` 一样要求 `X-API-Key`（两者皆空时开放） |
| `GET` | `/health` | 仅 liveness、无需鉴权：返回 `status` 与 `storage`，不再暴露 DB 文件名或版本 |
| `GET` | `/ready` | 就绪检查：必需表与最新 schema 齐全时 200，否则 503（v1.3.0）。`${VAR}` API key 引用未解析时返回 503 + `auth_misconfigured` |
| `GET` | `/metrics` | Prometheus 文本指标：uptime、版本、记忆/FTS 行数、DB 字节数（v1.3.0） |

> **鉴权模式：** `server.api_key` 显式为空（且无环境变量 key）= 关闭鉴权；字面量 key 或可解析的 `${VAR}` = 开启；未解析的 `${VAR}` = 配置错误：受保护 API/MCP/hook 路由返回 **401**，`/ready` 返回 **503**（`auth_misconfigured`），`/docs`、`/redoc`、`/openapi.json` 返回 **404**。拼错变量名不会再静默关闭鉴权。

> **错误语义（v1.2.13+）：** `DELETE /api/memory/{type}/{id}` 对未知记忆类型返回 **400**（此前 500）。`/api/reflect` 在达到用户每日反思限额时返回 **429**，解析失败/低置信度返回 **400**——失败反思会退还配额槽位，不消耗每日限额。

> **MCP 客户端身份（v1.2.15+）：** `initialize` 捕获的来源客户端按 HTTP 连接以 `Mcp-Session-Id` 头（或 `X-Session-Id`）隔离；`X-Client-Name` 可按请求设置。并发客户端不再互相串号。stdio 网关按进程归属（每连接一进程）。

---

## 关键请求参数

### POST /api/memory/retrieve
| 参数 | 类型 | 必填 | 默认 | 说明 |
|------|------|:---:|------|------|
| `user_id` | string | ✅ | | 用户标识 |
| `query` | string | ✅ | | 检索查询 |
| `task_id` | string | | | 进行中任务 ID |
| `platform` | string | | | 平台标签（默认 `http`） |
| `max_results` | integer | | 5 | 最多返回的记忆条数（在 core 内生效） |
| `project` | string | | "default" | 项目隔离标识 |
| `session_id` | string | | "" | 会话标识 |
| `profile` | string | | "default" | 用户分身隔离 |
| `tags` | array | | [] | 标签过滤（大小写不敏感；默认 OR） |
| `tags_match_all` | boolean | | false | 设为 true 要求全部标签命中（AND） |
| `origin_platform` | string | | | 传输方式过滤（mcp/http/hermes/cli） |
| `origin_client` | string | | | 来源客户端过滤（claude-code/opencode/...） |

#### 检索证据信号（v1.3.0）

`POST /api/memory/retrieve`、MCP `echomind_retrieve` 与 Hermes prefetch 额外返回 `evidence`：

| 字段 | 类型 | 含义 |
|------|------|------|
| `sufficiency` | float | 确定性 0–1 分数：`0.50*coverage + 0.30*top_importance + 0.15*diversity + 0.05*confidence`；过期证据会折减 |
| `coverage` | float | 查询内容单元在支撑记忆中的覆盖比例 |
| `abstain_recommended` | boolean | 建议弃答：`sufficiency < retrieval.evidence_threshold`（默认 0.30） |
| `reason` | string | `strong`、`low_coverage`、`no_match` 或 `stale_conflict` |
| `support_ids` | array | 最多 8 条支撑记忆 ID |

这是可解释启发式，不是 verifier。客户端应把它当作弃答提示，尤其在缺少独立答案校验时。

### POST /api/memory/store
| 参数 | 类型 | 必填 | 默认 | 说明 |
|------|------|:---:|------|------|
| `user_id` | string | ✅ | | 用户标识 |
| `task_id` | string | ✅ | | 任务标识 |
| `context` | array | ✅ | | 对话消息（role/content 对） |
| `task_status` | string | ✅ | | completed / failed / pending |
| `success` | boolean | | false | 任务是否成功 |
| `experience_summary` | string | | | 快速摘要 |
| `platform` | string | | | 平台标签（默认 `http`） |
| `title` | string | | | 任务标题 |
| `project` | string | | "default" | 项目标识 |
| `session_id` | string | | "" | 会话标识 |
| `correction` | boolean | | false | 用户是否在纠正 agent |
| `profile` | string | | "default" | 用户分身 |
| `tags` | array | | [] | 调用方 tags（优先）；自动主题 tags 补足 |
| `origin_client` | string | | | 来源客户端（claude-code/opencode/...）；随记录来源信封落库 |
| `turn` | integer | | 0 | 来源会话中的轮次索引；记录到知识进化行的 `origin_turn`（v1.2.15） |
| `extract_knowledge` | boolean | | true | 为 false 时不把 assistant 回复落成知识（task/context/experience 仍会存储）。Hermes 每轮钩子用它避免知识污染（v1.2.20） |

### POST /api/memory/delete-user
| 参数 | 类型 | 必填 | 默认 | 说明 |
|------|------|:---:|------|------|
| `user_id` | string | ✅ | | 用户标识 |
| `profile` | string | | | 仅删除该分身；省略则删除该用户全部分身（v1.2.20） |
| `confirm` | string | ✅ | | 必须与 `user_id` 完全一致（v1.2.22）；缺失/不匹配返回 400 |

删除后会同步清空并重载内存检索缓存，已删记忆在重启前也不会再被返回。
**v1.2.22 破坏性变更：** 现有客户端必须补 `confirm=<user_id>`。

### POST /api/memory/query
结构化来源查询（v1.2.14）——精确来源谓词，**无相关性评分**。结果跨所选记忆表合并、按时间倒序。一天的记忆：`date_from` = `date_to` = `YYYY-MM-DD`。

| 参数 | 类型 | 必填 | 默认 | 说明 |
|------|------|:---:|------|------|
| `user_id` | string | ✅ | | 用户标识 |
| `profile` | string | | "default" | 用户分身 |
| `memory_type` | string | | "all" | knowledge/experience/task/context/research/transcript/reflection，逗号分隔或 "all" |
| `project` | string | | | 项目作用域 |
| `tags` | array | | [] | 标签过滤（大小写不敏感） |
| `tags_match_all` | boolean | | false | 设为 true 要求全部标签命中（AND） |
| `origin_platform` | string | | | 传输方式过滤（mcp/http/hermes/cli） |
| `origin_client` | string | | | 来源客户端过滤 |
| `date_from` / `date_to` | string | | | 日期边界（含，YYYY-MM-DD） |
| `limit` | integer | | 20 | 最大返回条数 |

未知 `memory_type` 返回 **400**。每条结果含 `memory_type`、`id`、`content`、`tags`、`project`、`origin_platform`、`origin_client`、`created_at` 与完整来源 `envelope`。

### POST /api/reflect
| 参数 | 类型 | 必填 | 默认 | 说明 |
|------|------|:---:|------|------|
| `user_id` | string | ✅ | | 用户标识 |
| `count` | integer | | 8 | 反思的最近记录数 |
| `platform` | string | | "http" | 平台标签 |
| `record_ids` | array | | | 指定反思的记录 ID |
| `llm_response` | string | | | Phase 2 的 LLM 响应（省略则返回 Phase 1 prompt） |
| `profile` | string | | "default" | 用户分身 |

---

> 客户端安装：见 [INTEGRATIONS.zh-CN.md](INTEGRATIONS.zh-CN.md) 或
> [博客文章](../blog/echomind-client-integrations-article.md)。

### POST /api/hooks/claude
供 Claude Code 插件使用：接收 Claude Code hook payload，返回 Claude 读取的 hook JSON。
任何异常都返回 `{}`（HTTP 200），保证记忆故障不会使对话失败。

| 字段 | 说明 |
|---|---|
| `hook_event_name` | `SessionStart`、`UserPromptSubmit`、`Stop`、`PreCompact`、`SessionEnd`、`SubagentStop` |
| `session_id` | Claude 会话 id（用于按轮次幂等落库） |
| `cwd` | 项目映射来源（默认取 basename） |
| `prompt` | `UserPromptSubmit` 时存在 |
| `transcript_path` | 落库事件使用的 JSONL transcript；`SubagentStop` 优先使用 `agent_transcript_path` |

可选身份 header（payload 未提供该字段时生效）：`X-Echomind-User`、
`X-Echomind-Profile`、`X-Echomind-Project`。客户端插件借此转发
`ECHOMIND_HOOK_*`，无需写入 payload。

```json
{
  "hookSpecificOutput": {
    "hookEventName": "UserPromptSubmit",
    "additionalContext": "<echomind-memory>…</echomind-memory>"
  }
}
```

落库类事件返回 `{}`。注入上限由 `hooks.max_context_chars` 控制（默认 8000；Claude 自身上限 10000）。

### POST /api/hooks/opencode
供 OpenCode 插件使用。

| action | 请求 | 响应 |
|---|---|---|
| `recall` | `{"action":"recall","query":"…","session_id":"…","project":"…","profile":"default"}` | `{"context":"…","count":3}` |
| `briefing` | `{"action":"briefing","session_id":"…","project":"…","profile":"default"}` | `{"context":"…","count":5}` |
| `store` | `{"action":"store","session_id":"…","turn":"<message id>","messages":[…],"extract_knowledge":false}` | `{"status":"stored\|duplicate\|empty\|error"}` |

未知 action 返回 `{"context":"","count":0,"error":"…"}`。Hook 落库统一记录为传输层
`platform="http"`、`origin_client` = `claude-code` / `opencode`，不生成经验条目，
也不从助手文本推断用户偏好；同一 `session_id` + `turn` 重复上报返回 `duplicate`。

配置 `server.api_key` 或 `ECHOMIND_API_KEY` 时，两个 Hook 端点都要求 `X-API-Key`。
非对象 JSON 请求体同样被接受，并返回相同的空 fail-open 响应。

> **v1.3.2（Phase 0）：** 两个 Hook 在原有每轮 `context_memory` 之外，还将脱敏后的完整 transcript 增量写入 `session_transcripts`（key=`stable_memory_key(user_id, f"{client}:{session_id}")`），并对 hook 捕获的 context 消息脱敏；Claude Code 额外保留 `tool_use`/`tool_result` 摘要（`read_claude_transcript_full`）。相关配置：`hooks.capture_transcript`（默认 `true`）、`hooks.redact_secrets`（默认 `true`）、`hooks.transcript_max_messages`（默认 200）。`/api/reflect` 的 `phase: done` 响应同时返回 `trace_used`、`retrieval_traces`、`gate`。

## MCP 工具

MCP 协议暴露以下工具（经 `POST /mcp` 或 `mcp_gateway.py` stdio）：

| 工具 | 说明 |
|------|------|
| `echomind_retrieve` | 按查询语义检索长期记忆（支持 project/session_id/profile、tags、origin） |
| `echomind_store` | 存储交互入记忆（支持 project/session_id/profile、调用方 tags、origin_client、turn） |
| `echomind_search` | 按关键词搜索会话转录 |
| `echomind_feedback` | 对检索结果提供正/负反馈 |
| `echomind_reflect` | 触发反思（Phase 1 构建 prompt；Phase 2 带 llm_response 提交） |
| `echomind_query` | 按精确谓词的结构化来源查询：project、tags（OR/AND）、origin_client/origin_platform、日期区间、记忆类型——无相关性评分 |
| `echomind_delete` | 删除一条记忆 |
| `echomind_health` | 健康检查 |

### 就绪、指标与重建（v1.3.0）

- `GET /ready` 返回 `status`、表数量、缺失的必需表、schema 版本与 `fts_enabled`；除非所有必需表存在且处于 `LATEST_SCHEMA_VERSION`，否则返回 **503**。
- `GET /metrics` 输出 Prometheus 文本：`echomind_up`、`echomind_uptime_seconds`、`echomind_info{version}`、`echomind_memory_rows{table}`、`echomind_fts_rows`、`echomind_db_bytes`。
- 所有响应带 `X-Request-ID`。合法的客户端 ID 原样返回，否则生成 UUID；慢请求/错误日志会带上该 ID。
- `echomind reindex --rechunk`（CLI）对旧长文重新分块，保持 parent ID 不变；可用 `--dry-run` 预览。升级时不会自动重分块旧数据。

> **v1.3.2（Phase 0）新增配置键：** `llm.retry_attempts/retry_base_sleep/retry_max_sleep/circuit_fail_threshold/circuit_cooldown_s`；`reflection.gate_mode`（`shadow`）/`gate_enforce`（`false`）/`min_confidence`（0.65）；`retrieval.near_dup.enabled/similarity_threshold`、`retrieval.fts_all_tables`、`retrieval.fts_trigram_enabled`；`hooks.capture_transcript/redact_secrets/transcript_max_messages`。
