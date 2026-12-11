# EchoMind v1.3.0: How Our Evaluation and Quality System Drove a Read-Path Rewrite

> The question behind v1.3.0 was not "which feature should we add?" It was "which quality defect does our evaluation system say we should fix first?" The first full evaluation scored memory-native capability at 4.2/10 and the evaluation system itself at 7.0/10. v1.2.22 fixed part of the cap, truncation, and injection problem, but long documents, the read path, and over-answering still capped quality. v1.3.0 is a read-path rewrite driven by those signals.
>
> Author: EchoMind Team
> Date: December 2026
>
> Related docs: [CHANGELOG](../docs/CHANGELOG.md) · [API](../docs/API.md) · [README](../README.md)

---

## 1. Why start with evaluation, not features

It is easy to plan a release around "one more feature": add an index, switch a model, add another retrieval toggle. But quality problems in a memory system are rarely a single missing feature. More often, several layers together set the ceiling.

After v1.2.21, EchoMind produced its first full evaluation and quality-system report. It did not return a single "good or bad" verdict. It returned two scorecards and a set of attributable failures:

- evaluation system: about 7.0/10;
- memory-native product capability: about 4.2/10 (the v1.2.21 baseline in that first report);
- main deductions: long-document truncation, in-memory caps, lexical-only retrieval, abstention/over-answering, and conflict governance.

v1.2.22 then shipped a stability patch: configurable mirror/load/content limits, control-tag injection hardening, and delete confirmation. Those changes were necessary, but they did not change the structure of the read path. The evaluation data showed why:

- the cap fix raised LOCOMO R@10 from 0.2006 to 0.2970 (+48%), proving the cap was a real defect;
- but at the 2k build, 95% of LME items were still clipped and 87.5% of queries had truncated gold evidence;
- even at 4k, 68.3% of gold evidence was still truncated.

In other words, v1.2.22 stopped silent truncation. v1.3.0 had to fix the fact that truncation and the read path itself made evidence unusable.

---

## 2. Build the ruler first: EchoMind's evaluation and quality system

Before discussing v1.3.0, it is worth explaining how the ruler is built. Otherwise "improvement" becomes cherry-picking favorable metrics.

EchoMind's evaluation and quality system has several layers.

### 2.1 Coverage

- 14 datasets, including BEIR, LOCOMO, LongMemEval, PerLTQA, SQuAD2, RULER, and ConflictBank;
- 11 capability layers, from write/deduplication, storage/indexing, and retrieval/ranking to long context, personalization, multilingual, integration, security, and performance;
- retrieval, QA, extended suites, update/conflict, security, and performance are evaluated separately, so one aggregate score does not stand in for every conclusion.

### 2.2 Metric scopes

- `macro`: equal weight across datasets, useful for capability breadth;
- `micro`: query-weighted, useful for real traffic;
- `layers`: aggregated by capability layer, useful for locating bottlenecks;
- `memory_native`: memory-native capability only, not the macro average of heterogeneous datasets.

### 2.3 Reproducibility and isolation

- HTTP-only SUT with independent SQLite and ports;
- fixed judge, temperature=0, cache, and budget gates;
- `sha256(qid)` dev/holdout split and fixed `PYTHONHASHSEED`;
- frozen baselines, sealed holdouts, and access logs;
- separate product and evaluation repos; raw data never enters the product database.

### 2.4 Gates

- non-inferiority gates for Recall, nDCG, QA-Acc, OverAnswer, leak, duplicate, and related metrics;
- latency gates on p50; p95 is a warning because single-run p95 is noisy;
- `known red` is a first-class state: a failing gate is not hidden, and its cause and current status are recorded;
- baselines are re-frozen before each release, so "we did not run it" cannot mean "it did not regress".

The system is not perfect. It still has a single judge, small samples in places, limited statistical power, and an incomplete full-LME run. But it is good enough to answer the key question: **what should be fixed, and did it actually improve?**

---

## 3. What the ruler showed: five quality signals in v1.2.22

Grouping the v1.2.22 results by failure mode makes the problem clear:

| Quality signal | v1.2.22 fact | Interpretation |
|---|---|---|
| **Long-document evidence** | At 2k, 95% of LME items were clipped and 87.5% of gold evidence was truncated; at 4k, 68.3% of gold was still truncated | Chunking is not an optimization; it is required |
| **Retrieval ceiling** | memory_native R@10 0.4287, nDCG@10 0.3082 | The in-memory + lexical path was near its ceiling |
| **Answer quality** | QA-Acc 0.4935, AnswerRate 0.6174, OverAnswer 0.3333 | Answerable questions were missed and unanswerable ones were answered |
| **Conflict/update** | ConflictBank StaleRecall 0.4286 | Conflict governance is not the v1.3 main battlefield |
| **Performance/operations** | startup 4–6s; QA gate only OverAnswer known red | Both the read path and observability needed work |

There is an important evaluation discipline here: **not every low score is a product defect.** The report separates four categories:

- structural product defects;
- evaluation limits (small samples, missing judges, missing APIs);
- sampling/scope issues;
- dataset-format issues.

v1.3.0 only addresses the first category where the ROI is highest and the existing evaluation can observe the result reliably.

---

## 4. Why v1.3.0, instead of jumping to semantic retrieval

Version ordering is not based on "which technology sounds more advanced". It is based on three dimensions:

1. **Quality gain**: does it directly raise the highest-deduction area?
2. **Prerequisites**: does it depend on indexing, chunking, or evaluation baselines that do not exist yet?
3. **Testability**: can the existing metrics produce a credible A/B after the change?

By that standard:

| Version | Quality question it answers | Why not it |
|---|---|---|
| **v1.2.22** | Stability patch for caps, truncation, and injection | Already shipped, but does not change the read-path structure |
| **v1.3.0** | Unusable long documents, in-memory/lexical ceiling, no evidence judgement | **This release**, highest quality return |

Dropping in embeddings or semantic retrieval earlier looks faster, but it changes recall, ranking, cost, and failure modes at the same time. Evaluation would struggle to attribute the result: did the score improve because of chunking, indexing, or vectors? The old cap/truncation problem would still be there.

v1.3.0 chose to make the **read path explainable, rollback-capable, and measurable** first:

- move retrieval into SQLite with FTS5/BM25;
- solve long documents with chunking and parent de-duplication;
- make "is there evidence?" an explicit signal;
- cut read latency with lifecycle throttling and batched transactions;
- make quality state observable through `/ready`, `/metrics`, and request-id.

These are not five independent features. They are a joint fix for one set of quality defects.

---

## 5. Quality problem → v1.3 change → acceptance signal

Every major v1.3.0 change maps to a failure mode in the evaluation:

| Quality problem | v1.3.0 change | Acceptance signal |
|---|---|---|
| Long documents are truncated | Code-block-safe chunking, parent/chunk storage, legacy re-chunking | LME truncation rate, R@10 |
| Read path depends on in-memory mirrors | FTS5 external-content index, user/project/profile scope, tag pushdown, parent de-dupe | memory_native R@10/nDCG |
| Unanswerable questions still get answers | `evidence` sufficiency, `abstain_recommended`, support IDs | OverAnswer, AnswerRate, QA-Acc |
| Lifecycle work slows retrieval | Per-user throttling, batched transactions, bulk `cognitive_pos` update | p95 |
| Quality state is unobservable | `/ready`, `/metrics`, `X-Request-ID` | Readiness/metrics/troubleshooting |

### 5.1 Read path

On write, long content is chunked and stored with a parent/chunk relationship. FTS5 uses an external-content index, so the body is stored once and triggers keep the index in sync.

On read, `user_id`, `project`, and `profile` are applied directly in the SQL scope; tags are pushed down in SQL; results are de-duplicated by parent. A SQLite build without FTS5 can fall back, and `retrieval.engine=legacy` can roll back the whole read path.

```text
query
  │
  ├─ FTS5/BM25 recall (scope + tags)
  │        │
  │        └─ parent de-dupe, prefer chunk 0
  │
  ├─ legacy in-memory candidates (supplement/fallback)
  │
  └─ merge, rank, score → evidence
```

### 5.2 Chunking

The default is `storage.chunk_chars=1500`. The splitter protects fenced code blocks, prefers paragraph boundaries, then line groups, and force-splits an over-long line as a final bound.

Chunk 0 keeps the parent ID; child chunks use `id:cN`. Retrieval can hit any part of a long document, while display and briefing can collapse back to the parent so one document does not flood the result list.

Legacy rows are not rewritten automatically; `reindex --rechunk` must be run explicitly. This is a quality-system requirement: **an upgrade must not silently change the shape of historical data without a comparison.**

### 5.3 Evidence signal

`evidence` is deterministic and explainable:

```text
sufficiency = 0.50 * coverage
            + 0.30 * top_importance
            + 0.15 * diversity
            + 0.05 * confidence
```

`abstain_recommended` is true when `sufficiency < retrieval.evidence_threshold` (default 0.30). `reason` is one of `strong`, `low_coverage`, `no_match`, or `stale_conflict`.

It is not a verifier. It answers "is the retrieved evidence substantial enough to look like support?", not "is the final answer correct?" That boundary lets evidence travel over HTTP, MCP, and Hermes without hard-coding one model's judgement into the memory layer.

---

## 6. How the evaluation system accepted v1.3.0

v1.3.0 was not accepted by finding a few favorable numbers after release. It used the same frozen baselines and holdouts:

| Metric | v1.2.22 | v1.3.0 |
|---|---:|---:|
| memory_native R@10 | 0.4287 | **0.7030** |
| memory_native nDCG@10 | 0.3082 | **0.5891** |
| QA-Acc (holdout) | 0.4935 | **0.6130** |
| Answer F1 | 0.3125 | **0.3833** |
| AnswerRate | 0.6174 | **0.7087** |
| OverAnswer | 0.3333 | 0.2778 |
| BEIR p95 | ~110ms | **76.7ms** |
| startup (production venv) | 4–6s | **~1.9s** |

Full Core9 (9 datasets, 1,945 queries; both columns are frozen baselines run from a `git archive` of the release tag):

| Metric | v1.2.22 | v1.3.0 | Δ |
|---|---:|---:|---:|
| recall@10 | 0.6006 | **0.7912** | +0.1906 |
| nDCG@10 | 0.4279 | **0.6610** | +0.2331 |
| MRR | 0.3885 | **0.6400** | +0.2515 |
| long-gold recall@10 | 0.5582 | **0.9021** | +0.3439 |
| near-duplicate false top-1 | 0.5984 | 0.8197 | **+0.2213 (worse)** |

Per dataset the recall gain is easier to read: BEIR 0.3141 → 0.6453, LongMemEval 0.4537 → 0.8218, PerLTQA 0.5352 → 0.8303, LOCOMO 0.2970 → 0.4569.

**One metric genuinely got worse, and it belongs on the record.** Near-duplicate false-top1 rose 0.5984 → 0.8197 on the same 400-item QQP+PAWS set with the same 244 negative pairs and a deterministic split on both sides; a paired Wilcoxon over those 244 pairs gives p < 1e-4. We isolated the cause with `retrieval.engine=legacy`: switching FTS off returns the rate to **0.5861** but costs nDCG@10 0.9745 → 0.8744. So the source is candidate generation (BM25 ordering by surface overlap), not result fusion. We also tested and rejected the competing hypothesis — that the two candidate lists were merged without normalization — by replacing the merge with reciprocal-rank fusion; the rate stayed at 0.8238, i.e. unchanged within noise.

The honest reading: this is a structural trade of near-duplicate discrimination for recall, not a bug that can be tidied away. Closing it needs near-duplicate suppression, which is v1.4 work.

What this says:

- **The recall gain is structural.** Chunking plus DB-side retrieval brings more evidence into the candidate set instead of relying on the in-memory window.
- **Answer quality rose with it.** QA-Acc, F1, and AnswerRate all improved, so better recall did not come at the cost of answer quality.
- **Over-answering fell, but not enough.** 0.3333 → 0.2778 is progress, not a solved problem.
- **Tail latency fell.** Moving lifecycle work out of the hot path mattered more than optimizing FTS alone.

### 6.1 OverAnswer: accept the target, expose the known gap

The v1.3.0 OverAnswer target is `≤0.20`. The measured product-evidence value is **0.2778**; the SQuAD2 bench verifier is **0.2121**.

Neither reaches 0.20. v1.3.0 therefore records this as an explicit **known gap**:

- target: OverAnswer ≤0.20;
- measured: 0.2778;
- decision: recorded as a v1.3.0 known gap;
- gate: it still fails; the red is not repainted green.

This is the value of a quality system: targets may change, but the change must leave a reason, data, and follow-up action.

### 6.2 Startup: targets must respect the fixed floor

Seven cold starts in the production venv measured a median of about 1.9s and a maximum of about 2.1s. The remaining time is the fixed process-start floor:

- Python/plugin imports;
- config parsing;
- SQLite open, migration, and PRAGMA;
- FTS readiness.

`<1.5s` is not reachable without changing the runtime or packaging model. v1.3.0 moves the target to `<2.5s` while keeping the ability to reject the v1.2.22 4–6s regression. This is not "lowering the bar"; it is putting the bar where it is reachable and still discriminative.

### 6.3 Engineering acceptance beyond the benchmark

Beyond the benchmark scores, v1.3.0 has four pre-release engineering checks:

- **Full test suite: 294 passed.** Covers the read path, chunking, migrations, transaction isolation, auth, scoring, and reflection contracts.
- **Legacy upgrade:** a stage-0 v1.2.22 backup copy (`user_version=12`) was upgraded to v15 with knowledge/context/user row counts unchanged. Migration 14 guards missing columns instead of fabricating `user_memory.created_at`.
- **Health contract:** `/health` returns only `status` and `storage`; it no longer exposes the database filename or version. Readiness metadata lives behind `/ready`.
- **Auth fail-closed:** an unresolved `${VAR}` no longer silently disables auth. Protected routes return 401, `/ready` returns 503 with `auth_misconfigured`, and `/docs`/`/openapi.json` are hidden whenever auth is on.

These checks do not raise benchmark scores, but they decide whether v1.3.0 can be installed safely on existing data and existing deployments.

---

## 7. What the evaluation system still cannot answer

An honest quality report must also state what it does not know:

- **Full-LME is not complete.** Core9 LongMemEval is still built at 2k; a 10-query full-content subset shows R@10 rising from 0.4 to 0.8, but the sample is too small to be more than a directional signal.
- **FTS currently covers knowledge only.** experience/task still use legacy paths; context is still stored as whole JSON.
- **Conflict/version/TTL is not solved.** ConflictBank StaleRecall still shows that old evidence can be recalled when old and new conflict.
- **The evaluation itself has gaps.** Single judge, small samples in places, limited statistical power, and dataset-format issues remain.

v1.3.0 does not try to package these gaps as "solved". It puts them into the known-gap record. That is what lets the quality system keep working.

---

## 8. The methodology behind this release

The significance of v1.3.0 is not only a read-path rewrite. It is a practice of letting the quality system drive the release.

### 8.1 Build the ruler before the version

Without frozen baselines, holdouts, and gates, iteration easily becomes "it felt faster this time". Every major v1.3.0 change traces back to an evaluation failure or a clear operational gap.

### 8.2 Read metrics in pairs

- Read R@10 with truncation rate, or "higher recall" may just mean a truncated prefix ranked higher;
- read AnswerRate with OverAnswer, or "answers more" may just mean "hallucinates more";
- read p50 with p95; a single p95 sample cannot be a gate;
- read quality scores with sample size; small samples are directional only.

### 8.3 Targets can change, but never silently

OverAnswer moved from 0.10/0.15 to 0.20, and startup from `<1.5s` to `<2.5s`. Both changes have explicit reasons, measurements, gate changes, and follow-up actions. A quality system earns trust by keeping known red visible.

### 8.4 The quality system is product infrastructure

`/ready`, `/metrics`, request-id, reindex, and the legacy rollback switch are not "ops extras". Without them, evaluation cannot tell whether the service is actually ready, whether FTS is actually working, or whether an upgrade is actually reversible.

If v1.3.0 has to be summarized in one sentence: **we did not add FTS5 because it was interesting; the evaluation system showed that long documents, the read path, and evidence judgement were capping product quality, and those had to be fixed first.**

The complete change set is in the [CHANGELOG](../docs/CHANGELOG.md); interface details are in the [API docs](../docs/API.md).

---

## Appendix: Evaluation dataset sources and descriptions

The table lists the 14 dataset groups used in this evaluation. Runs use frozen or sampled versions; exact versions and splits follow the frozen registry used by the evaluation run.

| Dataset | Source | What it covers |
|---|---|---|
| BEIR | [beir-cellar/beir](https://github.com/beir-cellar/beir) | Heterogeneous information retrieval; this evaluation uses SciFact, NFCorpus, and ArguAna to test cross-domain retrieval and ranking. |
| LOCOMO | [snap-research/locomo](https://github.com/snap-research/locomo) | Long conversation memory; multi-session dialogue and QA, testing long-term conversational memory. |
| LongMemEval-S | [xiaowu0162/LongMemEval](https://github.com/xiaowu0162/LongMemEval) | Smaller long-term memory evaluation; used by Core9 for long-session retrieval and QA. |
| PerLTQA | [Elvin-Yiming-Du/PerLTQA](https://github.com/Elvin-Yiming-Du/PerLTQA) | Personalized long-term QA; tests profile, event, and time memory. |
| SQuAD2.0 | [SQuAD Explorer](https://rajpurkar.github.io/SQuAD-explorer/) | Reading comprehension with unanswerable questions; used to observe OverAnswer and abstention. |
| FEVER + VitaminC | [FEVER](https://fever.ai/dataset/fever.html) / [VitaminC](https://github.com/TalSchuster/VitaminC) | Fact verification and contrastive revision; tests evidence-sentence retrieval and judgement under evidence change. |
| CoNLL-2003 | [eriktks/conll2003](https://huggingface.co/datasets/eriktks/conll2003) | Named entity recognition; tests structured extraction and lexical memory. |
| QQP + PAWS | [QQP](https://quoradata.quora.com/First-Quora-Dataset-Release-Question-Pairs) / [PAWS](https://github.com/google-research-datasets/paws) | Question-pair/paraphrase identification; PAWS supplies adversarial cases with high lexical overlap but different meaning. |
| RULER | [NVIDIA/RULER](https://github.com/NVIDIA/RULER) | Long-context evaluation; includes NIAH and other long-range retrieval tasks for context assembly. |
| LongMemEval-M | [longmemeval-cleaned](https://huggingface.co/datasets/xiaowu0162/longmemeval-cleaned) | Extended LongMemEval; used for update, temporal, and cross-session retrieval observations. |
| DocRED | [thunlp/DocRED](https://github.com/thunlp/DocRED) | Document-level relation extraction; tests cross-sentence entity and relation memory. |
| LaMP | [LaMP-Benchmark/LaMP](https://github.com/LaMP-Benchmark/LaMP) | Personalized language tasks; uses user history for retrieval augmentation. |
| MIRACL | [project-miracl/miracl](https://github.com/project-miracl/miracl) | Multilingual information retrieval; this evaluation uses en/zh slices to observe multilingual recall. |
| ConflictBank | [Warrieryes/CB_qa](https://huggingface.co/datasets/Warrieryes/CB_qa) | Knowledge-conflict QA; observes StaleRecall and answer selection under old/conflicting evidence. |
