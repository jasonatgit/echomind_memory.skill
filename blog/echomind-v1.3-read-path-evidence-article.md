# EchoMind v1.3.0：评测与质量体系如何逼出一次读路径重写

> v1.3.0 要回答的不是“再加一个功能”，而是“评测体系说，哪个质量缺陷最该先修”。首份全量评测给产品记忆原生能力 4.2/10、评测体系自身 7.0/10；v1.2.22 修掉了 cap、截断配置和注入的一部分问题，但长文、读路径和过答仍然压着上限。v1.3.0 是沿着这些质量信号做的一次读路径重写。
>
> 作者：EchoMind 团队
> 日期：2026 年 12 月
>
> 相关文档：[CHANGELOG](../docs/CHANGELOG.zh-CN.md) · [API](../docs/API.zh-CN.md) · [README](../README.zh-CN.md)

---

## 一、为什么先讲评测，而不是功能

软件团队很容易从“下一个功能”开始规划版本：加一个索引、换一个模型、再做一个检索开关。但记忆系统的质量问题很少是单点功能缺失，更多是多个环节共同把上限压住。

EchoMind 在 v1.2.21 之后做了第一份全量评测与质量体系报告。它给出的不是一句“好不好”，而是两层分数和一组可归因的失败：

- 评测体系自身：约 7.0/10；
- 产品记忆原生能力：约 4.2/10（首份全量报告的 v1.2.21 基线）；
- 主要扣分项：长文截断、内存上限、纯字面检索、弃答/过答、冲突治理。

v1.2.22 随后做了稳定性止血：镜像/加载/内容上限可配置、注入控制标签加固、删除确认。这些改动必要，但它们没有改变读路径的结构。评测数据也说明了这一点：

- cap 修复让 LOCOMO 的 R@10 从 0.2006 提升到 0.2970（+48%），证明上限确实是实证缺陷；
- 但 2k 构建下 LME 仍有 95% items 被截断、87.5% 查询的 gold 被截断；
- 即便把构建上限提高到 4k，仍有 68.3% 的 gold 被截断。

也就是说，v1.2.22 解决的是“别再静默截断”，v1.3.0 要解决的是“截断和读路径本身让证据不可用”。

---

## 二、先有尺子：EchoMind 的产品评测与质量体系

在讨论 v1.3.0 之前，需要先说明这把尺子是怎么造的。否则“提升”很容易变成挑选有利指标。

EchoMind 的评测与质量体系包含几层：

### 2.1 覆盖面

- 14 个数据集，覆盖 BEIR、LOCOMO、LongMemEval、PerLTQA、SQuAD2、RULER、ConflictBank 等；
- 11 个能力层，从写入/去重、存储/索引、检索/排序，到长上下文、个性化、多语言、集成、安全与性能；
- 检索、QA、扩展、更新/冲突、安全、性能分开评测，不用一个总分代替所有结论。

### 2.2 口径

- `macro`：跨数据集等权，适合看能力面；
- `micro`：按查询加权，适合看真实流量；
- `layers`：按能力层聚合，适合定位瓶颈；
- `memory_native`：只看记忆原生能力，不把异构数据集的宏平均当头条。

### 2.3 可复现与隔离

- HTTP-only SUT，独立 SQLite、独立端口；
- 固定 judge、temperature=0、缓存、预算闸门；
- `sha256(qid)` 切 dev/holdout，固定 `PYTHONHASHSEED`；
- 冻结基线、holdout 封存、访问日志；
- 产品仓与评测仓分离，原始数据不进入产品库。

### 2.4 门禁

- 非劣性门禁：Recall、nDCG、QA-Acc、OverAnswer、leak、duplicate 等；
- 延迟门禁用 p50，p95 只做 warning，因为单次 p95 抖动太大；
- `known red` 是一等公民：门禁失败但不隐藏，明确记录原因和当前状态；
- 每次发布前重冻基线，避免“这次没跑就是没退化”。

这套体系并不完美。它仍有单 judge、部分样本量偏小、统计功效有限、Full-LME 未全量跑完等问题。但它已经足以回答一个关键问题：**最该修什么，修完有没有变好。**

---

## 三、尺子读出了什么：v1.2.22 的五个质量信号

把 v1.2.22 的评测结果按失败模式整理，问题就很清楚：

| 质量信号 | v1.2.22 的事实 | 说明 |
|---|---|---|
| **长文证据** | LME 2k 下 95% items 被截断、87.5% gold 被截断；4k 仍有 68.3% gold 截断 | 分块不是优化项，是必需项 |
| **检索上限** | memory_native R@10 0.4287、nDCG@10 0.3082 | 内存 + 字面路径已接近上限 |
| **答案质量** | QA-Acc 0.4935、AnswerRate 0.6174、OverAnswer 0.3333 | 该答的没答，不该答的硬答，同时存在 |
| **冲突/更新** | ConflictBank StaleRecall 0.4286 | 冲突治理不是 v1.3 的主战场 |
| **性能/运维** | startup 4–6s；QA 门禁仅 OverAnswer known red | 读路径和可观测性都需要补 |

这里有一个重要的评测纪律：**不是所有低分都是产品缺陷。** 报告把低分分成四类：

- 产品结构性缺陷；
- 评测限制（样本太小、缺 judge、缺接口）；
- 采样/口径问题；
- 数据集形态问题。

v1.3.0 只处理第一类里 ROI 最高、且能被现有评测稳定观察到的部分。

---

## 四、为什么是 v1.3.0，而不是直接上语义检索

版本排序不是按“技术看起来多先进”，而是按三个维度：

1. **质量收益**：能不能直接抬高最高扣分项；
2. **前置依赖**：它是否依赖尚未完成的索引、分块或评测基线；
3. **可验证性**：做完之后，现有指标能不能给出可信的 A/B。

按这个标准：

| 版本 | 要回答的质量问题 | 为什么不是它 |
|---|---|---|
| **v1.2.22** | 上限、截断、注入的稳定性止血 | 已发布，但不改变读路径结构 |
| **v1.3.0** | 长文不可用、内存/字面检索上限、无证据判断 | **本次目标**，质量收益最高 |

直接把 embedding 或语义检索塞进来，看起来更快，但会同时改变召回、排序、成本和失败模式，评测上很难归因：分数变好是因为分块、索引，还是因为向量？原来的 cap/截断问题也还在。

v1.3.0 选择先把**读路径变成可解释、可回滚、可评测的基础设施**：

- 用 FTS5/BM25 把检索搬到 SQLite；
- 用分块和 parent 去重解决长文；
- 用 evidence 把“有没有证据”变成显式信号；
- 用生命周期节流和批量事务把读延迟压下来；
- 用 `/ready`、`/metrics`、request-id 让质量状态可观测。

这五件事不是五个独立功能，而是对同一组质量缺陷的联合修复。

---

## 五、质量问题 → v1.3 改动 → 验收指标

v1.3.0 的每项主要改动，都能在评测里找到对应的失败模式：

| 质量问题 | v1.3.0 改动 | 验收信号 |
|---|---|---|
| 长文被截断 | 代码块安全分块、parent/chunk 存储、legacy 行重分块 | LME 截断率、R@10 |
| 读路径依赖内存镜像 | FTS5 外部内容索引、user/project/profile 作用域、tag 下推、parent 去重 | memory_native R@10/nDCG |
| 不该答却硬答 | `evidence` 充分性、`abstain_recommended`、support ids | OverAnswer、AnswerRate、QA-Acc |
| 生命周期拖慢检索 | 按用户节流、批量事务、批量 `cognitive_pos` 更新 | p95 |
| 质量状态不可观测 | `/ready`、`/metrics`、`X-Request-ID` | 就绪/指标/排障 |

### 5.1 读路径

写入时，长内容先分块，再通过 parent/chunk 关系落库；FTS5 使用外部内容索引，正文只存一份，触发器维护索引同步。

读取时，`user_id`、`project`、`profile` 直接进入 SQL 作用域过滤，tag 在 SQL 内下推，召回结果按 parent 去重。没有 FTS5 的 SQLite 构建可以回退，`retrieval.engine=legacy` 也可以整体回滚。

```text
query
  │
  ├─ FTS5/BM25 召回（作用域 + tag）
  │        │
  │        └─ parent 去重，chunk 0 优先
  │
  ├─ legacy 内存候选（补充/回退）
  │
  └─ 合并、排序、打分 → evidence
```

### 5.2 分块

默认 `storage.chunk_chars=1500`。切分时保护 fenced code block，优先按段落、再按行组切分，超长单行做兜底，保证不超过上限。

chunk 0 保留 parent id，子 chunk 使用 `id:cN`。这样检索可以命中长文任意一段，展示和简报又能折叠回 parent，不会让同一文档刷满结果槽位。

旧数据不会被自动改写；需要显式执行 `reindex --rechunk`。这是质量体系的要求：**升级不能在没有对照的情况下偷偷改变历史数据形态。**

### 5.3 证据信号

`evidence` 是确定性、可解释的：

```text
sufficiency = 0.50 * coverage
            + 0.30 * top_importance
            + 0.15 * diversity
            + 0.05 * confidence
```

`abstain_recommended` 在 `sufficiency < retrieval.evidence_threshold`（默认 0.30）时为真。`reason` 会给出 `strong`、`low_coverage`、`no_match` 或 `stale_conflict`。

它不是 verifier。它只回答“检索到的证据够不够像样”，不判断最终答案是否正确。这个边界很重要：它让 evidence 可以被 HTTP、MCP、Hermes 复用，而不会把某个模型的判断硬编码进记忆层。

---

## 六、评测体系如何验收 v1.3.0

v1.3.0 的验收不是在发布后找几个好看的数字，而是沿用同一套冻结基线和 holdout：

| 指标 | v1.2.22 | v1.3.0 |
|---|---:|---:|
| memory_native R@10 | 0.4287 | **0.7030** |
| memory_native nDCG@10 | 0.3082 | **0.5891** |
| QA-Acc（holdout） | 0.4935 | **0.6130** |
| Answer F1 | 0.3125 | **0.3833** |
| AnswerRate | 0.6174 | **0.7087** |
| OverAnswer | 0.3333 | 0.2778 |
| BEIR p95 | ~110ms | **76.7ms** |
| startup（生产 venv） | 4–6s | **~1.9s** |

Core9 全量（9 个数据集、1,945 条查询；两侧均为从发布 tag 的 `git archive` 跑出的冻结基线）：

| 指标 | v1.2.22 | v1.3.0 | Δ |
|---|---:|---:|---:|
| recall@10 | 0.6006 | **0.7912** | +0.1906 |
| nDCG@10 | 0.4279 | **0.6610** | +0.2331 |
| MRR | 0.3885 | **0.6400** | +0.2515 |
| long-gold recall@10 | 0.5582 | **0.9021** | +0.3439 |
| 近重复误排为第一 | 0.5984 | 0.8197 | **+0.2213（变差）** |

单个数据集看，召回提升更直观：BEIR 0.3141 → 0.6453、LongMemEval 0.4537 → 0.8218、PerLTQA 0.5352 → 0.8303、LOCOMO 0.2970 → 0.4569。

**但有一项真的变差了，必须写清楚。** 近重复误排率从 0.5984 升到 0.8197：同一个 400 条 QQP+PAWS 集合、同样 244 条负样本、两侧确定性切分，配对 Wilcoxon 检验 p < 1e-4。我们用 `retrieval.engine=legacy` 做了因果隔离——关掉 FTS 后该比率回到 **0.5861**，代价是 nDCG@10 降到 0.8744。所以根因在**候选生成**（BM25 按字面重叠排序），不在结果融合。我们也验证并否证了"合并层未归一化"这个假设：换成倒数排名融合后比率是 0.8238，等于没变。

结论：这是拿"近重复辨识力"换召回的结构性权衡，不是能顺手修掉的 bug。补齐它需要近重复抑制，属 v1.4。

几个结论：

- **召回提升是结构性的。** 分块 + DB 侧检索让更多证据进入候选，而不是只靠内存窗口。
- **答案质量同步提升。** QA-Acc、F1、AnswerRate 都上升，说明召回改善没有以答案质量为代价。
- **过答下降，但还不够。** 0.3333 → 0.2778 是进步，但距离目标仍有差距。
- **尾延迟下降。** 生命周期移出热路径的效果比单独优化 FTS 更明显。

### 6.1 OverAnswer：接受目标，不掩盖 known gap

v1.3.0 的 OverAnswer 目标是 `≤0.20`，实测产品 evidence 值为 **0.2778**；SQuAD2 的 bench verifier 为 **0.2121**。

两个值都没有达到 0.20。因此 v1.3.0 把它记录为**显式 known gap**：

- 目标：OverAnswer ≤0.20；
- 实测：0.2778；
- 处理：记录为 v1.3.0 known gap；
- 门禁：仍然会失败，不把红色改成绿色。

这是质量体系的价值：目标可以调整，但调整必须留下理由、数据和记录。

### 6.2 startup：目标要服从固定底噪

生产 venv 的 7 次冷启动测得中位数约 1.9s、最大约 2.1s。剩余时间来自固定的进程启动底噪：

- Python/插件导入；
- 配置解析；
- SQLite 打开、迁移、PRAGMA；
- FTS 就绪。

`<1.5s` 在不更换运行时或打包模型的情况下不可达。v1.3.0 把目标调整为 `<2.5s`，同时保留对 v1.2.22 的 4–6s 回归的拒绝能力。这不是“降低要求”，而是把要求放在可达且有区分度的位置。

### 6.3 质量门禁之外的工程验收

评测分数之外，v1.3.0 还有四条发布前工程验收：

- **全量测试：294 passed。** 覆盖读路径、分块、迁移、事务隔离、鉴权、评分与反射契约。
- **旧库升级：** 用 stage-0 的 v1.2.22 备份副本（`user_version=12`）验证升级到 v15，knowledge/context/user 行数不变；迁移 14 对缺失列做存在性守卫，不伪造 `user_memory.created_at`。
- **健康检查契约：** `/health` 只返回 `status` 和 `storage`，不再暴露数据库文件名或版本；就绪元数据由 `/ready` 提供。
- **鉴权 fail-closed：** 未解析的 `${VAR}` 不再静默放行；受保护路由返回 401，`/ready` 返回 503 + `auth_misconfigured`，鉴权开启时 `/docs` 与 `/openapi.json` 隐藏。

这些检查不提高 benchmark 分数，但决定 v1.3.0 能不能安全地装到已有数据、已有部署上。

---

## 七、评测体系仍然回答不了什么

一个诚实的质量报告，必须同时写“不知道”：

- **Full-LME 尚未全量跑完。** Core9 的 LongMemEval 仍按 2k 构建；10 题 full-content 子集显示 R@10 从 0.4 提升到 0.8，但样本太小，只能作为方向信号。
- **FTS 当前主要覆盖 knowledge。** experience/task 仍走 legacy；context 仍以整段 JSON 存储。
- **冲突/版本/TTL 尚未解决。** ConflictBank StaleRecall 仍说明“新旧冲突时会召回旧证据”。
- **评测本身仍有缺口。** 单 judge、部分样本 n 小、统计功效有限、holdout 之外仍有数据形态问题。

v1.3.0 没有试图把这些缺口包装成“已解决”。它把它们写进 known gap 记录，这是质量体系能持续工作的前提。

---

## 八、这次迭代的方法论

v1.3.0 的意义不只是一次读路径重写，更是一次“用质量体系驱动版本”的实践。

### 8.1 先建尺子，再做版本

没有冻结基线、holdout 和门禁，功能迭代很容易变成“这次感觉更快”。v1.3.0 的每个主要改动，都能追溯到一条评测失败或一个明确的运维缺口。

### 8.2 指标必须成对读

- R@10 要和截断率一起看，否则“召回高”可能只是把被截断的短前缀排上来了；
- AnswerRate 要和 OverAnswer 一起看，否则“更敢答”可能只是更会硬答；
- p50 要和 p95 一起看，单次 p95 抖动不能当门禁；
- 质量分数要和样本量一起看，小样本只能作方向。

### 8.3 目标可以调整，但不能静默调整

OverAnswer 目标从 0.10/0.15 调整到 0.20，startup 从 `<1.5s` 调整到 `<2.5s`，都有明确理由、实测数据、门禁变化和记录。质量体系的可信度，来自它敢把 known red 留在台面上。

### 8.4 质量体系本身也是产品基础设施

`/ready`、`/metrics`、request-id、reindex、legacy 回滚开关，这些不是“运维附属品”。没有它们，评测无法判断服务是否真的就绪，FTS 是否真的在工作，升级是否真的可回滚。

如果只用一句话总结 v1.3.0：**不是我们想加一个 FTS5，而是评测体系告诉我们，长文、读路径和证据判断已经把产品质量压到上限，必须先修这三件事。**

完整变更见 [CHANGELOG](../docs/CHANGELOG.zh-CN.md)，接口细节见 [API 文档](../docs/API.zh-CN.md)；本文的评测数字与 known gap 同发布记录口径一致。

---

## 附录：评测数据集地址与说明

下表列出本轮评测涉及的 14 组数据集。实际运行使用冻结或采样版本，版本与切分以评测运行时的 frozen registry 为准。

| 数据集 | 地址 | 简要说明 |
|---|---|---|
| BEIR | [beir-cellar/beir](https://github.com/beir-cellar/beir) | 异构信息检索基准；本评测使用 SciFact、NFCorpus、ArguAna 子集，衡量跨域检索与排序。 |
| LOCOMO | [snap-research/locomo](https://github.com/snap-research/locomo) | 长对话记忆基准；多会话对话与问答，衡量长期对话记忆。 |
| LongMemEval-S | [xiaowu0162/LongMemEval](https://github.com/xiaowu0162/LongMemEval) | 长程记忆评测的较小规模版本；用于 Core9 的长会话检索与问答。 |
| PerLTQA | [Elvin-Yiming-Du/PerLTQA](https://github.com/Elvin-Yiming-Du/PerLTQA) | 个性化长期问答；测试用户画像、事件与时间记忆。 |
| SQuAD2.0 | [SQuAD Explorer](https://rajpurkar.github.io/SQuAD-explorer/) | 阅读理解；包含不可回答题，用于观察 OverAnswer 与弃答。 |
| FEVER + VitaminC | [FEVER](https://fever.ai/dataset/fever.html) / [VitaminC](https://github.com/TalSchuster/VitaminC) | 事实核查与对比修订；测试证据句检索和证据变化下的判断。 |
| CoNLL-2003 | [eriktks/conll2003](https://huggingface.co/datasets/eriktks/conll2003) | 命名实体识别；测试结构化抽取与词法记忆。 |
| QQP + PAWS | [QQP](https://quoradata.quora.com/First-Quora-Dataset-Release-Question-Pairs) / [PAWS](https://github.com/google-research-datasets/paws) | 问题对/复述识别；PAWS 提供词面重叠但语义不同的对抗样本。 |
| RULER | [NVIDIA/RULER](https://github.com/NVIDIA/RULER) | 长上下文评测；包含 NIAH 等长距离检索任务，观察上下文装配。 |
| LongMemEval-M | [longmemeval-cleaned](https://huggingface.co/datasets/xiaowu0162/longmemeval-cleaned) | LongMemEval 的扩展版本；用于更新、时序与跨会话检索观察。 |
| DocRED | [thunlp/DocRED](https://github.com/thunlp/DocRED) | 文档级关系抽取；测试跨句实体与关系记忆。 |
| LaMP | [LaMP-Benchmark/LaMP](https://github.com/LaMP-Benchmark/LaMP) | 个性化语言任务；用用户历史做检索增强。 |
| MIRACL | [project-miracl/miracl](https://github.com/project-miracl/miracl) | 多语言信息检索；本评测使用 en/zh 等分片观察多语言召回。 |
| ConflictBank | [Warrieryes/CB_qa](https://huggingface.co/datasets/Warrieryes/CB_qa) | 知识冲突 QA；观察新旧/冲突证据下的 StaleRecall 与答案选择。 |
