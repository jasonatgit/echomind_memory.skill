# EchoMind 更新日志

## v1.3.4 — Phase 0 会话工具与 Project Scope 规范化 (2026-12-24)

补丁版本。无 schema 迁移（`user_version` 保持 15）。测试 **377 → 385 passed**。

### 改动

| 领域 | 改动 |
|------|------|
| **Phase 0 会话工具** | 新增受开关控制的只读 `echomind_sessions_list` / `echomind_sessions_search` / `echomind_sessions_read` MCP 工具与 HTTP 端点，读取 `session_transcripts`；默认 `retrieval.session_tools.enabled: false`；按 user/project/profile 作用域过滤，支持分页/截断，并新增离线评测脚本 `scripts/phase0_session_eval.py`。 |
| **Project resolver** | `core.provenance` 新增路径规范化、`alias(path)` 解析、可选本地 `project_scope.aliases` 映射与短名展示。路径类输入保留规范化完整路径作为 canonical；不再做静默 64 字符截断。 |
| **入口统一** | Hook、MCP、HTTP（`retrieve`/`store`/`query`/session tools/search-sessions）与 Hermes 统一走共享 resolver。MCP `echomind_query` 与 HTTP `QueryRequest.project=None` 仍保持“不按 project 过滤”。 |
| **配置** | 新增可选 `project_scope.aliases` 映射（仓库内为空模板；机器相关映射仅放本地配置）。 |
| **迁移工具** | 新增 `scripts/canonicalize_projects.py`：默认 dry-run；`--apply` 先备份 DB，更新 7 张表的映射 project 值，同步 metadata/envelope，并重建 FTS 索引。 |
| **测试** | 新增会话工具、resolver、入口与迁移测试；`385 passed`。 |

---

## v1.3.3 — 注入门控收尾、notes 证据与 LLM Key 初始化 (2026-12-23)

补丁版本。无 schema 迁移（`user_version` 保持 15）。测试 **328 → 377 passed**。

### 修复

| 领域 | 改动 |
|------|------|
| **notes 证据与门控** | `notes` 加入 `core.evidence._EVIDENCE_SOURCES`、`injection_gate.VALID_GATE_SOURCES` 与默认 `gate_sources`。research notes 现在参与 evidence 充分性计算，也可像 knowledge/experience/research 一样被门控。 |
| **reflection enforce 输出** | reflection admission gate 在 enforce 拒绝知识时，返回与持久化的 `new_knowledge` / `procedural_rules` 清空；原始模型输出保留在 `gate.blocked_items` 供审计。HTTP reflection 计数与实际接受内容一致。 |
| **LLM 环境变量 API Key** | `LLMClient._resolve_api_key` 改用共享配置 helper 展开 `${VAR}`，不再使用无捕获组的本地正则。缺失变量解析为 `""` 且不抛 `IndexError`；未解析引用会记录 warning。 |
| **反思引擎部署预检** | 新增 `scripts/check_reflection_engine.py`。安装编译型反思引擎时校验 `_REFLECTION_ENGINE_FEATURES`（`trace_context`、`reflection_gate`、`reflection_meta`），缺少标记直接预检失败，避免静默回退。 |
| **包含 v1.3.2 后续审计修复** | 下方列出的 v1.3.2 follow-up audit fixes（反思契约、辅助表 FTS 作用域、Hook 脱敏、写路径、RL/LLM/near-dup 修复）随本版本发布。 |
| **测试** | **377 passed**。 |

---

## v1.3.2 — Phase 0：止血与度量补齐 (2026-12-19)

补丁版本。**无 `user_version` 迁移**（保持 v15）；新增 5 张辅助 FTS5 虚拟表 + trigram 影子索引（由启动幂等构建，可通过 `retrieval.fts_all_tables` / `fts_trigram_enabled` 回退）。测试 **304 → 328 passed**（+24 新增用例）。

### 核心改动（P0-A ~ P0-I）

| 子项 | 领域 | 改动 |
|---|---|---|
| P0-A | LLM 重试与熔断 | `core/llm_client.py`：永久性 4xx（400/401/403/404/405/409/422）立即失败不重试；429/5xx 尊重 `Retry-After`（秒或 HTTP-date）并带抖动指数退避；连续失败达阈值后熔断（`circuit_fail_threshold` / `circuit_cooldown_s`），成功后清零；新增 `reset_runtime_state()` |
| P0-B | trace→反思消费 | `sqlite_store.get_retrieval_traces_batch()`；`get_recent_episodic()` 按会话批量挂载精简 trace；`_prepare_reflection_context()` 注入 trace 摘要；`_process_reflection()` 输出 `trace_used` / `retrieval_traces` 并写入 reflection meta |
| P0-C | 反思 gate 诚实化 + RL 窗口口径 | `_entry_hit_scores()` 优先读取 DB `knowledge_memory`（严格 `user_id` 过滤；仅 `access_count > 0` 视为观测）；gate 不再执行 `held_out_paired_gate(items, items)` 假比较，无真实两侧样本时输出 `shadow` / `insufficient` 结论且绝不丢弃反射；`_maybe_verify_improvement()` 的 `observed` 改为按最近 50 条 `hit_history` 时间窗口口径 |
| P0-D | 全表 FTS + CJK trigram | `sqlite_store` 新增 `experience_fts` / `task_fts` / `research_fts` / `notes_fts` / `transcripts_fts` 外部内容 FTS5 + 对应 `*_fts_trigram`（SQLite 支持时）；新增 `search_experience_fts` / `search_task_fts` / `search_research_fts` / `search_notes_fts`，`search_transcripts` 升级为 FTS 优先 + LIKE 回退；`search_knowledge_fts` 对 CJK 走 trigram（短于 3 字符回退 LIKE）；`retrieve_for_task` 合并 DB FTS 与 legacy 结果；`get_table_names()` 排除全部 `%_fts%` 内部表 |
| P0-E | 近重复候选抑制 v0 | 新增 `core/retrieval/near_dup.py`（`simhash64` / `hamming_distance` / `collapse_near_duplicates`）：同 `(user_id, project, profile)` 作用域内按 SimHash 汉明距离 + Jaccard 聚类，保留 chunk-0/覆盖度高/trust 高的代表，其余合并并在 metadata 记录 `near_dup_ids`；`retrieve_for_task` 在评分前去重（`retrieval.near_dup` 可配置关闭） |
| P0-F | 写路径吞吐热点修复 | `knowledge_agent.add_document()` 删除全量 `store.items()` 扫描（哈希直查 O(1)，仅在 `_content_index` 为空时保留兼容回退）；新增 `SqliteStore.save_knowledge_batch()`（单锁一次 owner SELECT + executemany），`store()` 改为批量写入知识块；`evolution_agent.note_content()` 增量更新已知词缓存（不再每次写后清空全量重建）；`evolution_agent.detect()` 优先用 DB FTS 获取候选 |
| P0-G | 租户隔离回归 | 新增跨租户 store/retrieve、`get_recent_episodic` trace、`_entry_hit_scores`、hook transcript 存储 key 的回归测试 |
| P0-H | Hook 脱敏与 transcript 捕获 | 新增 `core/privacy.py`（`redact_secrets` / `redact_messages`）；`adapters/hooks_api.py` 新增 `_capture_transcript()` 将脱敏后的完整 transcript 增量写入 `session_transcripts`（按 `stable_memory_key(user_id, f"{client}:{session_id}")` 隔离），Claude Code 新增 `read_claude_transcript_full()` 保留 `tool_use` / `tool_result` 摘要；`hermes_provider.on_session_end` 保存 transcript 前应用脱敏；新增配置 `hooks.capture_transcript` / `hooks.redact_secrets` / `hooks.transcript_max_messages` |
| P0-I | 文档与版本同步 | 5 处版本号同步至 `1.3.2`；更新 `AGENTS.md`、`docs/API*.md`、`docs/INTEGRATIONS*.md`、`echomind_config.yaml`、`config.example.yaml`；旧规划 `doc/EchoMind演进规划-v1.3-v2.0.md` 归档至 `doc/archive/` |

### v1.3.2 复核修复（包含于 v1.3.3，2026-12-23）

v1.3.2 二次核验发现并修复以下契约/隔离缺口（均有回归测试；无 schema 迁移，`user_version` 保持 15）：

| 领域 | 修复 |
|------|------|
| **反思引擎契约（V132-H-1）** | 反思引擎选择要求显式契约标记（`trace_context`、`reflection_gate`、`reflection_meta`）；缺少标记的旧引擎产物自动回退内置引擎，避免 trace→prompt、gate 结论与 reflection meta 静默丢失。 |
| **反思 gate 与输出字段（V132-H-4）** | `ReflectionOutput` 新增 `gate`、`trace_used`、`retrieval_traces`（经模型转换/HTTP API 不再丢失）；`enforce` 在真实配对结论拒绝时仅阻断 gate 管辖的知识写入（insights/preferences 仍消费），`get_gate_paired_samples()` 作为显式 store 接口在无真实前后样本时返回 `None`，reflection `meta` 持久化 `gate`。 |
| **辅助 FTS 租户作用域（V132-H-2/H-8/M-4）** | 辅助表 FTS（`experience/task/research/notes/transcripts`）严格 `user_id=` 过滤（不再共享 `default`），project/profile 精确匹配；transcripts 在 FTS 不足时合并 LIKE 补充命中并保持严格 project 过滤；task/research/notes FTS 暴露 `origin_platform`/`origin_client`。 |
| **任务历史去重与 notes 检索（V132-H-3/M-3）** | `task_history` 合并按原始 `task_id` 去重（不再出现 FTS+legacy 重复注入）；`requires_research` 时接入 research notes 检索与评分（`notes` 来源）。 |
| **Hook 脱敏与捕获（V132-H-5/H-6/M-7）** | 脱敏覆盖 JSON/转义 JSON 键、`Authorization: Basic`、转义引号及文本块，同时保留非敏感标识符（`max_tokens`、`token_count`、`tokenizer`、`input_tokens`、`token_limit`）；`_store_messages` / Hermes 写入前脱敏；transcript 合并保留合法重复短消息；hook 配置读取 per-agent `agent.cfg`。 |
| **写路径（V132-H-7）** | `save_knowledge_batch` 拒绝同批次跨用户重复 id，并返回真实写入行数（同用户重复折叠，后者胜出）。 |
| **RL / LLM / 近重复（V132-M-1/M-2/M-6）** | `_maybe_verify_improvement` 的 observed 计数受 hit-history 窗口上下界约束（`>= 最早 AND <= 最新`），回归测试直接断言传入的 observed；`near_dup._tokens` 过滤停用词；`LLMClient` 尊重显式 `0` 数值配置并在熔断冷却结束后半开重置。 |

### 新增配置键

- `llm.retry_attempts`（3）、`llm.retry_base_sleep`（0.5）、`llm.retry_max_sleep`（30.0）、`llm.circuit_fail_threshold`（5）、`llm.circuit_cooldown_s`（30.0）
- `reflection.gate_mode`（`shadow`）、`reflection.gate_enforce`（`false`）、`reflection.min_confidence`（0.65）
- `retrieval.near_dup.enabled`（`true`）、`retrieval.near_dup.similarity_threshold`（0.90）、`retrieval.fts_all_tables`（`true`）、`retrieval.fts_trigram_enabled`（`true`）
- `hooks.capture_transcript`（`true`）、`hooks.redact_secrets`（`true`）、`hooks.transcript_max_messages`（200）

### 实测与回归

- 全量测试：**328 passed**（基线 304 + 新增 `tests/test_v132.py` 24 例）；`test_storage.py` 中 `TestKnowledgeFtsUpdateTrigger` 适配双索引触发器计数（17 vs 单索引 9）。
- 吞吐验证（临时 DB，80 篇约 10 块/篇长文档，无 LLM）：前半段 avg 13.2ms → 后半段 avg 18.2ms，**比值 1.38×**（原分块写入衰减 ~11×）。
- 向后兼容：`retrieval.engine=legacy` / `fts_all_tables=false` / `near_dup.enabled=false` / `hooks.capture_transcript=false` 均可单独回退；`PRAGMA user_version` 保持 15。

## v1.3.1 — 反射闸门修复、离线重放与 RL 可观测性 (2026-12-11)

补丁版本。无 schema 迁移。测试 **294 → 304**。

### 修复

| 领域 | 改动 |
|------|------|
| **反射闸门会丢弃反射结果** | 准入闸门在证据窗口为空时提前 `return`，跳过了下面整个「消费反射」代码块。于是开启 `reflection.gate_enabled` 后，反射会**消失**——不做语义合并、不更新偏好、不落盘，而不只是「拒绝准入新知识」。现在「拒绝准入」与「丢弃结果」是两个独立决定。该回归测试已做变异验证：把旧的提前返回加回去会立即变红 |

### 自我学习

| 领域 | 改动 |
|------|------|
| **离线重放** | `RLWeightOptimizer.replay()` / `compare_replays()` 在一次性实例上重放反馈日志，因此扫描 `learning_rate` / `decay_factor` 不会污染在线策略。真实更新路径会调用 `snapshot_policy()`、推进 LR/探索调度并写入 per-user 历史；在共享实例上重放，破坏的正是它本来要测量的轨迹 |
| **RL 可观测性** | `/metrics` 新增 `echomind_rl_weight`（各维权重）、`echomind_rl_update_count`、`echomind_rl_divergence` 与 `echomind_hit_rate`。此前「学习在进步还是在震荡」在进程外完全不可观测 |

### 文档

- 两份 CHANGELOG 与两篇读路径文章均补上 Core9 全量表（9 个数据集、1,945 条查询）。两列都是分别从发布 tag 的 `git archive` 跑出的冻结基线，因此差异只来自产品代码。
- 记录三项此前未披露的缺口：近重复精度退化（0.5984 → 0.8197，作为召回/精度的权衡接受，并附因果证据——关闭 FTS 可回到 0.5861 但 nDCG@10 从 0.9745 降到 0.8744，倒数排名融合经验证为 0.8238 因而被否证）、弃答从未被端到端度量（`abstention_failure_rate` 在 v1.2.22 与 v1.3.0 都是 1.0000）、以及未截断 LongMemEval 输入下分块写入吞吐衰减约 11 倍（每条约 9.5 块）。

## v1.3.0 — 读路径、分块与证据信号 (2026-12-09)

次版本。Schema 迁移 v13 → v15。测试 201 → **294**。

### 核心改动

| 领域 | 改动 |
|------|------|
| **DB 侧读路径** | FTS5/BM25 知识检索（external-content + 触发器）、user/project/profile 作用域过滤、tag 下推、legacy 回退与中文 DB n-gram 回退 |
| **分块** | 长知识先分块后存储（代码块保护），带 `parent_id/chunk_index/chunk_total`；parent 级去重；旧 2k/4k 前缀识别避免重复行 |
| **证据信号** | `retrieve` 返回 `evidence`（sufficiency/coverage/abstain_recommended/reason/support_ids）；HTTP、MCP、`main.py`、Hermes 均暴露；QA harness 可选 verifier |
| **性能** | 生命周期 sweep 移出读热路径（按用户节流 + cognitive_pos 批量更新）；默认 hot cache 500/context 20。BEIR p95 76.7ms、LOCOMO 56.6ms、PerLTQA 33.4ms |
| **可观测** | `/ready`、`/metrics`（物理表 + FTS 行数）、request-id 关联、鉴权就绪检查 |
| **运维** | `echomind reindex --rechunk` 处理旧长文；partial/failed 状态与可重入 |

### 实测结果（OSS，v1.2.22 → v1.3.0）

| 指标 | v1.2.22 | v1.3.0 |
|---|---:|---:|
| memory_native R@10 | 0.4287 | **0.7030** |
| memory_native nDCG@10 | 0.3082 | **0.5891** |
| QA-Acc（holdout） | 0.4935 | **0.6130** |
| Answer F1 | 0.3125 | **0.3833** |
| AnswerRate | 0.6174 | **0.7087** |
| BEIR p95 | ~110ms | **76.7ms** |
| startup（生产 venv 中位数；目标 <2.5s） | 4–6s | **~1.9s** |

#### Core9 全套（9 个数据集 × 1,945 条查询）

上表的 `memory_native` 只覆盖一个能力层；下表是 Core9 全部九个数据集的汇总
（recall/nDCG/hit 在 1,578 条带 gold 的查询上计算，其余为负样本或弃答用例）。
两列均为**分别从发布 tag 的 `git archive` 跑出的冻结基线**
（`oss-v1.2.22-r0.5`、`oss-v1.3.0-final-r0.5`），因此差异只来自产品代码。

| 指标 | v1.2.22 | v1.3.0 | Δ |
|---|---:|---:|---:|
| recall@10 | 0.6006 | **0.7912** | +0.1906 |
| nDCG@10 | 0.4279 | **0.6610** | +0.2331 |
| MRR | 0.3885 | **0.6400** | +0.2515 |
| hit@10 | 0.6569 | **0.8447** | +0.1877 |
| long-gold recall@10 | 0.5582 | **0.9021** | +0.3439 |
| answer_support@5 | 0.4550 | 0.4769 | +0.0218 |
| 近重复误排为第一 | 0.5984 | 0.8197 | **+0.2213（变差）** |

各数据集 recall@10 提升：BEIR 0.3141 → 0.6453（+105%）、LongMemEval
0.4537 → 0.8218（+81%）、PerLTQA 0.5352 → 0.8303（+55%）、LOCOMO 0.2970 →
0.4569（+54%）、RULER-NIAH 0.5000 → 0.7667（+53%）。

近重复那一行是**真实权衡，不是噪声**：同一个 400 条 QQP+PAWS 集合、同样 244 条
负样本、两侧都是确定性切分。对这 244 对做配对 Wilcoxon 检验得 p < 1e-4、均值
偏移 −0.234；把同一个 tag 用 `retrieval.engine=legacy` 跑，该比率回到 **0.5861**，
但 nDCG@10 降至 0.8744。根因在**候选生成**而非结果融合：BM25 按字面重叠排序，
字面接近但语义无关的近重复项会压过正确条目。先前"两路候选未经归一化即合并导致
排序失真"的假设已用倒数排名融合验证——该比率留在 0.8238，在噪声范围内
等于没变。弥补这一缺口需要近重复抑制，属 v1.4 范畴。

**启动目标调整（<1.5s → <2.5s）：** 对 v1.3.0 工作树在生产 venv 做 7 次冷启动，测试机中位数约 1.9s、最大约 2.1s。剩余时间来自固定的进程启动底噪——Python/插件导入、配置解析、SQLite 打开/迁移/PRAGMA 与 FTS 就绪——不是检索本身，因此 <1.5s 在不更换运行时/打包模型时不可达。<2.5s 仍能拒绝 v1.2.22 的 4–6s 回归，并为较慢机器留出余量。基准中的 `startup_ms` 含 harness 启动开销，单独报告，不作为发布门禁。

### Known gap（已接受，v1.3.1 跟踪）

- **近重复精度**：Core9 的「近重复误排为第一」从 0.5984 升至 **0.8197**（越低越好）。与上面的召回提升一并接受，而不是静默略去：关闭 FTS 可回到 0.5861，但在同一集合上 nDCG@10 会从 0.9745 降至 0.8744。正解（在候选生成阶段做近重复抑制）属 v1.4。
- **弃答**：v1.3.1 首次真正度量（见下）。在此之前，基准把弃答判定为“结果列表是否为空”，而产品任何版本都不返回空列表，因此 `abstention_failure_rate` 在 v1.2.22 与 v1.3.0 **恒为 1.0000**，不携带任何信息。现在读取 `evidence.abstain_recommended` 后，信号在不同数据集间分化明显：FEVER+VITAMINC 在 **8/55** 道不可答问题上弃答（0.1455），而 SQuAD2 为 **0/68**——后者是真实能力缺口，不是度量缺口。
- **分块写入吞吐**：关闭构建期截断（`clip_chars=100000`）后，LongMemEval 每条被切成 **约 9.5 块**（2,250 个 parent → 21,400 行，块均 1,097 字符，库 215MB），且 ingest 吞吐从前半段到后半段衰减约 **11 倍**。Core9 未触发，因为其 LongMemEval 输入仍按 2k 构建（每条一块）。推荐长文档部署前需先做 profiling。
- **OverAnswer**：目标为 ≤0.20；v1.3.0 产品 evidence 值 **0.2778**（SQuAD2 bench verifier 0.2121）。发布决定：作为显式 known gap 接受，不静默放宽；answer-shape/更强 verifier 放 v1.3.1。
- **Full-LME**：Core9 的 LongMemEval 仍按 2k 构建；10 题 full-content 子集 R@10 **0.8 vs 0.4**（v1.2.22），但完整 LongMemEval 未在可用窗口内跑完。
- **覆盖**：FTS 主要覆盖 knowledge；experience/task 仍走 legacy。context 仍为整段 JSON。冲突/版本链仍是 v1.4。

### 破坏性/行为变更

- `/health` 改为仅 liveness，不再返回 `db` 或 `version`；就绪元数据请使用 `/ready`。这是公开健康检查契约的变化。
- 当 `server.api_key` 是未解析的 `${VAR}` 引用时，服务现在 fail-closed：受保护 API/MCP/hook 路由返回 **401**，`/ready` 返回 **503** + `auth_misconfigured`，`/docs`、`/redoc`、`/openapi.json` 返回 **404**。显式空 key 仍然表示关闭鉴权。

### 迁移/兼容

- 迁移 v13 新增 chunk 列与作用域索引；迁移 v14 将库内时间戳归一为单一格式（只改 SQLite 能解析的值，非法历史值原样保留）；迁移 v15 为 `ORDER BY` 列与归一化作用域谓词补索引。三者均为增量且幂等，无破坏性迁移。FTS 仍为 external-content，可幂等重建/回填。
- `retrieval.engine=legacy` 可回退；无 FTS5 的 SQLite 回退到 DB LIKE/legacy。
- 旧长文不自动重分块，需显式执行 `reindex --rechunk`。
- 已对照 Hermes v0.23.3、Claude Code 2.1.331、OpenCode 1.19.6（OpenCode 2.x V2 路径待运行时验证）。

### 后续缺陷修复

对 v1.3.0 读路径的独立审计发现了一批基准测试**测不出来**的缺陷——它们不降低指标，只是静默地降级行为。下表各项已在后续修复提交中完成；存储层每一项都先在临时库上复现，并由一条"在未修复代码上会失败"的回归测试覆盖。Schema 迁移 **v14** 归一化时间戳格式，**v15** 新增索引；迁移 14 会先检查目标列是否存在，因此从 v1.2.22 升级、且 `user_memory` 早于 `created_at` 的库会跳过这一条 UPDATE，而不是中止整个升级。两条迁移均在打开数据库时幂等应用。

| 领域 | 改动 |
|------|------|
| **事务作用域** | `transaction()` 不再依赖进程级全局状态：批次标志改为线程本地，同线程复用外层事务，嵌套帮手既不会提前提交、也不会回滚调用方的批次 |
| **反射持久化作用域** | 反射派生的知识写入源记录的 project/profile，不再落入 default 共享桶——一次带作用域的会话产生的反思过去会变成全局可见 |
| **删除原子性** | `delete_memory`、`delete_user_memories`、`delete_expired` 的多表级联放进同一个事务——中途失败过去会留下"用户数据删了一半"且无法回滚 |
| **TTL 清理安全** | `_expired()` 只在时间戳**能解析且确实早于** cutoff 时判定过期。解析不了的值（历史脏数据、被截断的 ISO 串、手改的行）改为保留，不再被硬删 |
| **读路径加锁** | 所有 loader 与检索入口都取存储锁；此前读操作共享受连接却无锁，并发下可能 `recursive use of cursors not allowed` 或读到撕裂数据 |
| **加载上限** | `load_research_notes` 是唯一没有 `LIMIT` 的 loader，会整表读出；现与其它 loader 一样受 `storage.load_limit` 约束 |
| **作用域索引** | 迁移 v15 新增 `idx_context_updated`、`idx_transcripts_updated`、`idx_evolution_created`、`idx_context_user_updated`、`idx_transcripts_user_updated`、`idx_knowledge_scope_norm`。按 `updated_at` 排序（并按 user/profile 过滤）不再付全表扫 + temp B-tree 的代价 |
| **作用域谓词** | 租户/项目/profile 谓词原为 OR 链（`user_id = ? OR user_id = 'default'`、`project = ? OR project IS NULL OR project = ''`），SQLite 对 OR 链只能用到索引首列。现改为归一值上的 `IN`——结果集完全相同（由 216 种组合的差分测试验证），但可 seek |
| **词法兜底** | `search_knowledge_like` 不再把 `LIKE` 模式求值两遍（第二遍 OR 链其实没筛掉任何行，因为评分已要求至少命中一个词）；无 scope 参数时也一定生成合法 SQL |
| **FTS 更新触发器** | knowledge 的 FTS 触发器改为 `AFTER UPDATE OF content, id, user_id, project, profile, tags` + `WHEN old IS NOT new` 守卫。生命周期写入（`trust_score`、`access_count`、`last_access_at`）过去每次 retrieve 都触发，对未变的文本每行重建两次索引 |
| **配置健壮性** | 配置根节点或某个段落不是映射时，构造与 `get_section()` 都不再崩；非法段落回落到文档默认值（`storage: [1,2,3]` 与 `retrieval: "oops"` 均可正常加载） |
| **旧库迁移升级** | 迁移 14 在发出时间戳归一化 `UPDATE` 前先检查表/列是否存在。v1.2.22 中由旧复合主键重建产生的 `user_memory` 没有 `created_at`；该条语句会被跳过，而不是中止整个升级。已用阶段 0 的 v1.2.22 备份副本（`user_version=12`）验证：升级到 v15、行数全部保留，且没有凭空补出时间戳列 |
| **鉴权 fail-closed** | 鉴权改为三态：显式空 key = 关闭；字面量或可解析 key = 开启；`${VAR}` 引用解析为空 = `misconfigured`。后者下所有受保护 API/MCP/hook 路由返回 401，`/ready` 返回 503 + `auth_misconfigured`，密钥比较使用 `hmac.compare_digest`。变量名拼错不再会静默关闭鉴权 |
| **liveness 与文档暴露** | `/health` 仅保留 liveness（`status`、`storage`），不再泄露数据库文件名或版本。鉴权开启或配置错误时，FastAPI 的 `/docs`、`/redoc`、`/openapi.json` 返回 404；仅显式无鉴权模式可用 |
| **批量语义评分** | `_batch_score_inner` 现在按 `[i] score` 标签逐项落位；没有标签时接受空格分隔回复；标签/数量不匹配时逐条回退，不再静默补零或把提示词序号当分数 |
| **权重加载** | `load_weights_for_user` 将数值钳制到 `_WEIGHT_SPEC`，非有限/非数值回落到默认值，并投影到可行域（总和=1、每维在范围内）。`relevance=99 / recency=-5` 这类损坏行不再能让相关度反向打分 |
| **fallback 反射提示词** | 中英文 `reflect` 模板补上必填 `confidence`（0.0–1.0），`ReflectionOutput.confidence` 为旧调用方提供 0.7 安全默认值 |
| **测试** | v1.3.0 发布提交收集 280 个测试；本轮修复后为 **294 passed**。新增覆盖鉴权三态、旧 `user_memory` 的 v13 迁移升级、标签配对批量评分、反射提示词/模型 confidence、权重钳制与归一化、鉴权下隐藏 docs。`tests/test_storage.py` 仍为 57 例（删除原子性、TTL 安全、11 个读入口的持锁验证、loader 上限、`EXPLAIN QUERY PLAN` 索引断言、216 组合作用域差分、用 `conn.total_changes` 验证 FTS 触发器是否触发） |

### 已复现但**尚未修复**的缺陷

以下各项已用可运行脚本确认，目前仍为开放状态，避免把本次审计误读为一次完整修复。

| 项 | 实际行为 |
|---|---|
| **重试策略** | 永久性 4xx 仍以固定退避重试三次，且忽略 `Retry-After` |

---

## v1.2.22 — 可配置规模上限 + 注入/删除加固 (2026-12-02)

运维加固补丁。无 schema 迁移。测试 194 → 201。
本版有意改变两个默认值与一个 API 契约，见下方“破坏性/行为变更”。

### 服务端

| 领域 | 改动 |
|------|------|
| **镜像上限可配置** | `retrieval.max_items`（默认 **20,000**，旧值 5,000）控制 knowledge/experience/task 的内存镜像；驱逐改为 warning，不再静默 |
| **启动加载上限可配置** | `storage.load_limit`（默认 **20,000**，旧值 5,000）限制 `load_*` 镜像加载；超出部分仍可由 DB 侧查询 |
| **内容截断可配置** | `storage.max_content_chars`（默认 **4,000**，旧值 2,000）替换 `store()` 与 `add_research_note()` 的硬编码截断；截断写 debug 日志 |
| **注入加固** | `context_block` 在自身 `echomind-memory` 之外，新增中和 `system/assistant/user/tool/developer/instruction(s)` 控制标签；普通标记（如 `<div>`）保留 |
| **删除确认** | `POST /api/memory/delete-user` 要求 `confirm` 与 `user_id` 完全一致；缺失/不匹配返回 400 |
| **RL 回归覆盖** | B1/B2 已在 v1.2.10 修复（映射 + top-level trust 优先）；本版补 research/context 映射回归断言 |
| **测试** | 新增配置/上限/截断/控制标签/删除确认测试（194 → 201） |

### 破坏性/行为变更

- `delete-user` 调用方**必须**传 `confirm=<user_id>`；旧客户端会收到 400。
- 镜像上限/加载上限/内容截断默认值提高；长内容或大规模单进程部署的 RSS/启动/DB 体积可能增加。可通过新配置键恢复 5,000/2,000。
- 2,000 → 4,000 不是长会话的根治：LongMemEval 单 session 可超 28k 字符，chunking/DB 侧检索在 v1.3。

### 兼容性

- 已对照 Hermes v0.23.3、Claude Code 2.1.331、OpenCode 1.19.6。
- **迁移：** 无。

---

## v1.2.21 — Claude Code 与 OpenCode 自动记忆 (2026-11-12)

在现有 MCP 工具面之上，为 Claude Code 与 OpenCode 增加自动召回/落库集成。无 schema 迁移。测试 171 → 194。

### 服务端

| 领域 | 改动 |
|------|------|
| **Hook 端点** | 新增 fail-open 的 `POST /api/hooks/claude` 与 `POST /api/hooks/opencode`，复用 `retrieve_for_task` / `store`；任何异常都不向客户端抛出，接受非对象 JSON 请求体；配置鉴权时要求 `X-API-Key` |
| **上下文限长** | 新增 `core/context_block.py`，输出事实化的 `<echomind-memory>` 块，硬上限由 `hooks.max_context_chars` 控制（默认 8000；Claude 自身上限 10000）。注入前记忆文本会被转义（自身标签、ANSI、双向控制符）并去重 |
| **会话简报** | `MainMemoryAgent.memory_briefing()` 组合用户偏好、高价值知识与近期经验；知识与经验均按 `project` 过滤，失败经验带标记 |
| **幂等落库** | 按最近消息窗口生成轮次指纹，配合 `SqliteStore.context_exists()` 去重 Stop/SessionEnd；OpenCode 的 idle 与 compaction 共用「最后一条消息 id」作为轮次键。只存 user/assistant 文本（丢弃工具输出与 system 行，排除 sidechain 行） |
| **不污染记忆** | Hook 落库使用传输层 `platform="http"`、`origin_client` = `claude-code`/`opencode`；不生成成功经验、不把轮次标记为 completed、不从助手文本推断用户偏好 |
| **身份映射** | `project` = 显式字段 → `hooks.project` → `ECHOMIND_HOOK_PROJECT` → `basename(cwd)`；user/profile 默认取配置。HTTP 端点支持身份 header |

### 客户端插件

| 客户端 | 改动 |
|--------|------|
| **Claude Code（2.1.x）** | 新增 `integrations/claude-code/`：`.claude-plugin/plugin.json`、`.mcp.json`、`hooks/hooks.json`、标准库 Hook 脚本与 skill。五个事件统一走同一脚本，因此 `ECHOMIND_URL` 与 `ECHOMIND_HOOK_USER/PROFILE/PROJECT` 对所有事件生效；召回上限 3 秒 |
| **OpenCode（1.19.x）** | 新增 V1 插件 `integrations/opencode/echomind-memory/`。安装键为单数 `plugin` 数组；防御性的 `setup(ctx)` V2 路径在 1.19.x 上保持惰性（该版本不含 V2 插件 API）。召回上限 2 秒，idle 只发送新消息，失败每分钟最多告警一次 |
| **保留 MCP** | 两个集成均保留全部 8 个 `echomind_*` 工具；MCP 可选 header 传 `ECHOMIND_API_KEY` |

### 文档 / 测试

- 新增 `docs/INTEGRATIONS.md` / `INTEGRATIONS.zh-CN.md` 与 `docs/PRIVACY.md`，并作为博客文章发布（`blog/echomind-client-integrations-article[-en].md`）；文档与文章同时收录 Hermes v0.23.1 原生集成作为对照。
- `docs/API*.md` 记录两个 Hook 端点；README/INSTALL 列出插件与博客入口。
- `echomind_config.yaml` / `config.example.yaml` 增加 `hooks:` 段。
- 新增 19 项 Hook 测试（上下文限长、注入转义、去重、按 project 过滤的简报、Claude/OpenCode 处理、最近消息窗口指纹、幂等落库与失败后重试、OpenCode idle/compaction 去重、落库副作用、项目映射、fail-open、`context_exists`）。

### 审计修复（并入 v1.2.21）

- **注入**：召回的记忆无法再闭合 `<echomind-memory>` 块（标签、ANSI 转义与双向控制符被中和，重复条目被丢弃）。
- **重试安全**：Hook 落库失败会释放进程内去重标记，SessionEnd/PreCompact 可重试该轮。
- **轮次身份**：指纹改为对最近消息窗口整体哈希，不再只取最后一条助手回复；相同结尾的轮次不再被误判为重复。
- **OpenCode 压缩**：compaction 与 `session.idle` 共用「最后一条消息 id」轮次键，去重生效，不再写出第二行上下文。
- **项目隔离**：`memory_briefing` 的经验检索按 project 过滤；OpenCode 不再用自动推导的 basename 覆盖服务端 `hooks.project`。
- **溯源**：Hook 写入 `platform="http"`、`origin_client` = 客户端。
- **验证**：补充注入转义、去重、指纹、失败重试、compaction/idle 去重、落库副作用与项目过滤的测试。

**安装验证修复（2026-11-13）：** Hook 路由改用 `Body(...)` 绑定 JSON 请求体（此前的 `Any` 签名让 FastAPI 把 payload 当查询参数，返回 422）；OpenCode 1.19.x 的 V1 加载器改由根 `index.ts` 加载（实现移出 `src/`，`package.json` exports 同步更新）；`plugin.yaml` 声明带上限的 `python_dependencies`，Hermes 因此为进程内 provider 安装 numpy/PyYAML。OpenCode 插件不再把预期的 V1 回退显示为 TUI toast；诊断仅写 debug 日志（`ECHOMIND_DEBUG=1`），`ECHOMIND_TOAST=1` 时真实故障最多每 10 分钟显示一次 2 秒 toast。

**后续审计修复（2026-11-24）：** 知识召回改为用户/项目维度而非会话维度（移除 `session_id` 过滤，恢复跨会话召回——已实测：一个会话中存储的事实可在新会话召回）。Hook 召回不再因跨来源软惩罚被降权，同时 Hook 写入仍保留客户端 `origin_client` 溯源。Claude 落库事件只持久化最后一条 user/assistant 对，消除每轮重叠窗口导致的 `context_memory` 膨胀；OpenCode 的 `unseenMessages` 在消息滑出窗口时回退为最后两条，不再全量重存。新增 4 项回归：跨会话召回、传输无关召回、末轮对落库、路由级 JSON 请求体绑定。

**兼容性：** 已对照当前智能体验证 — Hermes v0.23.3（`agent/memory_provider.py` 与 v0.23.1 逐字节一致）、Claude Code 2.1.331、OpenCode 1.19.6（V1 已运行时验证）。V2 插件路径面向 OpenCode 2.x（V2 GA，`@opencode/plugin` 2.4.x），待运行时验证。
**迁移：** 无。

---

## v1.2.20 — 适配 Hermes v0.23.1 + 审计缺陷修复 (2026-11-11)

适配 **Hermes v0.23.1** 的 `MemoryProvider` 契约，并修完独立审计发现的全部缺陷。无 schema 迁移。测试 141 → 171，全绿（含后续审计回归）。

### Hermes v0.23.1 适配

| 领域 | 改动 |
|------|------|
| **多路复用隔离（#140058）** | provider 持有**每实例 `ConfigManager`**，每个 `MainMemoryAgent` 持有**按自身配置构建的独立 `LLMClient`**。此前进程级 ConfigManager/LLM 单例 + `set_runtime()` 会让多 profile gateway 中一个 profile 的 LLM endpoint/api_key 覆盖另一个。新增 `new_llm_client()` 返回新实例，`get_llm_client(config=…)` 不再改动全局单例 |
| **Provider 基类** | `EchomindMemoryProvider` 在可导入时继承 `agent.memory_provider.MemoryProvider`（不可导入则回退 `object`），同时兼容默认 `in_process` 加载与 `plugins.isolation: host`（父进程以 `MemoryProvider` 子类代理） |
| **后台上下文** | 自动反思改走注入的 `thread_spawner`；Hermes provider 传入 `spawn_context_thread`，保留 profile 的 `HERMES_HOME`/secret contextvars（其它端退回普通线程） |
| **可选钩子** | 新增 `recall_status()`（上次 prefetch 条数）、`identity_signature()`（user/profile/project/db_path）、`unavailable_reason()` |
| **身份溯源** | `turn_author`、`user_id_alt`、`gateway_session_key`、`chat_*` 写入 provenance envelope（`author`/`identity` 增量键）——**不**重绑身份 |
| **配置 schema** | `get_config_schema` 增加 `type`；`save_config` 写入真实 `db.path`（原为无效的 `storage.db_path`） |

### 安全

- **API key 走环境变量**：Hermes v0.23 `memory setup` 把 secret 写入 `.env`（`ECHOMIND_API_KEY`）而非 `server.api_key`。`verify_api_key` 与 MCP 网关现在回退读取 `ECHOMIND_API_KEY`/`ECHOMIND_API_TOKEN`，`server.api_key` 支持 `${ENV}` 展开（`config_manager.expand_env_value`）。此前密钥被静默忽略、HTTP 认证处于关闭状态。

### 缺陷修复

| ID | 修复 |
|----|------|
| P1-1 | 知识检索候选集并入共享 `"default"` 租户——用户一旦有自己的条目，全局知识就检索不到 |
| P1-2 | `delete-user` / `cleanup` 现在同步清理内存 agent（reset + reload）；此前已删记忆重启前仍可检索 |
| P1-3 | 反思 >8 条洞见不再被拒绝：关键词路径最多产出 8 条，coercion 前 sanitizer 截取前 8 条（模型 64 上限仅为校验容差），因此已落库的反思不会再被报告为失败并退回配额 |
| P1-4 | `echomind-cli write` 现在把偏好/经验落库（此前仅内存，退出即丢） |
| P2-1 | `create_task` 使用 `task_status`，不再恒为 `pending` |
| P2-2 | 原始 `task_id` 存入 task metadata 并在重载时还原（last-access 不再二次哈希） |
| P2-3/P2-9 | 加载时把知识的 `access_count`、`trust_score` 列回填到内存 metadata |
| P2-4 | 检索 trace 使用独立的会话级键，不再与轮次 context 冲突 |
| P2-5 | 自反思 C2 不再因标量增长键崩溃（此前分数封顶 3/4） |
| P2-6 | `db.path`、`db.pragmas` 生效；`retrieval.experience_limit` / `experience_min_success_rate_initial` 接入；移除无效的 `relevance_multiplier` / `preference_score_boost` / `experience_min_success_rate_final` |
| P2-7 | 内存 store 迭代前取快照（并发 `store()` 不再触发 "dictionary changed size"） |
| P2-8 | 新增 `extract_knowledge` 开关：Hermes `sync_turn` 不再把每条 assistant 回复落成知识（显式 store 默认仍为 `True`） |
| P2-10 | `_TransactionContext.__enter__` 在 `BEGIN` 失败时释放锁 |
| P3-* | habits 非法 JSON 默认 `{}`；`_parse_score` 数字边界；transcript summary 持久化 `user_id`；delete-user 传递 `profile`；`_retrieve` 遵循 profile；习惯推断改用本地小时；增长查询用 `julianday`；MCP schema 默认值对齐 |


### 后续审计修复（同一版本）

对 v1.2.20 初始提交的第二轮修复；编号加 `F` 前缀，以区别于上表。

| 编号 | 修复 |
|------|------|
| F-P1-1 | `echomind-cli write` 不再双重嵌套偏好：改为传扁平 payload + `platform="code_cli"`，且 `save_user` 的无 platform 分支会整体采纳已嵌套输入而不再二次包裹（此前写成 `{"_default": {"_default": …}}`，所有偏好对 `_extract_platform_prefs` 不可见） |
| F-P1-2 | `search_context` 排除 `messages=[]` 的 trace 行；trace 键在有 session_id 时按会话收敛。此前新写入的 trace 行在 `updated_at` 排序上恒优先于上一轮对话行，固定占用 `context_limit=2` 中的一个配额（真实上下文召回减半），且每轮新增一行 |
| F-P1-3 | Hermes LLM 自动同步适配 v0.23.1 schema：`model.default` / `model.base_url` / `model.provider` 及 `providers.<name>.{api\|base_url,api_key,model}`，展开 `${ENV}`，并对非 OpenAI 兼容 provider 记 warning 后跳过。此前永远读不到 `model.default`，`${VAR}` 端点原样写入（每次调用 MissingSchema + 3 次重试退避） |
| F-P2-1 | `POST /api/config/reload` 与 `/api/config/parameter` 现在调用 `memory_agent.refresh_config()`。v1.2.20 引入的按 agent 独立 LLM client 从未被重建，`llm.*` 热更新实际需重启 |
| F-P2-2 | 从 `FALLBACK_CONFIG` 与示例配置中移除真正无效的 `retrieval.experience_top_k` / `experience_min_success_rate_final` / `preference_score_boost` / `relevance_multiplier`；并注明 `experience_min_success_rate_initial` 是开关（>0.5 丢弃失败经验）而非"成功率" |
| F-P2-3 | trace 行收敛为每会话一条，且不再占用上下文召回配额；trace 仍为只写证据（暂无消费者，已注明） |
| F-P2-4 | `save_config` 在 `db:` 为标量时不再整体保存失败；写入的文件（含 `server.api_key`）权限改为 0600，目录按属主私有创建；`backup_paths` 读取配置的 `db.path` |
| F-P2-5 | `identity_signature()` 在未初始化实例上返回配置派生值（此前是常量，gateway 的缓存失效钩子永远不触发） |
| F-P2-6 | delete-user/cleanup 的 reset+reload 在 `_reload_lock` 下串行，并在重载后恢复 RL 活动用户游标（此前会被 `_load_from_db` 改成首个找到的用户） |
| F-P2-7 | fallback 反思引擎在阈值比较前把 `confidence` 强制转为 float，并规范化标量列表字段，与 native 引擎一致。字符串置信度此前抛 TypeError，导致整段 LLM 反思静默降级为关键词 |
| F-P2-8 | `_get_llm_client` 用 warning 记录失败且不再永久缓存失败结果；`_resolve_api_key` 容忍 YAML null；`_resolve_endpoint` 展开 `${ENV}`；`chat()` 对非 http(s) 端点快速失败，不再为必错的 schema 错误重试 |
| F-P2-9 | 明确 sanitizer 保留前 8 条 insight 是设计契约（模型的 64 上限仅为校验容差），而非此前的">8 条不丢弃"表述 |
| F-P3 | `_parse_score("10.5")` 返回 1.0（截断）而非 0.0；MCP `_safe_bool`（字符串 `"false"` 不再为真）；经验淘汰清理 `_summary_index`；`_search`/`_retrieve` 在非主上下文拒绝返回误导性结果；`initialize()` 重入时关闭旧 agent；每实例配置解析 `default_user`；删除模块级 LLM 死代码；补 `adapters/__init__.py` 结尾换行 |

**行为说明：** `retrieval.experience_min_success_rate_initial`（默认 0.7）现在真正生效并且是一个**开关**：>0.5 丢弃失败经验；设为 0.5（或更低）则保留。Hermes 每轮路径传 `extract_knowledge=false`。**迁移：** 无。

---

## v1.2.19 — Trace、归因、Fingerprint 与配对门 (2026-10-15)

落地论文[arXiv:2608.24876](https://arxiv.org/abs/2608.24876)中价值最高的四项吸收，基于 v1.2.18 模块布局——把反思从"总结"升级为"归因"，让知识更新有配对证据门。

| 领域 | 改动 |
|------|------|
| **结构化检索 trace（迁移 v12）** | `context_memory` 增加 `trace` 列（schema `trace-v1`：query / `retrieved[]`（id+source+importance）/ 各源计数 / 捕获时间）。`retrieve_for_task` 组装并持久化——复用聚合检索字典，零额外扫描——使反思层可**归因**失败到记忆组件（Recuris 实证：无 trace 定位率 13.0%，有 trace 64.8%）。`save_context_trace` 只更新 trace 不重写消息；旧行保持 `trace='{}'` |
| **组件归因反思** | `ReflectionOutput` 增加 `primary_owner`（knowledge/experience/task/context/user/research/none）与 `failure_type`（knowledge_gap/invocation_miss/none），默认 `""`——向后兼容。归一化收敛在 `ReflectiveAgent._normalize_attribution`，**覆盖双引擎的唯一单点**（native 引擎直接返回 `ReflectionOutput`，此前绕过 fallback 的归一化——已验证）。keyword 路径输出启发式默认并标注 `attribution:"heuristic"`。中英 `reflect` prompt 增加归因要求并显式弃权（不确定用 "none"——不把模糊性强行变成归因）。`save_reflection` 把 owner/failure_type 写入 `meta` JSON（无需迁移） |
| **Fingerprint：零观测 ≠ 信号** | `verify_improvement` 接受 `observed_count`——验证窗口内知识条目**从未被检索**（access_count=0）时报 `insufficient`，而非让 decode noise 冒充学习信号；`_maybe_verify_improvement` 提供该计数；`record_feedback` 的 `save_hit` 现在记录 `task_type`（此前恒 `''`——仅按用户统计） |
| **配对门控知识更新** | 新增 `core/learning/paired_gate.py`：`held_out_paired_gate` 以 **item（簇）为单位 bootstrap 而非单样本**（item 内样本相关，重采样会报出虚假过窄的区间），仅当 CI 排除零**且**回归 ≤ `reg_cap` 才 admit，"不显著"**弃权**（弃权是合法结论，不是拒绝——对齐 Recuris"显著有害才拒，弱证据不拒"）。`material` 吸收 dense 分数噪声（0.97 vs 0.95 不翻转回归计数）。经 `reflection.gate_enabled` 接入反思合并（**灰度默认关**），配置 `gate_reg_cap: 1` / `gate_n_boot: 3000` |

**迁移：** v12 首次连接自动执行（幂等 `ADD COLUMN` + 索引）。既有流程无行为变化：trace 记录的是检索本就在做的事；gate 默认关；归因字段默认 `""`。

---

## v1.2.18 — 内部重构：Top-2 大文件拆分 (2026-09-23)

对两个最大模块进行结构性重构。**行为零变化**——全部调用点、导入路径与 DB 迁移经同名委派与重导保留；已通过对拍工具 + 全量测试（74 → 113，全绿）与生产库副本 schema 校验。

| 领域 | 改动 |
|------|------|
| **MainMemoryAgent（2959 → 2578 行）** | 无 self 依赖的叶子助手抽入可独立测试的模块：`core/scoring.py`（`score_base` / `parse_db_ts` / `freshness` / `gspo_cluster` / `diversify_top_k`）与 `core/lang_novelty.py`（`add_core_grams` / `core_term_novelty` / `jaccard_similarity` / `classify_relation`） |
| **模型** | `MemoryRecord` 下沉至 `core/models/memory_record.py`（从 `core.memory_agent` + `core.models` 重导，身份稳定），使 scoring 可引用它而不产生循环导入 |
| **子 Agent（2752 → 2578）** | 抽出依赖 self 的成块逻辑：`core/lifecycle.py`（`MemoryLifecycle`——Active→Stale→Archived + cognitive_pos 迁移）、`core/agents/evolution_agent.py`（`KnowledgeEvolutionAgent`——已知词表缓存 + 关系检测）、`core/agents/entity_agent.py`（`EntityAgent`） |
| **SqliteStore（2370 → 1972 行）** | 抽出静态 schema DDL 与纯行/键助手：`core/storage/schema.py`（`SCHEMA_VERSION` / `_MIGRATIONS` / `_PROFILE_TABLES` / `BASE_SCHEMA_SQL` / `PROFILE_INDEX_SQL`）、`core/storage/keys.py`（`stable_memory_key`）、`core/storage/rows.py`（`_normalize_row` / `_safe_json_loads` / null 默认常量）。DDL 逐字节一致 |
| **测试** | 新增 `tests/test_scoring.py`——39 项单测覆盖此前零覆盖的评分/GSPO/新颖度热点（74 → 113） |

**迁移：** 无——未改动 schema/表/列；DDL 字节、迁移顺序与 `PRAGMA user_version` 语义完全一致（对照真实库副本验证：user_version 11 不变，全部 14 张内存表 + 列一致）。

**兼容性：** 全部公共导入不变（`core.memory_agent.MainMemoryAgent/MemoryRecord`、`core.storage.sqlite_store.SqliteStore/stable_memory_key`、`core.__init__` 重导、`plugin.yaml` 入口）。重构为行为保持型。

---

## v1.2.17 — Review 复核与驱逐/退出加固 (2026-09-23)

对 v1.2.16 基线的后续复核轮。所有已实施的修复均对照真实 SQLite 引擎重验（15 项发现共 48 断言 + store/retrieve/query/delete 全链路冒烟，全部通过）；复核过程中浮出两个潜在数据完整性缺陷并已修复，剩下两项资源管理类发现也已落地。

| 领域 | 改动 |
|------|------|
| **TTL 绑定数缺陷（P1-6 续）** | `delete_expired` 的 `_expired()` 展开成含 **两个** `julianday(datetime('now', ?))` 的 CASE 表达式，但语句只绑定了一个 "-N days" 参数——凡同时具备 `last_access_at` 与 fallback 时间戳列的表（knowledge/experience/task）一旦有行超龄即抛 `ProgrammingError`。占位符改为编号 `?1`，单次绑定即可服务所有分支 |
| **Schema 门控查询（P0-1）** | `_query_rows` 以 `PRAGMA table_info` 门控 profile/project/origin/tags 谓词——此前带 tag 或 profile 的 `query_memory` 会在缺列的表（reflections 无 profile/tags，部分表无 origin_*）上静默跳过整个记忆类型。已验：带 tag 的全类型查询不再跳过任何表 |
| **稀疏标签预过滤复核（P1-1）** | 150 行仅 1 行带 `#audit` 的夹具：OR/AND/大小写/无 tags/全类型全部精确命中（json_valid 守护使遗留非 JSON tags 不会破坏 json_each） |
| **驱逐改延迟回收（P2-5）** | `main.py` call-agent 容量驱逐不再急切调用 `agent.shutdown()`——被逐 agent 可能正在其他线程中被调用；容量驱逐只把 agent 标记待回收，atexit 扫描在不可能再有调用竞态时才关闭。已验：被逐 agent 的 DB 在进程退出前保持打开、退出时被关闭 |
| **atexit join 整体预算（P2-6）** | `_cleanup_call_agents` 现在在**单一 30s 共享截止线**内清扫缓存 agent（每个 agent 分得剩余预算），而不是逐个 join（最多 8 agent × 每个至多 185s）。已验：8 个慢 agent 在 30.00s 内完成；传递给各 agent 的预算按预期递减 |
| **配置回退一致性复核（P0-2、P2-9）** | 隔离配置下：合法的 `batch_size: [7]` 在 `get()` 与 `get_section()` 均读 `[7]`；非法的 `max_daily: -3` 两侧都回退 `[5, 20]`；对同一 key 的运行时覆盖在两侧都生效——两条 API 不再可能读出不同结果 |
| **反思 batch 钳制复核（P1-9、P1-8）** | `_run` 把已抽取 batch 钳制到 `>= min_records`——已验证确定性 `batch_size=5` 抽取产出 `get_recent_episodic(count=6)`，到期反思不会因 sub-min_records 抓取而丢弃。correction 路径传入具体 batch |
| **跨用户状态隔离复核（P1-7）** | 用户 A 的一次 `retrieve_for_task` 不再触碰用户 B 的 memory_states |
| **删除路径复核（P1-2/3/4、P2-8）** | 反思重放幂等（首写胜出）；按 profile 的 `delete_user_memories` 保留其他 profile 的行并级联该 profile 的 context_archive；`delete_expired` 级联 memory_states/evolution/archive 同时保留新鲜行 |
| **反思 knowledge 持久化复核（P1-12）** | `store_reflection_knowledge` 写入租户隔离（`user_id`、`domain=insight`、`origin_client=reflection`）且**重启后仍在**的行，并失效 core-term 缓存（P2-12 重置也一并验证） |

**Migration:** 无。行为说明：(1) 容量驱逐原先立即关闭 DB——现改为推迟到进程退出，避免被逐 agent 的并发调用撞上已关闭连接；内存在进程退出时回收。(2) v1.2.16 中 aged knowledge/experience/task 行在 `delete_expired` 上会抛的 `ProgrammingError` 已消除——部署中在日志见过此类错误的现已修复。

---

## v1.2.16 — 全数据链路审计修复：退出收口、租户隔离、TTL 与完整性 (2026-09-22)

本轮精读记忆全数据链路（存储 → 读取 → 删除 → 适配），跨各层修复 32 项缺陷——反思/退出路径收敛为单一契约，知识/标签/状态机检索做到租户正确，删除级联一致，配置与工具调用的加固消除了静默失败模式。

| 领域 | 改动 |
|------|------|
| **退出收口统一（P0-1、P1-8/9/10/13）** | `MainMemoryAgent.shutdown()` 成为四个入口（main.py atexit、hermes_provider、http lifespan、call-agent 淘汰）的统一退出契约：先冲刷待反思到其记录的 user+profile，再 join 反思线程（上限按 LLM 重试预算 `max(30, 3×timeout+5)` 秒），最后禁持久化。修复：atexit 路径调用 `_trigger_auto_reflection(platform=...)` 缺必填 `user_id` → 每次退出必抛 TypeError 且被静默吞掉；HTTP lifespan 从不 join 反思线程（每次重启丢反思）；固定 30s join 在慢 LLM 重试超 30s 时放弃反思。`store()` 的 correction 与计数路径都改为传入已抽取 batch（`_get_adaptive_batch`），`_run` 把 `batch_size` 钳制到 ≥ `min_records`——batch 与 min_records 相矛盾（约 1/8 反思触发被确定性丢弃）在单一改点闭环 |
| **稀疏标签检索（P1-1）** | tags 此前在 `LIMIT ?` 之后才做 Python 侧过滤——查询稀疏 tag（150 行中只有 1 行）返回空。现把 LIKE 预过滤（`json_each` 元素 + 原始 JSON 串，大小写不敏感）下推进 SQL、在 LIMIT 之前执行，fetch 乘数降至 2× |
| **reflections profile 级删除（P1-3）** | `delete_user_memories` 按 profile 删除时不再误删该用户所有 profile 的 reflections（该表无 profile 列）；profile 级删除跳过它，user 级删除保持全量语义 |
| **删除级联一致性（P1-4、P2-8）** | `delete_expired` 现在与 `delete_memory` 一样级联清理 `memory_states`、`knowledge_evolution`、`context_archive`；HTTP 单条 DELETE 改走 `MainMemoryAgent.delete_memory`，同时从内存快路径（knowledge `_content_index`/store、experience 索引、context/task store）移除——此前删除的记录在重启前仍可被检索 |
| **TTL 时间戳对齐（P1-5、P2-18）** | `delete_expired` 以字符串比较 ISO 与 SQLite 时间戳，与截止日同日的存量 ISO 行被永久漏删；现两侧统一用 `julianday()`，两格式解析一致正确 |
| **状态机扫描隔离（P1-7）** | `_update_memory_states` 的 SELECT 加 `WHERE user_id = ?`（四表）+ `ORDER BY created_at DESC LIMIT ?`——任一用户的检索不再可能归档另一用户的记忆；状态转换批量放入单事务（`_migrate_cognitive_pos` 外置，因其私有 commit） |
| **内存写前镜像（P1-11）** | `store()` 原先在 DB 提交之后才把 knowledge/experience 镜像进内存——内存侧后置失败会留下"DB 已写、内存未镜像"半态并返回 False；现内存镜像在 DB 事务之前完成，副作用链原子化 |
| **反思知识持久化与租户隔离（P1-12、P2-7）** | 反思产出的 insights/knowledge/rules 此前 metadata 缺 `user_id` → 落入共享 "default" 桶（任意用户可检索）且从不持久化、重启即失。`_merge_semantic`/`_procedural` 现携带真实 `user_id`，`store_reflection_knowledge` 以租户维度 id（`md5(user \x00 content)`、metadata 含 user/domain/epistemic 模式）幂等落库（ON CONFLICT: access_count+1），并失效 core-term 缓存 |
| **反思幂等（P1-2）** | `save_reflection` 由 `INSERT OR REPLACE`（同 id 重放整行覆盖）改为 `INSERT OR IGNORE`——首次写入获胜 |
| **检索后内存 last_access 回写（P1-6）** | knowledge/experience 内存条目在检索时同步刷新 `last_access_at` 与 DB 一致——归档状态与 freshness 打分共用一个来源 |
| **配置一致性与打包（P2-9、P2-16）** | `get_section()` 对 schema 无效键改以 `FALLBACK_CONFIG` 值替补（此前 pop → 键 MISSING，与 `get()` 不一致）；bundled keywords/language YAML 先走 `importlib.resources`、再走源码树——pip 安装的 wheel 不再静默退化为空 domain 检测（`package_data` 已含） |
| **RL 并发与守卫（P2-13、P2-14）** | `add_feedback` 的桶交换（`del`+`setdefault`）移入锁内；`_update_weights` 增加 n==0 守卫（直接调空桶不崩 ZeroDivision） |
| **MCP/HTTP 加固（P2-15、P2-10、P2-11、P2-17）** | `turn` 用 `_safe_int` 解析（`"abc"` 不再泄漏 ValueError）；autoreflection/archive 错误响应返回通用 `detail`（不再泄漏路径/SQL）；CORS 允许 DELETE；`main.py` call-agent 缓存上限为 8 并优雅关闭淘汰 |
| **reload 缓存失效（P2-12）** | `refresh_config` 与其它派生缓存一并清空 `research_agent._domain_cache` |

**迁移：** 无——无新表或新列。行为说明：(1) 反思知识现持久化且租户隔离；此前仅驻留内存的 insights 不做回填。(2) 状态机转换不再跨用户边界。(3) profile 级删除不影响其他 profile 的 reflections。验证：每项均配套 E2E/回归检查——稀疏标签、profile 删除、TTL 级联、内存删除、跨用户状态扫描、重启持久化、半写回滚、RL 桶交换、bundled YAML 加载、配置回退语义、HTTP 错误不透传。

---

## v1.2.15 — 深度审计修复：死路径复活、租户隔离与 MCP 串号修复 (2026-09-21)

外部深度审计轮次：四项高危发现曾使三大宣传能力（自动反思、生命周期状态机、知识进化检测）在主路径上成为死代码——全部发现均已复现、修复并通过回归/集成验证。另含默认用户身份统一与 MCP 客户端串号修复。

| 领域 | 改动 |
|------|------|
| **自动反思死路径** | `_trigger_auto_reflection._run` 在 RHS 对闭包同名 `batch_size` 自赋值——每次自动反思必抛 `UnboundLocalError` 且被 except 静默吞掉 → 改用独立局部名（`bs`）；每个已调度的反思现在真正执行 |
| **生命周期状态机死路径** | 状态扫描 SELECT 引用了仅存在于 `user_memory` 表的 `last_updated` 列——首表即抛 `no such column` 且 debug 静默，Active→Stale→Archived 转换恒为零 → 去掉该列（`_freshness` 本就按 `last_access_at` → `created_at` 回退），扫描失败路径升为 warning |
| **知识进化死路径** | `_detect_knowledge_evolution` 在新条目保存+镜像之后才运行，新条目自身必在候选集且 Jaccard=1.0，循环后自引用检查（`best_id == knowledge_id`）使检测恒为空操作 → 自身条目改在候选循环内排除 |
| **进化溯源** | `store()` / `POST /api/memory/store` / MCP `echomind_store` 接受 `turn` 轮次索引，透传至进化记录行（`origin_turn`——此前恒为 0） |
| **GSPO 改为可选（行为变化）** | 聚类聚合把五维 RL 权重算出的分数按簇覆写为同一几何均值且默认开启 → 改为可选（`rl.gspo.enabled`，默认 **false**），且空 `session_id` 不再把全部同源记录并入一簇 |
| **知识主键加租户维度** | `kb_id` 原为纯内容 md5——用户 B 的同内容插入直接 UPDATE 覆盖用户 A 的行（`user_id=excluded.user_id`）→ 哈希加入租户维度（`user_id \x00 content`），内存侧内容哈希去重（`knowledge_agent.add_document`、reload 索引）同步隔离 |
| **MCP 身份隔离** | HTTP `/mcp` 端点单进程服务多客户端，单一模块级全局使客户端 B 的调用被记到最后一个 initialize 的客户端名下 → HTTP 连接按 `Mcp-Session-Id`（或 `X-Session-Id`）键控身份，`X-Client-Name` 提供按请求覆盖；stdio 网关保持模块全局（每连接一进程） |
| **热路径 LLM 门控** | `_detect_research_domain` 的同步 LLM 回退挂在检索路径上——60s 超时 × 3 次尝试，最坏约 181s → 改为可选（`retrieval.llm_domain_detect`，默认 **false**；关键词匹配 + "general" 兜底保留），单次调用硬限 5s |
| **MCP 端点鉴权** | `POST/GET /mcp` 是全量记忆读写面上仅有的无鉴权路由 → 现在与 `/api/*` 一样要求 `X-API-Key`（未配置 api_key 时保持开放，与 `verify_api_key` 一致）；stdio→HTTP 桥接本就发送该 key |
| **默认用户身份统一** | 未收到显式 `user_id` 的入口现在把记忆归入配置的顶层 `default_user`（开源默认 `"default"`），而非按会话 id 或共享 `"cli"`：`mcp_common._default_user_id()` 替换六处 `"cli"`/`""` 回退，`hermes_provider` 不再按会话 id 碎片化同一用户的记忆（真实 DB 中观察到 10 个此类身份），`main.py` 八处回退统一走同一 helper。`clientInfo` 推断保持仅溯源用途（`origin_client`）；身份与来源是独立维度 |

**迁移：** 无——无新表或新列。行为说明：(1) `rl.gspo.enabled` 默认 false；设 true 可恢复聚类聚合。(2) `retrieval.llm_domain_detect` 默认 false；设 true 可重新启用 LLM 语义域名回退。(3) 存量 `k:` 知识 id 不重算主键——新 id 插入会为此前被覆盖的行产生一次性重复，可手动清理。(4) MCP 客户端连接已配置 api_key 的服务时需在 `/mcp` 发送 `X-API-Key`（stdio 网关无需改动）。验证：74 项回归测试 + 定向集成检查（状态转换、带 `origin_turn` 的进化记录、跨用户去重、按会话 MCP 身份）。

---

## v1.2.14 — 来源追溯：origin 追踪、tags 过滤与结构化查询 (2026-09-19)

每条记忆记录现在携带自描述来源信封——**传输方式**（mcp/http/hermes/cli）+ **来源客户端**（claude-code/opencode/...）+ project + tags + 捕获时间——并可按这些谓词的任意组合，从任何受支持入口检索。

| 领域 | 改动 |
|------|------|
| **tags 来源** | `echomind_store` / `store()` 接受调用方 `tags`（优先）；自动主题 tags 补足（保留原文大小写、casefold 去重、≤12 个、单标签 ≤32 字符）。`echomind_retrieve` / `retrieve_for_task` 接受 `tags` + `tags_match_all`（默认 OR，可选 AND）——此前 agent 级 tags 过滤已实现但从未被调用 |
| **origin 列** | 迁移 v10 为 knowledge/experience/task/research/transcript 增加 `origin_platform`（传输方式）与 `origin_client`（来源客户端）（context/reflections 补 `origin_client`，legacy `platform` 列保留双写），带复合索引；空默认值保证旧数据在任何 origin 过滤下可见 |
| **MCP client 推断** | `initialize` 握手的 `clientInfo.name` 被捕获（归一化）为连接的 `origin_client`——来自 Claude Code 的存储自动记录为 `mcp`/`claude-code`，调用方零成本；显式参数覆盖 |
| **跨源软降权** | origin 与查询传输方式不同的记录降权 ×0.5（配置 `retrieval.origin_cross_soft_enabled` / `origin_cross_soft_penalty`，可关）；无 origin 的旧数据不受罚 |
| **来源信封** | `store()` 将完整信封（`schema: envelope-v1`）快照进 task/knowledge/experience 的 metadata；`envelope_from_record` 从平铺 origin 字段重建兜底，信封出现前的记录仍可渲染 |
| **来源可见** | markdown 归档的 knowledge/experience/task 每行增加 Origin 列——`[2026-09-19][mcp/claude-code][projA][代码习惯,coding]`；MCP `echomind_retrieve` 输出每条带 `origin=` |
| **echomind_query** | 新增结构化来源查询（MCP 工具 + `POST /api/memory/query` + `query_memory` 技能 + CLI `query` 子命令）：project / tags（OR/AND）/ origin_client / origin_platform / 日期区间（含边界；一天 = `date_from=date_to`）/ 记忆类型 的精确谓词，无相关性评分，跨 7 张记忆表合并 |
| **健壮性** | 全部新过滤为绑定参数（无 SQL 字符串拼接）；未知 `memory_type` 抛 ValueError → HTTP 400；无 origin 列的表跳过而非失败 |

**迁移：** v10 在首次连接时自动执行（幂等 `ADD COLUMN` + `CREATE INDEX`，BUSY 重试）。不改动数据；旧数据保持现有召回。排序说明：跨源软降权会改变跨传输查询的排序——设 `origin_cross_soft_enabled: false` 可恢复。

---

## v1.2.13 — 深度审查加固：隔离、并发与评分一致性 (2026-09-13)

三轮深度代码审查加固——租户隔离、RL/事务并发、检索与评分语义统一——排序行为变化见下方说明。

| 领域 | 改动 |
|------|------|
| **租户隔离** | 知识去重（`search_knowledge_by_content`）按 `user_id`/`profile` 隔离——任一用户的去重不再命中（或因此静默跳过）其他用户的内容；`record_feedback` 在 Hermes `call()` 路径透传 `profile`（此前跨写到 default profile 的 RL 权重） |
| **删除级联与 profile 安全** | `delete_user_memories` 不再跨 profile 误删 `session_transcripts`（仅 `reflections` 无 profile 列）；单条与用户级删除级联清理 `memory_states`、`knowledge_evolution`、`hit_history`、`reflection_daily_count`（孤儿行与健康统计虚高消除） |
| **RL 读并发** | `load_weights_for_user` 返回生效权重快照，评分使用该快照；`get_current_weights` 加锁——"先 load 后读"窗口（一个用户可能用另一个用户的权重评分）已关闭 |
| **事务内 IO** | LLM 实体抽取移出 `store()` 写事务——`BEGIN IMMEDIATE` 写锁不再跨网络 IO 持有（此前 LLM 超时会阻塞所有写者并回滚整批记忆） |
| **反思配额原子化** | 预扣-退还：每日配额由单条原子条件自增强制（跨进程 TOCTOU 关闭）；失败反思（解析错误/低置信度）退还配额槽位，不再消耗配额 |
| **评分统一（行为变化）** | 新增 `_score_base` 按来源归一化加权信号：freshness 为唯一 recency 杠杆（knowledge 不再双重衰减）、domain boost 改乘性、`trust_score` 开始驱动 experience 排序（固定常数 `recency_multiplier` 移除） |
| **检索一致性** | `max_results` 在 `retrieve_for_task` 内生效（此前 core 恒截 8，HTTP `max_results>8` 静默无效）；各入口 platform 默认值显式化（`http`/`hermes`/`mcp`）；内存上下文与 DB 行使用同一 key |
| **多样性选择** | `_diversify_top_k` 改两遍分桶：每个域保证一个代表（此前密集单域可占满全部名额） |
| **配置校验** | 校验不再删除用户 YAML 数据（被拒键在读取期回退）；list/tuple 元素逐个校验（负数 `max_daily` 列表此前静默禁用反思）；配置热重载清空全部派生缓存并热刷新每日限额；`get_config_manager` 按路径缓存实例 |
| **安全** | `/api/config/parameter` 增加 section 白名单并保护 `api_key` 不可被运行时改写；未知记忆类型返回 400（而非 500）；MCP 通知返回空 202 响应体 |
| **生命周期与可观测** | `call()` agent 退出前触发并 join 待处理反思，会话 reset 时清除 pending 反思；数据丢失与 LLM 配置同步失败改为 warning 日志（此前 debug 静默） |
| **健壮性与测试** | 回退引擎归一化 list 形 LLM 字段（合法但形状不合规的响应不再被丢弃）；chunking 对超长单行强制硬上限；CLI 增加 action 白名单、stdin schema 校验与 try/finally 清理；`tests/test_api.py` 使用临时 DB（此前会触碰真实 `~/.echomind/memory.db`）；死代码清理（`_pending_reflection_event`、`old_cols`、chunking 重复分支） |

**说明（行为变化）：** 评分统一后排序结果变化——knowledge 按文档 half-life 速度老化（此前二次方）、experience 的 recency 改为真实时间衰减、`trust_score` 参与 experience 排序。现有 RL 权重仍然有效；建议观察检索质量 1–2 周后再校准。`retrieval.recency_multiplier` 已废弃（配置模板中注释保留；取消注释无效果）。

**无需迁移：** 无新表或新列；全部为就地代码与配置注释更新。

---

## v1.2.12 — 算法优化：核心词新颖比例、RL 显著性验证与分块保护 (2026-08-26)

算法优化——核心词新颖比例、候选显著性验证、代码块安全分块——作为零 LLM 快速启发式融入热路径。

| 领域 | 改动 |
|------|------|
| **核心词新颖比例** | `_core_term_novelty` / `_known_core_terms` 提取 3-4 字 CJK 核心 n-gram，并门控 `_detect_knowledge_evolution`：与旧句高度重叠但含全新概念的句子（novelty ≥ 0.85）不再被整句 Jaccard 误判为 `replaces`/`enriches` |
| **已知词表构建** | 优先内存 `knowledge_agent.store`，条目低于 `_MIN_TERM_STORE_SIZE`（冷启动/驱逐）时回退 SQL 精确查询（`get_knowledge_content`），写入/驱逐后缓存失效——取代 AEIS 不完整的 `query_nodes(limit=80)` 采样 |
| **RL 显著性验证** | `verify_improvement(hits_bool, baseline_bool)` 采用二项标准误（success > baseline + 2·SE）；`hit_history` SQLite 表持久化二值命中；`record_feedback` 记录命中并每 50 次 feedback 触发验证，失败走保守阶梯处置（首次减半 LR） |
| **代码块安全分块** | `chunk_text()`（core/chunking.py）整体提取围栏代码块，绝不拆散内部空行，超长块按行组切分；`add_research_note` 保留 2000 字符截断并分块，加 `chunk:i` 可追溯标签 |

**说明：** `hit_history` 为新表，不影响存量数据。新颖门控为软信号，不取代 LLM 关系分类。

---

## v1.2.11 — 项目作用域与 Hermes 分身修复 (2026-08-24)

修复 MCP（DSH/Zcode）与 Hermes 路径的跨 agent 记忆污染：让 `project` 成为真实可用的作用域键，并恢复 Hermes 分身（profile）之间的隔离。

| 领域 | 改动 |
|------|------|
| **项目作用域** | 顶层配置键 `default_project` 现在于运行时被消费（`ConfigManager.get_top_level`），并由 MCP 网关在客户端未传入 project 时用于解析默认项目——不再是死配置，MCP 流量也不再静默落入共享的 `"default"` 命名空间 |
| **Hermes 分身隔离** | `initialize()` 优先使用宿主传入的 `agent_identity`（活跃 Hermes profile/分身名）作为记忆 `profile`；`_derive_profile(hermes_home)` 仅作兜底，且 `project` 不再硬编码为 `"hermes"` |
| **可观测性** | `retrieve_for_task`/`store` 在 `project` 仍为 `"default"` 时发出 warning，使无作用域写入可被发现 |
| **knowledge 去重修复** | knowledge 主键由 task 维度改为 content 维度（`k:<content_hash>`），`ON CONFLICT(id)` 真正生效，修复 knowledge_memory 随任务无限膨胀及去重失效的问题 |
| **preferences 双嵌套修复** | `store()` 持久化原始嵌套 preferences 而非 `get(platform=)` 展开的扁平值，`_merge_platform_prefs` 对已嵌套输入整体采纳，避免 `_default` 桶被平台污染及双嵌套 |
| **feedback 透传 profile** | `/api/memory/feedback`（HTTP 与 MCP）透传 `profile`，RL 权重按 profile 隔离，避免分身在 RL 层互相污染 |
| **关键字实体抽取 fallback** | FALLBACK_CONFIG 补充 `entities.technologies` 段，使无 LLM 时的关键字实体抽取有数据源（此前恒空） |

**说明：** `platform` 保持软权重（同平台 ×1.0、跨平台 ×0.5），仅作用于 context 源；knowledge/experience/task 的作用域为 `user_id + project + profile`。本次发布无 schema 迁移。

> 已知低影响问题暂不修复（待专项重构）：`session_id` 在 context（稳定 key）与 task/experience（原始 id）之间语义不一致，但不影响检索正确性；`sync_to_code_project` 导出未按 project 过滤。

---

## v1.2.10 — 算法优化轮 (2026-08-15)

算法优化轮：补齐反思闭环，并强化 RL 学习路径的按用户隔离。

| 领域 | 改动 |
|------|------|
| **反思闭环** | `_reflective_fallback.py` 实现 4 个 `_merge_*`/`_save_reflection` 桩并消费 `_process_reflection` 产物 (P1-A)；新增与 `decay_all` 对称的正向 `_reinforce_weights` 臂，并修复 few-shot 提示词构建 bug (P1-B) |
| **RL 信用分配** | `_update_weights` 只对 mapped 源真实出现的维度给予方向性增量 (P2-B)——此前 softmax + M-4 中性回退会稀释每次正向反馈，任何维度份额都无法有效抬升 |
| **归一化不变量** | 声明 `_WEIGHT_INVARIANT_UPDATE/DECAY = "linear"` 并把周期性反发散 `decay_all` 接入 `_update_weights` (P3-A)；修复 `decay_all` 先归一化后 clamp 的顺序（range 不变量） |
| **日限额 per-user + 持久化** | 反思日限改为按 `(user_id, 日期)` 计并持久化到 SQLite（`reflection_daily_count`），重启后仍生效 (P5-B) |
| **RL meta-state per-user** | LR/探索调度、history、发散快照、累计计数全部按用户键控——一个用户的反馈不再推进另一个用户的学习轨迹 (P5-A) |
| **存储索引** | 补幂等连接/查找索引（knowledge 内容、task/experience 按 user+created、reflections 按 user+created）(P6-A) |

**测试：** 102 通过（含新增日限、meta-state 隔离、反思闭环、RL 投影、稳定 ID、存储、新鲜度回归测试）。

**补充审计轮（发布后修复）：**
- **HIGH-1**：`/api/reflect` 将 `user_id` 传给 `_check_daily_limit`，命中日限时返回 429 而非 TypeError-500（恢复「日限/解析失败」状态区分）。
- **日限权威读取 (MED-2)**：计数改为每次从 store 重新读取（不再每实例 seed 一次），HTTP 与 Hermes 共享同一 DB 时不再各自跑满限额（2×~N× 超发）。新增跨实例可见性回归测试。
- **RL 空信用 no-op (MED-3)**：`retrieved_memories` 为空（空 `present_set`）的反馈不信用任何维度，也不再推进实际未挣得的探索调度。
- **RL 线程安全 (MED-5)**：load/decay/flush 由 per-optimizer 锁串行化。
- **反思单点持久化 (MED-6)**：删除 `_run` 重复 `auto:` 保存；fallback `_process_reflection` 为唯一写者，与 native 引擎对称。
- **反思 id 唯一性 (MED-7)**：id 改用 `time.time_ns()`——不再有同秒 PK 撞车/覆盖。
- **混合语言分词 (MED-8)**：无论整体语言检测结果都提取 CJK bigram，混合中英串（及 kana/hangul）不再在知识演化 Jaccard 中丢弃全部汉字。
- **experience 相关性 vs 频率 (MED-9)**：`find_similar_tasks` 的相关性改为查询 token 覆盖率，不再是伪装的频率函数——frequency 不再被二次计入。
- **偏好 platform 透传 (MED-10)**：反思产出的偏好落入平台专属 bucket，而非仅 `_default`。
- **低置信度丢弃 (P1-A #9)**：低于阈值的 fallback 反思返回 `None`（既不持久化也不耗配额），与 native 引擎一致。
- **打磨**：剪枝过期日限缓存键 (#7)；删除冗余 `task_memory(user_id)` 索引 (#10)；提升模块级 import (O1)；收拢死代码 `_compute_rcw_advantages` 包装并更正 clamp/decay 注释 (F8/F4/F5)。

---
## v1.2.9 — Markdown 呈现与 Hermes v0.20 适配 (2026-08-12)

| 功能 | 说明 |
|------|------|
| **Markdown 记忆档案导出** | `export_memory_to_markdown()` 生成完整 .md（9 章），`core/markdown_renderer.py` 零新依赖 |
| **注入层紧凑 Markdown** | `_format_prefetch_context` 改为 `<memory-context>` 块（Hermes v0.20 兼容） |
| **Hermes v0.20 适配** | 根 `__init__.py` 的 `register(ctx)` + `plugin.yaml` `kind: exclusive` |
| **Cognitive Position 实现** | cognitive_pos (nok/fok/exo) 完整生命周期 |
| **HTTP 端点** | `GET /api/memory/archive` |
| **Bug 修复** | register 位置 (BUG-1), 无效测试 (BUG-2), search_all 死代码 (BUG-3) |

**测试:** 62 项通过。

---
## v1.2.8 — 自我反思吸收 Phase 1+2 (2026-08-11)

| 功能 | 说明 |
|------|------|
| **认知模式（Epistemic Mode）** | 知识条目现在在 metadata 中携带 `epistemic_mode`（user_provided / reasoned / fuzzy / referenced），写入时按来源自动判定——零 LLM 成本 |
| **溯源列** | 迁移 v9 为 `knowledge_evolution` 添加 `origin_agent`、`origin_session_id`、`origin_turn` 三列，实现记忆供应链追踪 |
| **自我反思评分** | `compute_autoreflection_score()` 评估四标准成熟度：情境觉察、架构一致性、从架构分析、整合与扩展——返回 (分数 0-4, 诊断摘要) |
| **系统提示诊断** | `system_prompt_block()` 现在向智能体上下文追加实时记忆健康信息（统计、RL 权重、演化状态） |
| **知识搜索** | 搜索结果包含 `epistemic_mode` 和 `epistemic_detail`，供下游信任评估使用 |
| **认知位置** | 知识条目在 metadata 中追踪 `cognitive_pos`（nok/fok/exo）——上下文邻近度，补充 Ebbinghaus 遗忘曲线 |

**测试:** 新增 8 项回归测试（认知解析器、溯源迁移列、自我反思评分、知识搜索）；全量 56 项通过。

---
## v1.2.7 — 深度代码审查修复 & 回归测试 (2026-08-04)

**审查方法:** full deepseek-v4-flash 代码审查 + 4 路并行记忆数据链路审计，修复后 + 48 项测试套件（33 原有 + 15 新）。

| 领域 | 修复 |
|------|------|
| **数据链路/新鲜度** | `_load_from_db` 恢复所有时间戳（Ebbinghaus 在重启后保持）；统一 `last_access_at` 格式；knowledge `last_access_at` 贯通；user `model_dump(mode=json)`；`_freshness` 处理 datetime 对象 |
| **事务** | `_batch_active` + `_maybe_commit()` 门控 → `transaction()` 现在真正原子化（失败时回滚） |
| **持久化** | 补全 task/experience/knowledge/paper/note 的 UPSERT `DO UPDATE SET` 字段；迁移 v3 保留 `created_at` |
| **调度/API** | `main.py` 转发 `project`/`session_id`/`title`/`correction`；`api_delete_user` → HTTP 500；`mcp_gateway` 薄封装（版本 1.2.7）；reflect profile 作用域 |
| **RL/安全** | 日限额跨 UTC 天重置；状态写入加 `db._lock`；单次 freshness；`_content_index` 在加载时重建；安全 JSON 加载；transcript upsert；`batch_score` 解析 |
| **关键 bug** | `models/context.py` 缺少 `Optional` 导入（已修复） |

**测试:** 修复 conftest + storage/core 断言；新增 `tests/test_regressions.py`（15 tests）。

---
## v1.2.3  新增功能

**核心要点：**
*RL advantage baseline、RCW 源权重分配、知识多样性、profile 导出。*

| 功能 | 说明 |
|------|------|
| **RL Advantage Baseline** | 线性就近加权历史基线替代裸 reward — 更稳定的权重更新 |
| **RCW 源权重分配** | relevance × trust 分数映射到权重维度 — 更公平的源贡献分配 |
| **KPop 感知衰减** | 策略快照偏离时触发额外的 KL 散度敏感衰减 |
| **知识多样性** | 领域感知 top-K 检索确保结果覆盖多个知识领域 |
| **Profile 导出** | 人类可读的 profile.md 包含偏好、知识、经验、论文、热点领域 |
| **热点领域追踪** | 标签和领域统计在 behavior hints 中暴露供 agent 感知 |


---
## v1.2.2  新增功能

**核心要点：**
*记忆生命周期管理、知识演化追踪、实体抽取、Streamable HTTP MCP。*

| 功能 | 说明 |
|------|------|
| **记忆状态机** | Active → Stale → Archived → Superseded 生命周期追踪，基于 Ebbinghaus 新鲜度自动状态转换 |
| **知识演化追踪** | Jaccard + LLM 混合检测（取代/丰富/确认/挑战四种关系） |
| **记忆健康报告** | 输出中增加记忆健康提示节 |
| **Flags 标记系统** | 自动检测 needs_verification 和 contradiction 的知识条目 |
| **实体抽取** | LLM 优先 + 关键词兜底（技术/概念实体） |
| **Streamable HTTP MCP** | `POST /mcp` + `GET /mcp` — EchoMind MCP 支持通过 JSON-RPC over HTTP 远程访问 |
| **共享 MCP 工具层** | stdio 和 HTTP 双传输共享单一工具定义 |


---
## v1.2.0  新增功能

**核心要点：**
*MCP stdio 网关、艾宾浩斯遗忘曲线、会话隔离上下文管理、记忆 CRUD。*

| 功能 | 说明 |
|------|------|
| **MCP stdio 网关** | 7 个原生 Claude Code 工具（retrieve/store/search/feedback/reflect/delete/health），通过 stdio JSON-RPC 协议 |
| **Ebbinghaus遗忘曲线** | 基于新鲜度的记忆评分 ，覆盖全部6种记忆类型，自动排除冷数据 |
| **记忆删除 API** | 支持单条删除、用户数据全清、TTL 过期清理的 REST 端点 |
| **会话隔离上下文管理** | 每个 session_id 独立上下文窗口，LRU 淘汰 |
| **会话消息归档** | 淘汰的会话消息自动保存到数据表 |
| **用户纠正信号检测** | 中英文关键词匹配纠正信号，触发即时反思 |
| **6 类偏好推理** | code_style, response_style, platform, language, depth, tone — 关键词驱动，配置化 |
| **自适应反思批处理** | 基于周活跃度动态调整 |
| **RL 余弦衰减 + Epsilon-Greedy** | 余弦学习率衰减防止后期震荡；epsilon-greedy 探索跳出局部最优 |
| **SQLite Schema 迁移系统** | 结构化迁移列表，支持事务回滚 |
| **原子化批量写入** | 将 5 次保存操作包裹在单个事务中 |
| **Hermes Agent v0.17.0 适配** | 完整实现 `get_config_schema()`、`backup_paths()`、`save_config()` 等新接口 |


---
## v1.1.0  新增功能

**核心要点：**
*引入**专用反思引擎 Agent**，从原始情景记忆(Episodic)中主动提炼语义记忆(Semantic)和程序性记忆(Procedural) 。类似人类"睡前反思"或 Reflexion/SRMA 架构。*

| 功能 | 说明 |
|------|------|
| **自我进化引擎 Agent** 🧠 | 从原始对话中自动提炼长期知识。自动触发**自我反思**，将原始交互记录蒸馏为持久化知识、用户偏好和程序化规则——实现记忆的真正自我进化 |
| **升级强化学习能力** | RL 权重Range模式，随机采样，用户反馈自动收敛 |
| **专业 Prompt 配置化** | 对专业领域实现Prompt配置化，无需改代码即可调优 |
| **置信度过滤** | 置信度低于阈值的反思结果自动丢弃，**防止幻觉污染记忆** |
| **记忆源追踪** | 根据完整存储反思记录，平台标签、来源追踪 |
| **重要性评分** | 对记忆重要性评分，沉淀有价值记忆 |
| **多重检索触发** | 关键词 + RL 权重 + LLM 语义，真正的“语义记忆系统” |
| **记忆隔离** | 用户、项目、会话、主题、研究领域统统隔离，记忆再也不会混乱 |
| **架构升级** | 全新反思引擎架构，支持高度灵活的Prompt配置化 |


---

##  各版本学术参考

本次发行的 v1.1.0 的技术方案中Self-Reflective Agent部分设计受到以下研究的启发：

### 1、SAGE: Self-evolving Agents with Reflective and Memory-Augmented Abilities

Liang, X., He, Y., Xia, Y., Song, X., Wang, J., Tao, M., Sun, L., Yuan, X., Su, J., Li, K., Chen, J., Yang, J., Chen, S., & Shi, T. (2024).

- **论文地址：** [arXiv:2409.00872](https://arxiv.org/abs/2409.00872)
- **发表期刊：** *Neurocomputing* (2025)
- **使用版本:** Echomind Memory Engine v1.1.0


### 2、SRMA: Self-Reflective Memory Consolidation in Agentic Architectures

Satya, P. R. B. (2026).

- **论文地址：** [IJCA Vol.187 No.73](https://www.ijcaonline.org/archives/volume187/number73/self-reflective-memory-consolidation-in-agentic-architectures/)
- **发表期刊：** *International Journal of Computer Applications*, 187(73)
- **使用版本:** Echomind Memory Engine v1.1.0


### 3、Lewis (2026) "Autoreflection: How Agentic Strange Loops Turn Human Culture into AI Infrastructure" 
- **论文地址：** https://arxiv.org/abs/2608.03800
- **使用版本:** Echomind Memory Engine v1.2.8
- **引用范围:** 知识认知状态分类、溯源追踪、架构自诊断、自我反思评分

### 4、Recuris: Recursive Experiential–Working Memory Evolution for Long-Horizon Agent Harnesses

Yu, Z., Wu, Y., Yin, Z., Chen, K., Zhao, Z., Wang, M., Yan, S., & Yang, L. (2026). 新加坡国立大学 · 斯坦福大学 · 牛津大学 · 普林斯顿大学。

- **论文地址：** [arXiv:2608.24876](https://arxiv.org/abs/2608.24876)
- **使用版本:** Echomind Memory Engine v1.2.19
- **引用范围:** 结构化检索 trace（工作状态接地的证据记录）、组件归因反思、fingerprint 原则、配对 bootstrap 验证门等。


---

## 致谢

We sincerely thank the authors of the above papers for their pioneering work on self-reflective memory mechanisms. Their research has provided valuable theoretical foundations and inspiration for the design of EchoMind Memory Engine's Self-Reflective Agent.

Some of the technical design decisions in this project's engineering implementation benefit from the inspiration of the above groundbreaking research. We extend our sincere academic gratitude to the paper authors.
At the same time, EchoMind Memory Engine's main difference from the above scientific research lies in its adoption of a testable, verifiable, mature engineering implementation — making it directly usable in production Multi-Agent systems without additional infrastructure. This is a production-grade agent application.

本项目工程实现中的部分技术方案设计受益于上述开创性研究的启发，在此向各位论文作者致以诚挚的学术谢意。
同时，EchoMind Memory Engine 与上述科学研究工作主要区别在于：采用可测试、可验证、成熟的工程化实现——使其可直接用于生产环境的 Multi-Agent 系统中，无需额外基础设施。这是一个产品级的智能体应用。



---

## 历史版本说明


### v1.0.10 — Hermes v0.14.0 完整适配 (2026-05-17)

**新增 (MemoryProvider ABC 兼容):**

| 方法 | 说明 |
|------|------|
| `queue_prefetch()` | 兼容 Hermes v0.13.0+ 新增接口，消除每轮 AttributeError 日志 (was previously causing error logs on every turn) |
| `on_session_switch()` | 修复 `/resume` `/branch` `/reset` 操作后 session_id 混乱 (fixes session ID corruption after session switch operations) |
| `on_pre_compress()` | 上下文压缩前自动保存即将被丢弃的记忆 (auto-saves memories before context compression discards them) |
| `on_delegation()` | 子 agent 任务经验自动存入长期记忆 (captures sub-agent task experience into long-term memory) |



### v1.0.9 — OpenClaw / OpenCode / Claude Code 三平台兼容修复 (2026-05-16)

| 修复项 | 影响平台 |
|--------|---------|
| `main.py` 新增 `call()` 调度函数 | OpenClaw |
| `http_api.py` retrieve/store 端点透传 `platform` 参数 | 全部平台 |
| `code_format/cli.py` 修复 async→sync 崩溃 | OpenCode |
| `skill.yaml` 新增 `platform` 参数 + `openclaw.call` 声明 | OpenClaw |

### v1.0.8 — 平台感知记忆 + Hermes 适配器 (2026-05-15)

- 平台感知记忆：同平台权重 ×1.0，跨平台 ×0.5
- Hermes Agent 插件：实现 MemoryProvider 接口，每轮自动存取
- WAL 并发模式 + 自动数据迁移


## v1.0.8 已有功能

| 功能 | 说明 |
|------|------|
| **Hermes 适配插件** | 实现 Hermes Agent 记忆接口每轮自动存取。代码驱动，无需 LLM 决策，100% 可靠 |
| **平台感知记忆** | 所有上下文记忆打上平台标签（hermes/openclaw/opencode）；同平台权重 ×1.0，跨平台 ×0.5；用户偏好按平台隔离 |
| **WAL 并发模式** | 支持多进程并发读写 |
| **自动迁移** | 旧表结构自动迁移升级 |
| **用户偏好按平台隔离** | 不同用户、不同应用、不同平台独立偏好，隔离你的记忆 |







---
