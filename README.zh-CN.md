<p align="center">
  <img src="assets/banner.jpg" alt="echomind_memory.skill" width="100%">
</p>

[![OpenClaw Compatible](https://img.shields.io/badge/OpenClaw-Compatible-brightgreen)](https://github.com/OpenClaw)
[![Hermes-Agent Ready](https://img.shields.io/badge/Hermes--Agent-Ready-blue)](https://github.com/Hermes-Agent)
[![Claude Code Supported](https://img.shields.io/badge/Claude%20Code-Supported-orange)](https://claude.ai/code)
[![OpenCode Compatible](https://img.shields.io/badge/OpenCode-Compatible-red)](https://github.com/open-code-ai)
[![DeepSeek Harness](https://img.shields.io/badge/DSH-dsh--plugin-blueviolet)](https://github.com/deepseek-ai/deepseek-harness)


# EchoMind Memory Engine —— 让你的 AI 拥有永久记忆与自我进化能力


🌐 **English Version:** [README.md](README.md)


> 支持 Hermes Agent、OpenClaw、OpenCode、Claude Code、 DeepSeek Haeness(DSH) 等智能体的长期记忆引擎。

> 让你的 AI 不再"失忆"——记得你的偏好、风格、研究方法，自我反思自我进化。

> EchoMind Memory Engine 帮助你：在对话中提取知识，在反思中沉淀规则。


📦 **项目地址:** https://github.com/jasonatgit/echomind_memory.skill



---


## 🧠 EchoMind 核心能力

### 基础架构
| 功能 | 说明 |
|------|------|
| **七类记忆系统** | User / Task / Experience / Context / Knowledge / Research / Reflection |
| **零依赖本地存储** | SQLite 单文件数据库，无需 Docker / PostgreSQL / Redis |
| **结构化迁移 + 事务写入** | 结构化迁移列表 + 事务回滚；store() 一次性包裹 5 次保存 |

### 记忆智能（反思推理）
| 功能 | 说明 |
|------|------|
| **自我进化引擎 Agent** | 自动从原始记忆中提炼语义知识和程序化规则，零配置 LLM 注入；低置信度反思自动丢弃防止幻觉污染 |
| **Ebbinghaus遗忘曲线** | 覆盖全部 6 种记忆类型，自动降权或排除冷数据 |
| **记忆生命周期状态机** | Active → Stale → Archived → Superseded 全状态追踪，基于新鲜度自动转换 |
| **知识演化追踪** | 取代/丰富/确认/挑战四种关系 — Jaccard + LLM 混合检测 |
| **Flags 标记系统** | 自动检测 needs_verification 和 contradiction 的知识条目 |
| **记忆健康报告** | 按类型+状态聚合统计 + 7天增长 + Flags 摘要 |
| **实体抽取** | LLM 优先 + 关键词兜底（技术/概念实体） |
| **经验沉淀与复用** | 上次修复的问题 / 用过的算法模型 → 下次自动推荐 |
| **认知模式分类** | 每条知识携带 epistemic_mode（user_provided / reasoned / fuzzy / referenced）— 区分用户真实事实与 LLM 生成推理，写入时自动判定（零 LLM 成本） |
| **自我反思评分与诊断** | 四标准成熟度模型自评（情境觉察、架构一致性、从架构分析、整合与扩展）；实时系统健康注入智能体上下文 |
| **知识溯源追踪** | knowledge_evolution 中存储溯源链（origin_agent、origin_session_id、origin_turn），实现记忆供应链审计 |
| **Markdown 记忆档案** | `export_memory_to_markdown()` 生成完整 9 节 .md 文档（健康/画像/知识按认知模式分区/经验/任务/上下文/研究/反思/自我反思评分）；零新依赖 |
| **紧凑注入层** | `<memory-context>` 紧凑 Markdown 块为 LLM 上下文注入（Hermes v0.20+ 兼容） |
| **Hermes v0.23.3 适配** | 根 `register(ctx)` 入口 + `plugin.yaml` `kind: exclusive`；`MemoryProvider` 子类、按 profile 隔离配置/LLM（multiplex #140058）、上下文感知的后台线程、`recall_status`/`identity_signature` 钩子——兼容 Hermes v0.13–v0.23.3 |

### 检索与优化（RL强化自学习）
| 功能 | 说明 |
|------|------|
| **RL强化学习自动优化** | 根据用户正/负反馈自动调整权重并持久化；余弦学习率衰减 + epsilon-greedy 探索 |
| **多重检索触发** | 关键词 + RL 权重 + LLM 语义 — 真正的"语义记忆系统" |
| **统一 RL 评分（v1.2.13+）** | 五个权重维度驱动所有被排序来源：freshness（艾宾浩斯）为唯一时间衰减杠杆、`trust_score` 参与 experience 排序、各来源信号按实际权重归一——加权和内无固定常数 |
| **来源追溯（v1.2.14+）** | 每条记忆自描述来源——传输方式（mcp/http/hermes/cli）+ 客户端（claude-code/opencode/...，MCP 握手自动推断）+ project + tags + 捕获时间；支持按 tags（OR/AND）、来源、日期区间及其任意组合经 `echomind_query` 检索 |
| **自适应反思批处理** | 基于周活跃度动态调整反思触发阈值 |
| **Few-Shot 锚定** | 小样本快速构建记忆规范，提升记忆质量 |

### 读路径、分块与证据（v1.3.0+）
| 功能 | 说明 |
|------|------|
| **FTS5/BM25 检索** | 知识从 SQLite FTS5 查询，按 user/project/profile 过滤、tag 下推、parent 去重；`retrieval.engine=legacy` 可回退；中文查询走 FTS5 `trigram`（短于 3 字符回退 DB n-gram LIKE） |
| **全表 FTS5（v1.3.2+）** | 除 knowledge 外，DB 侧 FTS5 覆盖 `experience` / `task` / `research` / `notes` / `transcripts`（`*_fts` + `*_fts_trigram`，启动幂等构建；`retrieval.fts_all_tables=false` 可回退 legacy/LIKE） |
| **分块** | 长知识先分块后存储（代码块保护），带 `parent_id/chunk_index/chunk_total`；旧 2k/4k 前缀去重 |
| **近重复候选抑制（v1.3.2+）** | 同租户/project/profile 作用域内按 SimHash + Jaccard 聚类，在评分前折叠知识候选中的近重复改写；代表优先 chunk-0 / 查询覆盖度高 / trust 高，丢弃 id 记录于 `near_dup_ids`；`retrieval.near_dup.enabled` 可开关 |
| **证据信号** | `retrieve` 返回 `evidence`（sufficiency/coverage/abstain_recommended/reason/support_ids）；HTTP、MCP、Hermes 与 Hermes prefetch 均暴露 |
| **检索 trace → 反思（v1.3.2+）** | `get_recent_episodic` 批量挂载持久化的 `<session|task>:trace` 行；反思 prompt/meta 消费 trace，并在输出与 HTTP API 暴露 `trace_used` / `retrieval_traces` / `gate` |
| **读路径性能** | 生命周期 sweep 移出热路径；BEIR p95 ~77ms、LOCOMO ~57ms、PerLTQA ~33ms；生产 venv startup 中位数 ~1.9s（目标 <2.5s；<1.5s 低于固定进程启动底噪）。长文分块写入吞吐衰减已修复：11× → **1.38×**（80 篇约 10 块/篇） |
| **运维** | `/ready`、`/metrics`、request-id；`echomind reindex --rechunk` 处理旧长文 |

> **Known gap（v1.3.2）：** Core9 冻结基线中的近重复抑制 / SQuAD2 弃答 / OverAnswer 仍需在独立评测仓复测。FTS5 现覆盖 knowledge + experience/task/research/notes/transcripts 五张辅助表，knowledge 仍是主要 DB 读路径。

### 用户理解
| 功能 | 说明 |
|------|------|
| **6 类偏好推理** | code_style / response_style / platform / language / depth / tone |
| **用户纠正信号检测** | 中英文关键词匹配纠正信号，触发即时反思 |
| **会话隔离上下文管理** | 每 session_id 独立上下文窗口，LRU 淘汰 + 消息归档 |

### 平台与集成
| 功能 | 说明 |
|------|------|
| **跨框架兼容** | 独立于 LLM，适配 Hermes / OpenClaw / OpenCode / Claude Code |
| **平台感知记忆隔离** | 同平台 ×1.0，跨平台 ×0.5；按用户/项目/会话/主题/领域隔离 |
| **双传输 MCP 网关** | stdio + Streamable HTTP；8 个原生 MCP 工具 |
| **自动捕获 Hook（v1.3.2+）** | Claude Code / OpenCode Hook 将脱敏后的完整 transcript 增量写入 `session_transcripts`（按用户/客户端隔离），context 写入前同样脱敏，Claude 保留 `tool_use`/`tool_result` 摘要；配置 `hooks.capture_transcript` / `hooks.redact_secrets` |
| **记忆 CRUD API** | DELETE 单条/全用户 + TTL 自动清理 |
| **Hermes Agent 深度集成** | MemoryProvider 各版本兼容，每轮自动存取，零 LLM 决策 |

---

### 自动检索触发
EchoMind 记忆系统专门针对*科研方向*的记忆进行了优化，对查询的研究论文、理论模型、研究方法等进行存储。

当查询涉及以下领域*关键词*或相关*语义*时，系统自动检索研究记忆：管理科学、AI、NLP、生物学、计算机、机器人、语音与音频、推荐系统、统计与决策。
*其他学科与关键词均可定制优化*


---

## 🔌  支持框架

| 框架 | 支持方式 | 可靠性 |
|------|----------|--------|
| **Hermes-Agent** | MemoryProvider 插件 (自动, v0.13.0–v0.23.3) | ★★★★★ 100% |
| **OpenClaw** | `skill.yaml` + HTTP API 工具调用 | ★★★★☆ LLM 决策 |
| **OpenCode** | MCP + V1/V2 双插件（自动召回/落库）+ HTTP API | ★★★★★ 100% |
| **Claude Code** | MCP + 插件 Hook（自动召回/落库）+ HTTP API | ★★★★★ 100% |
| **DeepSeek Haeness(DSH)** | MCP stdio 或 HTTP API | ★★★★☆ LLM 决策 |

> **Claude Code / OpenCode 自动记忆（v1.2.21）：** 安装
> [`integrations/`](integrations/) 中的插件后，EchoMind 会在会话开始与每轮提示时
> 自动召回，并在轮次结束时自动落库，无需模型主动调用工具。详见
> [docs/INTEGRATIONS.zh-CN.md](docs/INTEGRATIONS.zh-CN.md) 或
> [博客文章](blog/echomind-client-integrations-article.md)。


---



## 📝 博客

| 日期 | 标题 |
|:-----|:------|
| 2026-12 | [EchoMind v1.3.0：评测与质量体系如何逼出一次读路径重写](blog/echomind-v1.3-read-path-evidence-article.md) |
| 2026-11 | 🔌[EchoMind × Hermes / Claude Code / OpenCode：让长期记忆自动流动](blog/echomind-client-integrations-article.md) |
| 2026-10 | 🔁[EchoMind × Recuris：让记忆学会"归因"，而不只是"总结"](blog/echomind-recuris-absorption-article.md) |
| 2026-08 | 🎯[ EchoMind： 集成 DSH 为长期记忆服务（MCP）— 实施报告](blog/echomind-dsh-mcp-integration-report.md) |
| 2026-08 | 🧠[EchoMind: Markdown 呈现：让 AI 记忆从"黑盒"变为"可读文档"](blog/echomind-markdown-rendering-article.md) |
| 2026-08 | 🎯[ 在"模型军备竞赛"的火线上，老梁的DSH 的插件化是一场豪赌还是一次押对？](blog/dsh-evolution-analysis.md) |
| 2026-08 | 🪞 [EchoMind：自我反思-引导 AI 记忆思考自身](blog/echomind-autoreflection-article-zh.md) |
| 2026-07 | 🪞 [Echomind: Self-Reflective Agent 上篇 —— 反思引擎与记忆生命周期](blog/echomind-reflective-agent-part1-article.md) |
| 2026-07 | 🪞 [Echomind: Self-Reflective Agent 下篇 —— 知识演化与记忆治理](blog/echomind-reflective-agent-part2-article.md) |
| 2026-06 | 🎯[Echomind: RL 强化自学习的记忆系统](blog/echomind-rl-article.md) |
| 2026-05 | 🧠[Memory Engine：为什么每个 AI 智能体都需要一个记忆系统](blog/echomind-agent-memory-article.md) |

*部分内容含AI创作*


---


## 📜 版本历史

| 版本 | 核心要点 |
|:--------|:-----------|
| v1.3.4 | *Phase 0 只读会话工具（默认关闭），基于 `session_transcripts` 的受控 list/search/read；D-lite project scope 规范化（完整路径 canonical、`alias(path)` 输入、可选本地 `project_scope.aliases`）；Hook/MCP/HTTP/Hermes 共用 resolver；`scripts/canonicalize_projects.py` dry-run/apply 迁移并重建 FTS；测试 377 → 385。* |
| v1.3.3 | *注入门控收尾：`notes` 纳入 evidence/gate、reflection enforce 返回实际接受的知识并把阻断项放入 gate 审计、LLM `${VAR}` API Key 初始化修复、新增反思引擎契约部署预检；包含 v1.3.2 后续审计修复；测试 328 → 377。* |
| v1.3.2 | *Phase 0（止血与度量补齐）：LLM 重试策略（永久 4xx 不重试、尊重 `Retry-After`、熔断）；检索 trace → 反思消费；反思 gate 诚实化（DB 作用域命中分、shadow 结论替代自比较）；全表 FTS5 + CJK trigram（experience/task/research/notes/transcripts）；近重复候选抑制 v0；写路径吞吐修复（O(1) 哈希去重、`save_knowledge_batch`、进化缓存增量更新；11× → 1.38×）；跨租户回归；Hook 敏感信息脱敏与完整 transcript 捕获（`core/privacy.py`）。测试 304 → 328。* |
| v1.3.1 | *反射闸门修复（提前 return 丢弃反射）、RL 离线重放（`replay`/`compare_replays`）、`/metrics` RL 可观测性；文档补充 Core9 表与已接受 known gap。* |
| v1.3.0 | *读路径、分块与证据：FTS5/BM25 DB 侧知识检索（作用域过滤 + legacy 回退）；parent/chunk 存储与旧数据去重；HTTP/MCP/Hermes 证据充分性/弃答信号；生命周期移出热路径（BEIR p95 ~77ms、生产 venv startup ~1.9s，目标 <2.5s）；/ready、/metrics、request-id、reindex --rechunk。Known gap：OverAnswer 0.2778（verifier 0.2121）vs 已接受 0.20。* |
| v1.2.22 | *可配置镜像/加载/内容上限（20k/20k/4k）、控制标签注入加固、delete-user 确认、B1/B2 回归覆盖。* |
| v1.2.21 | *Claude Code 与 OpenCode 自动记忆：fail-open Hook 端点（`/api/hooks/claude|opencode`）、Claude Code 插件（SessionStart 简报、逐提示召回、Stop/PreCompact/SessionEnd 幂等落库）、OpenCode V1/V2 双插件（注入召回 + session.idle 落库）、项目/用户来源映射、上下文块限长、集成文档。* |
| v1.2.20 | *适配 Hermes v0.23.1（按 profile 隔离配置/LLM、MemoryProvider 子类、上下文线程、recall/identity 钩子、环境变量 API key、model.default/providers.* LLM 同步）+ 全量审计修复（全局知识召回、删除/清理同步内存、反思上限、任务状态/id、access_count/trust 回填、C2、db.path/pragmas、extract_knowledge 开关）+ 后续修复（CLI 偏好嵌套、trace 行不占上下文配额、配置热更新重建 LLM client、save_config 标量 db/0600、identity_signature 配置派生、RL 游标保留、_safe_bool、分数截断）。* |
| v1.2.19 | *结构化检索 trace（迁移 v12）、组件归因反思（primary_owner/failure_type，双引擎统一）、fingerprint 门（零观测≠信号）、配对 bootstrap 门控知识更新（灰度默认关）。* |
| v1.2.18 | *内部重构：从两个最大模块中抽出纯评分/新颖度助手、生命周期/进化/实体子 Agent、存储 schema/keys/rows——行为不变，全部调用点经委派/重导保留，新增 39 项评分数值单测。* |
| v1.2.17 | *对 v1.2.16 的复核轮 — 全部修复逐个对照真实引擎重验：修复 TTL 绑定数缺陷、优化延迟回收、配置回退一致性复核与反思 batch 钳制复核。* |
| v1.2.16 | *全数据链路审计：退出契约统一、LIMIT 下稀疏标签检索、reflections profile 级删除、删除级联一致、时间戳统一、状态机跨用户隔离、反思 knowledge 持久化与租户化、反思幂等、RL 锁加固、MCP/HTTP/CORS 加固、缓存限界。* |
| v1.2.15 | *深度审计修复：自动反思 / 生命周期状态机 / 知识进化检测死路径复活、知识主键租户隔离、MCP 客户端按会话隔离 + `/mcp` 鉴权、GSPO 改可选、检索路径 LLM 门控（最坏 181s → 5s）。* |
| v1.2.14 | *来源追溯：origin 追踪（传输方式 + 客户端，MCP clientInfo 推断）、tags 过滤（调用方 tags + 自动主题 tags，OR/AND）、来源信封、来源行可见、结构化 `echomind_query`。* |
| v1.2.13 | *深度审查加固：租户隔离、RL 读并发、反思配额原子化、评分统一（freshness 单杠杆、trust 驱动 experience）、配置校验与安全加固。* |
| v1.2.12 | *核心词新颖比例、RL 显著性验证、代码块安全分块。* |
| v1.2.11 | *项目作用域、Hermes 分身隔离、content-hash 知识去重。* |
| v1.2.10 | *反思闭环、真实 RL 信用分配、按用户 meta-state 与日限额、存储索引。* |
| v1.2.9 | *Markdown 记忆档案（9 节 .md）、Hermes v0.20 适配、认知位置生命周期。* |
| v1.2.8 | *自我反思进化：认知状态分类、溯源追踪、架构自诊断。* |
| v1.2.7 | *深度代码审查：42 项 bug 修复与 48 项回归测试。* |
| v1.2.3 | *RL advantage baseline、RCW 源权重分配、知识多样性、profile 导出。* |
| v1.2.2 | *记忆生命周期管理、知识演化追踪、实体抽取、Streamable HTTP MCP。* |
| v1.2.0 | *MCP stdio 网关、艾宾浩斯遗忘曲线、会话隔离、记忆 CRUD。* |
| v1.1.0 | *自我进化引擎 Agent、RL 升级、置信度过滤、多层记忆隔离。* |
| v1.0.10 | *Hermes v0.14.0 完整适配。* |
| v1.0.9 | *OpenClaw / OpenCode / Claude Code 三平台兼容修复。* |
| v1.0.8 | *平台感知记忆、Hermes 适配插件、WAL 并发模式。*

📖 *必看* 完整更新日志：[CHANGELOG.zh-CN.md](docs/CHANGELOG.zh-CN.md)


---
## 🔗 快速链接

| 文档 | 说明 |
|:---------|:-----------|
| [安装指南](docs/INSTALL.zh-CN.md) | 环境要求、一键安装、Hermes 设置、Python 快速上手 |
| [API 参考](docs/API.zh-CN.md) | 全部 20+ HTTP 端点 |

数据存储在 ~/.echomind/memory.db（SQLite 单文件），备份直接复制即可。



## 🔭 愿景

AI 不是工具，是协作者。协作者不应该每次见面都"重新认识你"。

EchoMind Memory Engine 让你的 AI：

- 记得你的风格、偏好和习惯
- 记得你修复过的 bug 和尝试过的方法
- 记得你研究过的论文和理论模型
- 拥有强化学习与反思推理的智能系统，每次交互后越用越聪明
- 这不是一个插件，这是具有*自我反思记忆*的*AI 多智能体记忆神经网络*。


## 📫 联系方式
*email：*[jasonyouatgmaildotcom](mailto:jasonyouatgmaildotcom)

---

## ❓ Q&A *点击展开*

<details>
<summary><b>Hermes Agent分身隔离及常见问题</b></summary>

### Q: 如何在 Hermes 分身（Profile）中使用 EchoMind？

EchoMind v1.1.6+ 支持 Hermes Profile 级别的记忆隔离。

**安装一次即可**：
```bash
./install.sh
```

**自动行为**：
- 默认分身 → 记忆存储在 `profile='default'`
- 其他分身（如 weixin）→ 自动创建符号链接，记忆存储在 `profile='weixin'`
- 两个分身的记忆在同一 `~/.echomind/memory.db` 中，互不干扰
- 历史数据自动归入 `default` profile

**同一分身内按项目隔离**：
```yaml
# hermes config.yaml
memory:
  provider: echomind
  project: echomind  # 可选，同一分身内按项目过滤
```

**手动为新分身建立链接**（如果创建分身在安装之后）：
```bash
ln -s ~/.hermes/plugins/echomind ~/.hermes/profiles/微信分身名/plugins/echomind
```

---

### Q: EchoMind 是否支持 Windows？

支持。v1.1.6+ 已修复跨平台路径解析，Windows 路径（如 `C:\Users\...\profiles\weixin\...`）可正确提取 profile 名称。
如果使用 WSL，路径格式与 Linux 一致。

---

### Q: 多个分身同时使用 EchoMind 会冲突吗？

不会。v1.1.6+ 采用以下机制保障并发安全：
1. **WAL 模式**：SQLite 写前日志，支持多进程并发读
2. **busy_timeout=5000**：遇到锁等待 5 秒
3. **自动重试**：极端情况下指数退避重试 3 次
4. **全链路分身隔离（v1.2.13+）**：知识去重、反馈 RL 权重、删除（单条与用户级）均按 profile 隔离

---

### Q: 如何降级到旧版本？

> ⚠️ **重要**：降级时旧版 SELECT 无 `WHERE profile = ?` 过滤，所有分身数据对默认分身可见。

**安全降级步骤**：
1. 备份 `~/.echomind/memory.db`
2. 清除非 default 数据：
   ```sql
   DELETE FROM task_memory WHERE profile != 'default';
   DELETE FROM user_memory WHERE profile != 'default';
   ```
3. 再回退旧版

**推荐**：保留新版，不做降级。

---

### Q: 数据存储在哪里？如何备份？

所有数据存储在单文件 `~/.echomind/memory.db` 中。备份只需复制该文件：
```bash
cp ~/.echomind/memory.db ~/.echomind/memory.db.backup-$(date +%Y%m%d)
```

---

### Q: 迁移后数据会丢失吗？

不会。SQLite `ALTER TABLE ADD COLUMN ... DEFAULT 'default'` 是 O(1) 元数据操作，不逐行修改数据，存量 37MB 数据完整保留，自动归入 `default` profile。

---

### Q: EchoMind 是否兼容 Hermes v0.16.0？

是。EchoMind v1.1.6+ 已适配 Hermes v0.16.0 新增的 `on_session_switch(rewound=True)` 参数。
当用户执行 `/undo N` 截断对话历史时，EchoMind 自动清空上下文缓存，避免记忆污染。

### Q: EchoMind 是否兼容 Hermes v0.17.0？

是。EchoMind v1.2.0+ 完整支持 Hermes v0.17.0 的 MemoryProvider 接口，包括 `get_config_schema()`、`backup_paths()`、`save_config()` 方法。

### Q: EchoMind 是否兼容 Hermes v0.23.3？

是。EchoMind v1.2.20 适配 v0.23.x 的 `MemoryProvider` 契约（v0.23.1–v0.23.3 逐字节一致）：继承 ABC（同时支持 in-process 与 `plugins.isolation: host`），按 profile 隔离 LLM 配置，避免多 profile gateway 中一个 profile 的 endpoint/api_key 泄漏到另一个（#140058）；后台反思在所属 profile 的上下文中运行；提供 `recall_status`/`identity_signature`/`unavailable_reason`；把 `turn_author`/网关身份记为 provenance；并读取 `hermes memory setup` 写入的 `ECHOMIND_API_KEY` 环境变量。兼容范围：Hermes v0.13.0 – v0.23.3。

</details>

<details>
<summary><b>🌐 MCP 网关设置与常见问题</b></summary>

### Q: 如何将 EchoMind 通过 MCP 连接到 Claude Code？

**本地 stdio 模式**（无需 HTTP 服务）：
```bash
claude mcp add echomind -- python ~/.hermes/skills/echomind-memory/adapters/mcp_gateway.py
```

**远程 HTTP 模式**（需要 `python main.py` 在 8005 端口运行）：
```json
{
  "mcpServers": {
    "echomind": {
      "url": "http://<你的服务器>:8005/mcp",
      "type": "streamableHttp"
    }
  }
}
```

> ⚠️ HTTP MCP 模式需要 EchoMind HTTP 服务保持运行（`python main.py`）。如果服务停止，远程 MCP 连接将不可用。stdio 模式不受影响。

### Q: MCP 有哪些可用工具？

EchoMind 提供 8 个 MCP 工具：

| 工具 | 说明 |
|------|------|
| `echomind_retrieve` | 按查询搜索长期记忆 |
| `echomind_store` | 将交互结果持久化到记忆 |
| `echomind_search` | 搜索会话转录 |
| `echomind_feedback` | 对检索结果提供反馈 |
| `echomind_reflect` | 触发最近记忆的反思 |
| `echomind_query` | 结构化来源查询（project/tags/origin/date，无评分） |
| `echomind_delete` | 删除特定记忆条目 |
| `echomind_health` | 检查服务健康状态 |

### Q: MCP 连接失败怎么办？

1. **stdio 模式**: 检查网关路径是否正确 — `python -c "from adapters.mcp_common import handle_mcp_request"` 应正常运行
2. **HTTP 模式**: 确认 `python main.py` 正在运行，`curl http://127.0.0.1:8005/health` 返回 `"status":"ok"`
3. **认证**: 如果 `echomind_config.yaml` 中配置了 `api_key`，需要设置 `ECHOMIND_API_KEY` 环境变量

### Q: MCP 是否支持 Claude Code 以外的工具？

是。MCP stdio 兼容任何 MCP 客户端（Claude Desktop、Cursor、Cline 等）。远程 HTTP MCP 使用 Streamable HTTP 传输协议，这是 MCP 社区标准协议。

</details>

<details>
<summary><b>🔌 DeepSeek Harness (DSH) 通过 MCP 调用 EchoMind 作为永久记忆引擎</b></summary>

DeepSeek Harness (DSH) 是 DeepSeek 的 agent 框架。EchoMind 内置标准 MCP 网关（stdio + Streamable HTTP），可通过 DSH 的官方桥插件 `@deepseek-ai/dsh-mcp-client` 接入，作为 DSH 的永久记忆引擎。**无需修改 EchoMind 任何代码。**

接入后，EchoMind 的 8 个 MCP 工具会以 `mcp__echomind__<tool>` 形式暴露给 DSH 的 agent：`echomind_retrieve`（检索）、`echomind_store`（存储）、`echomind_search`（搜索）、`echomind_feedback`（反馈，驱动 RL 自优化）、`echomind_reflect`（反思）、`echomind_query`（结构化来源查询）、`echomind_delete`（删除）、`echomind_health`（健康检查）。

> EchoMind 的 `mcp_gateway.py` 实际路径视安装方式而定（Hermes 安装为 `~/.hermes/skills/echomind-memory/`，独立安装以 `pip` 路径为准）。下文以 `<ECHOMIND_DIR>` 占位，请替换为实际目录。

### 方式一：临时启用（测试用）

创建 `echomind.cordis.yml`：

```yaml
- insert:
    - id: memory-echomind
      name: '@deepseek-ai/dsh-mcp-client'
      config:
        serverName: echomind
        transport: stdio
        command: python3
        args: ['<ECHOMIND_DIR>/adapters/mcp_gateway.py']
        cwd: !!js process.cwd()
```

启动 DSH 并临时加载：

```bash
dsh web --patch "$PWD/echomind.cordis.yml"
```

> 实际命令依你的 DSH 安装与 profile 而定（`dsh web` / `dsh headless` / 直接 `dsh`）。

### 方式二：持久化到 DSH profile（推荐长期使用）

将上面的 `insert` 块写入 DSH 的实际补丁文件：

```bash
# 每 profile（<name> 替换为实际 profile 名，如 web / headless）
$DSH_HOME/profiles/<name>/cordis.patch.yml

# 或机器级（所有 profile）
$DSH_HOME/cordis.patch.yml
```

直接编辑该文件并**追加** `insert` 块即可，不要覆盖已有文件（它可能已含其他用户补丁）。

> ⚠️ DSH 的 stdio 桥会剥离疑似凭证的环境变量。如需 API Key 认证，请显式在 `config.env` 传入 `ECHOMIND_API_KEY`，勿依赖 ambient 环境。

### 方式三：远程 HTTP 模式（可选）

若 EchoMind HTTP 服务已在运行（`python main.py`，端口 8005）：

```yaml
- insert:
    - id: memory-echomind
      name: '@deepseek-ai/dsh-mcp-client'
      config:
        serverName: echomind
        transport: streamable-http
        url: http://127.0.0.1:8005/mcp
```

> ⚠️ HTTP MCP 模式需 EchoMind HTTP 服务保持运行（`python main.py`）。stdio 模式不受影响。

### 使用建议

DSH 的 MCP 桥只暴露工具、不挂载生命周期钩子，因此 EchoMind 无法在 DSH 侧自动逐轮注入记忆。请在 DSH 的 agent/system prompt 中加入引导：

> 当用户要求记录某事时，调用 `echomind_store`；当历史信息可能相关时，调用 `echomind_search` / `echomind_retrieve` 并引用结果。

### 验证步骤

1. 启动 DSH，确认 `mcp__echomind__echomind_health` 等工具已注册（工具发现是异步的，请稍候）。
2. 在会话 A 中让模型调用 `echomind_store` 记录一条唯一标记的记忆，确认成功。
3. 新建会话 B（不复制 A），询问该记忆，确认模型调用了 `echomind_search`/`echomind_retrieve` 并返回正确值。
</details>
