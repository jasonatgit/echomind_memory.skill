# EchoMind Changelog

## v1.3.4 — Phase 0 Session Tools & Project Scope Canonicalization (2026-12-24)

Patch release. No schema migration (`user_version` stays 15). Tests **377 → 385 passed**.

### Changes

| Area | Change |
|------|--------|
| **Phase 0 session tools** | Added gated read-only `echomind_sessions_list` / `echomind_sessions_search` / `echomind_sessions_read` MCP tools and HTTP endpoints over `session_transcripts`; default `retrieval.session_tools.enabled: false`; user/project/profile scoped with pagination, truncation, and offline evaluation script `scripts/phase0_session_eval.py`. |
| **Project resolver** | `core.provenance` now normalizes project paths, parses `alias(path)` input, resolves optional local `project_scope.aliases`, and provides short display names. Path-like inputs keep a normalized full-path canonical value; no silent 64-char truncation. |
| **Entrypoints** | Hook, MCP, HTTP (`retrieve`/`store`/`query`/session tools/search-sessions) and Hermes now use the shared resolver. MCP `echomind_query` and HTTP `QueryRequest.project=None` still mean "do not filter by project". |
| **Config** | Added optional `project_scope.aliases` mapping (empty template in repo; machine-specific mappings stay in local config). |
| **Migration tool** | Added `scripts/canonicalize_projects.py`: dry-run by default; `--apply` backs up the DB, updates mapped project values across seven tables, syncs metadata/envelopes, and rebuilds FTS indexes. |
| **Tests** | Added session-tool, resolver, entrypoint, and migration tests; `385 passed`. |

---

## v1.3.3 — Injection Gate Follow-ups, Notes Evidence & LLM Key Init (2026-12-23)

Patch release. No schema migration (`user_version` stays 15). Tests **328 → 377 passed**.

### Fixes

| Area | Change |
|------|--------|
| **Notes evidence and gate** | `notes` is now included in `core.evidence._EVIDENCE_SOURCES`, `injection_gate.VALID_GATE_SOURCES`, and the default `gate_sources` list. Research notes now participate in evidence sufficiency and can be gated like knowledge/experience/research. |
| **Reflection enforce output** | When the reflection admission gate rejects knowledge in enforce mode, blocked `new_knowledge` / `procedural_rules` are removed from returned and persisted reflection fields, while original model output stays available under `gate.blocked_items` for audit. HTTP reflection counts now match accepted content. |
| **LLM env-backed API key** | `LLMClient._resolve_api_key` now expands `${VAR}` through the shared config helper instead of a local regex without a capture group. A missing variable resolves to `""` without `IndexError`; an unresolved reference logs a warning. |
| **Reflection engine deployment preflight** | Added `scripts/check_reflection_engine.py`. When a compiled reflection engine is installed, it verifies `_REFLECTION_ENGINE_FEATURES` (`trace_context`, `reflection_gate`, `reflection_meta`) and fails the preflight instead of silently falling back. |
| **Included from v1.3.2 follow-up commits** | The v1.3.2 follow-up audit fixes listed below (reflection contract, aux FTS scope, hook redaction, write path, RL/LLM/near-dup fixes) ship in this release. |
| **Tests** | **377 passed**. |

---

## v1.3.2 — Phase 0: Stop-the-bleeding & Measurement Baseline (2026-12-19)

Patch release. **No `user_version` migration** (stays v15); adds 5 auxiliary FTS5 virtual tables + trigram shadow indexes (idempotently created at startup; rollback via `retrieval.fts_all_tables` / `fts_trigram_enabled`). Tests **304 → 328 passed** (+24 new cases).

### Core changes (P0-A ~ P0-I)

| Item | Area | Change |
|---|---|---|
| P0-A | LLM retry & circuit breaker | `core/llm_client.py`: permanent 4xx (400/401/403/404/405/409/422) fail immediately without retry; 429/5xx honour `Retry-After` (seconds or HTTP-date) with jittered exponential backoff; circuit opens after `circuit_fail_threshold` consecutive failures (`circuit_cooldown_s`), resets on success; `reset_runtime_state()` added |
| P0-B | Retrieval trace → reflection consumer | `sqlite_store.get_retrieval_traces_batch()`; `get_recent_episodic()` attaches compact traces per session; `_prepare_reflection_context()` injects trace summaries; `_process_reflection()` outputs `trace_used` / `retrieval_traces` and writes them into reflection meta |
| P0-C | Honest gate + RL window observed scope | `_entry_hit_scores()` reads SQLite `knowledge_memory` first (strict `user_id` scope; only `access_count > 0` rows count as observed); gate no longer runs `held_out_paired_gate(items, items)` self-comparison — reports `shadow` / `insufficient` without discarding reflections; `_maybe_verify_improvement()` computes `observed` within the last-50 `hit_history` time window |
| P0-D | Full-table FTS + CJK trigram | `sqlite_store` adds external-content FTS5 for `experience_fts` / `task_fts` / `research_fts` / `notes_fts` / `transcripts_fts` + matching `*_fts_trigram` (when SQLite supports it); new `search_experience_fts` / `search_task_fts` / `search_research_fts` / `search_notes_fts`; `search_transcripts` prefers FTS with LIKE fallback; `search_knowledge_fts` uses trigram for CJK (short <3-char queries fall back to LIKE); `retrieve_for_task` merges DB FTS with legacy candidates; `get_table_names()` excludes all `%_fts%` internal tables |
| P0-E | Near-duplicate suppression v0 | New `core/retrieval/near_dup.py` (`simhash64` / `hamming_distance` / `collapse_near_duplicates`): within same `(user_id, project, profile)` scope clusters by SimHash Hamming distance + Jaccard, keeps chunk-0 / higher-coverage / higher-trust representative, records dropped ids in `near_dup_ids`; wired into `retrieve_for_task` before scoring (`retrieval.near_dup` configurable) |
| P0-F | Write-path throughput hot spots | `knowledge_agent.add_document()` drops full `store.items()` scan (O(1) hash lookup, fallback only when `_content_index` empty); new `SqliteStore.save_knowledge_batch()` (one lock, one owner SELECT + executemany) used by `store()`; `evolution_agent.note_content()` incrementally updates known-term caches instead of invalidation; `evolution_agent.detect()` prefers DB FTS candidates |
| P0-G | Cross-tenant isolation regressions | New regression tests for cross-tenant store/retrieve, `get_recent_episodic` traces, `_entry_hit_scores`, and hook transcript storage keys |
| P0-H | Hook redaction & transcript capture | New `core/privacy.py` (`redact_secrets` / `redact_messages`); `adapters/hooks_api.py` gains `_capture_transcript()` persisting redacted full-transcript deltas in `session_transcripts` (keyed `stable_memory_key(user_id, f"{client}:{session_id}")`), plus `read_claude_transcript_full()` preserving `tool_use` / `tool_result` summaries; `hermes_provider.on_session_end` redacts before saving transcripts; new config `hooks.capture_transcript` / `hooks.redact_secrets` / `hooks.transcript_max_messages` |
| P0-I | Docs & version sync | 5 version files synced to `1.3.2`; updated `AGENTS.md`, `docs/API*.md`, `docs/INTEGRATIONS*.md`, `echomind_config.yaml`, `config.example.yaml`; old roadmap `doc/EchoMind演进规划-v1.3-v2.0.md` archived under `doc/archive/` |

### v1.3.2 follow-up audit fixes (included in v1.3.3, 2026-12-23)

Second-pass verification of v1.3.2 found and fixed the following contract/isolation gaps (all regression-tested; no schema migration, `user_version` stays 15):

| Area | Fix |
|------|-----|
| **Reflection engine contract (V132-H-1)** | Reflection engine selection now requires explicit contract markers (`trace_context`, `reflection_gate`, `reflection_meta`); an older engine artifact without them falls back to the built-in engine so trace→prompt, gate verdict, and reflection meta are never silently dropped. |
| **Reflection gate & output fields (V132-H-4)** | `ReflectionOutput` gains `gate`, `trace_used`, `retrieval_traces` (survives coercion/API); `enforce` now blocks only gate-governed knowledge writes when a real paired verdict rejects them (insights/preferences still consumed), `get_gate_paired_samples()` is an explicit store interface returning `None` until real before/after evidence exists, and reflection `meta` persists `gate`. |
| **Aux FTS tenant scope (V132-H-2/H-8/M-4)** | Auxiliary table FTS (`experience/task/research/notes/transcripts`) is strictly `user_id=` scoped (no `'default'` sharing) with exact project/profile matching; transcripts merge FTS with LIKE supplements when FTS is incomplete and keep strict project filtering; task/research/notes FTS expose `origin_platform`/`origin_client`. |
| **Task-history dedup & notes retrieval (V132-H-3/M-3)** | `task_history` merge deduplicates by raw `task_id` (no FTS+legacy duplicate injection); research notes are retrieved and scored (`notes` source) when `requires_research` is set. |
| **Hook redaction & capture (V132-H-5/H-6/M-7)** | Redaction covers JSON/escaped JSON keys, `Authorization: Basic`, escaped quotes, and text blocks while preserving non-secret identifiers (`max_tokens`, `token_count`, `tokenizer`, `input_tokens`, `token_limit`); `_store_messages` / Hermes memory writes redact before persisting; transcript merge preserves legitimate repeated short messages; hook config reads per-agent `agent.cfg`. |
| **Write path (V132-H-7)** | `save_knowledge_batch` rejects intra-batch duplicate ids across owners and returns the true written-row count (same-owner duplicates collapse, last wins). |
| **RL / LLM / near-dup (V132-M-1/M-2/M-6)** | `_maybe_verify_improvement` observed count is bounded to the hit-history window (`>= oldest AND <= newest`) and the regression test asserts the observed count; `near_dup._tokens` excludes stopwords; `LLMClient` honors explicit `0` numeric config values and resets to half-open after the circuit cooldown. |

### New config keys

- `llm.retry_attempts` (3), `llm.retry_base_sleep` (0.5), `llm.retry_max_sleep` (30.0), `llm.circuit_fail_threshold` (5), `llm.circuit_cooldown_s` (30.0)
- `reflection.gate_mode` (`shadow`), `reflection.gate_enforce` (`false`), `reflection.min_confidence` (0.65)
- `retrieval.near_dup.enabled` (`true`), `retrieval.near_dup.similarity_threshold` (0.90), `retrieval.fts_all_tables` (`true`), `retrieval.fts_trigram_enabled` (`true`)
- `hooks.capture_transcript` (`true`), `hooks.redact_secrets` (`true`), `hooks.transcript_max_messages` (200)

### Measured & regressions

- Full suite: **328 passed** (304 baseline + 24 new in `tests/test_v132.py`); `TestKnowledgeFtsUpdateTrigger` adapted for dual-index trigger count (17 vs single-index 9).
- Throughput check (temp DB, 80 long docs ~10 chunks each, no LLM): first-half avg 13.2ms → second-half avg 18.2ms, **ratio 1.38×** (was ~11× decay).
- Backward compatible: `retrieval.engine=legacy` / `fts_all_tables=false` / `near_dup.enabled=false` / `hooks.capture_transcript=false` independently rollback-able; `PRAGMA user_version` stays 15.

## v1.3.1 — Reflection Gate Fix, Offline Replay & RL Observability (2026-12-11)

Patch release. No schema migration. **294 → 304 tests**.

### Fixes

| Area | Change |
|------|--------|
| **Reflection gate discarded reflections** | The admission gate returned early whenever the evidence window was empty, skipping the whole "consume the reflection" block below it. With `reflection.gate_enabled` on, reflections therefore vanished — no semantic merge, no preference update, nothing persisted — instead of merely declining to admit new knowledge. Abstaining on admission and discarding the result are now separate decisions. The regression test is shown to fail against the old early return |

### Self-learning

| Area | Change |
|------|--------|
| **Offline replay** | `RLWeightOptimizer.replay()` / `compare_replays()` re-run a feedback log on a throwaway optimizer, so sweeping `learning_rate` / `decay_factor` never mutates the live policy. The real update path calls `snapshot_policy()` and advances the LR/exploration schedules and per-user history; replaying on the shared instance would corrupt the very trajectory it is meant to measure |
| **RL observability** | `/metrics` now exposes per-dimension weights (`echomind_rl_weight`), `echomind_rl_update_count`, `echomind_rl_divergence` and `echomind_hit_rate`. Whether learning was progressing or merely oscillating was previously unobservable from outside the process |

### Documentation

- Core9 suite table (9 datasets, 1,945 queries) added to both changelogs and both read-path articles. Both columns are frozen baselines run from a `git archive` of the release tag, so the two sides differ only in product code.
- Records three previously undisclosed gaps: the near-duplicate precision regression (0.5984 → 0.8197, accepted as a recall/precision trade-off with its causal evidence — disabling FTS recovers 0.5861 but costs nDCG@10 0.9745 → 0.8744, and reciprocal-rank fusion was tested and rejected at 0.8238), abstention never being measured end-to-end (`abstention_failure_rate` 1.0000 across v1.2.22 and v1.3.0), and chunked-ingestion throughput decaying ~11× on untruncated LongMemEval input (~9.5 chunks per item).

## v1.3.0 — Read Path, Chunking & Evidence Signal (2026-12-09)

Minor release. Schema migrations v13 → v15. 201 → **294 tests**.

### Highlights

| Area | Change |
|------|--------|
| **DB-side read path** | FTS5/BM25 knowledge retrieval with external-content index + triggers; scoped user/project/profile filters; tag pushdown; legacy fallback and CJK DB-side n-gram fallback |
| **Chunking** | Long knowledge is split before storage (code-block safe), with `parent_id/chunk_index/chunk_total`; parent-level dedupe; legacy 2k/4k prefix detection prevents duplicate rows |
| **Evidence signal** | `retrieve` returns `evidence` (`sufficiency`, `coverage`, `abstain_recommended`, `reason`, `support_ids`); HTTP, MCP, `main.py` and Hermes expose it. Optional client-side verifier is used in the QA harness |
| **Performance** | Lifecycle sweep removed from the read hot path (per-user throttle + batched cognitive_pos updates); default hot cache 500/context 20. BEIR p95 76.7ms, LOCOMO 56.6ms, PerLTQA 33.4ms |
| **Observability** | `/ready`, `/metrics` (physical table + FTS rows), request-id correlation, authenticated readiness |
| **Ops** | `echomind reindex --rechunk` for legacy long rows; partial/failed status and rollback-safe retries |

### Measured results (OSS, v1.2.22 → v1.3.0)

| Metric | v1.2.22 | v1.3.0 |
|---|---:|---:|
| memory_native R@10 | 0.4287 | **0.7030** |
| memory_native nDCG@10 | 0.3082 | **0.5891** |
| QA-Acc (holdout) | 0.4935 | **0.6130** |
| Answer F1 | 0.3125 | **0.3833** |
| AnswerRate | 0.6174 | **0.7087** |
| BEIR p95 | ~110ms | **76.7ms** |
| startup (production venv, median; target <2.5s) | 4–6s | **~1.9s** |

#### Core9 suite (9 datasets × 1,945 queries)

`memory_native` above covers one layer; the table below is the whole Core9
suite averaged across all nine datasets (recall/nDCG/hit are computed over the
1,578 queries that carry gold labels; the rest are negative or abstention
cases). Both columns are
frozen baselines run from a `git archive` of the release tag
(`oss-v1.2.22-r0.5`, `oss-v1.3.0-final-r0.5`), so the two sides differ only in
product code.

| Metric | v1.2.22 | v1.3.0 | Δ |
|---|---:|---:|---:|
| recall@10 | 0.6006 | **0.7912** | +0.1906 |
| nDCG@10 | 0.4279 | **0.6610** | +0.2331 |
| MRR | 0.3885 | **0.6400** | +0.2515 |
| hit@10 | 0.6569 | **0.8447** | +0.1877 |
| long-gold recall@10 | 0.5582 | **0.9021** | +0.3439 |
| answer_support@5 | 0.4550 | 0.4769 | +0.0218 |
| near-duplicate false-top1 | 0.5984 | 0.8197 | **+0.2213 (worse)** |

Per-dataset recall@10 gains: BEIR 0.3141 → 0.6453 (+105%), LongMemEval
0.4537 → 0.8218 (+81%), PerLTQA 0.5352 → 0.8303 (+55%), LOCOMO 0.2970 →
0.4569 (+54%), RULER-NIAH 0.5000 → 0.7667 (+53%).

The near-duplicate row is a real trade-off, not noise: the same 400-item
QQP+PAWS set, the same 244 negative pairs, and a deterministic split on both
sides. A paired Wilcoxon test over those 244 pairs gives p < 1e-4 with a mean
shift of −0.234, and running the same tag with `retrieval.engine=legacy`
returns the rate to **0.5861** while dropping nDCG@10 to 0.8744. The cause is
candidate generation, not result fusion: BM25 orders by surface overlap, so a
near-duplicate that is lexically close but semantically unrelated can outrank
the correct item. An earlier hypothesis that the two candidate lists were
merged without normalization was tested by replacing the merge with
reciprocal-rank fusion; it left the rate at 0.8238, i.e. unchanged within
noise. Closing this gap needs near-duplicate suppression, which is v1.4 work.

**Startup target change (<1.5s → <2.5s):** seven cold starts of the v1.3.0 working tree in the production venv measured a median of ~1.9s and a max of ~2.1s on the test host. The remaining time is the fixed process-start floor — Python/plugin imports, config parsing, SQLite open/migration/PRAGMA and FTS readiness — not retrieval, so <1.5s was not attainable without a different runtime/packaging model. <2.5s still rejects the v1.2.22 4–6s regression and leaves headroom for slower hosts. The benchmark's `startup_ms` includes harness setup, so it is reported separately rather than used as the release gate.

### Known gaps (accepted, tracked for v1.3.1)

- **Near-duplicate precision**: Core9 `near-duplicate false-top1` rises 0.5984 → **0.8197** (lower is better). Accepted with the recall gain above rather than silently omitted: disabling FTS recovers 0.5861 but costs nDCG@10 0.9745 → 0.8744 on the same set. Proper fix (near-duplicate suppression in candidate generation) is v1.4.
- **Abstention**: measured for the first time in v1.3.1 (see below). Before that the harness scored abstention as "did the result list come back empty?", which no version of the product does, so `abstention_failure_rate` was pinned at **1.0000** across v1.2.22 and v1.3.0 and carried no information. Now that `evidence.abstain_recommended` is read, the signal separates sharply by dataset: FEVER+VITAMINC abstains on **8/55** impossible questions (0.1455) while SQuAD2 abstains on **0/68** — the latter is a real capability gap, not a measurement gap.
- **Chunked-ingestion throughput**: with build-time truncation disabled (`clip_chars=100000`), LongMemEval items split into **~9.5 chunks each** (2,250 parents → 21,400 rows, avg 1,097 chars/chunk, 215 MB DB) and ingest throughput decayed roughly 11× from the first half to the second. Core9 does not hit this because its LongMemEval input is still built at 2k (one chunk per item). Needs profiling before long-document deployments are recommended.
- **OverAnswer**: target is ≤0.20; v1.3.0 product-evidence value is **0.2778** (SQuAD2 bench verifier 0.2121). Release decision: accepted as an explicit known gap, not silently waived. Answer-shape/stronger verifier is v1.3.1 work.
- **Full-LME**: the Core9 LongMemEval input is still built at 2k; a 10-query full-content subset shows R@10 **0.8 vs 0.4** for v1.2.22, but a full LongMemEval run did not complete in the available window.
- **Coverage**: FTS mainly covers knowledge; experience/task still use legacy paths. Context is still stored as full JSON. Conflict/version resolution remains v1.4 work.

### Breaking / behavioral changes

- `/health` is now liveness-only and no longer returns `db` or `version`; use `/ready` for readiness metadata. This changes the public health-check contract.
- If `server.api_key` is a `${VAR}` reference that resolves empty, the service now fails closed: protected API/MCP/hook routes return **401**, `/ready` returns **503** with `auth_misconfigured`, and `/docs`, `/redoc`, `/openapi.json` return **404**. An explicitly empty key still disables auth.

### Migration / compatibility

- Migration v13 adds chunk columns and scope indexes; migration v14 normalizes on-disk timestamps to one canonical format (only values SQLite can parse; malformed legacy values are left untouched); migration v15 adds indexes for the `ORDER BY` columns and the normalized scope predicate. All three are additive and idempotent — no destructive migration. FTS remains external-content and is rebuilt/backfilled idempotently.
- `retrieval.engine=legacy` is a rollback switch; FTS5-less SQLite falls back to DB LIKE/legacy.
- Existing long rows are not auto-rechunked; run `reindex --rechunk` explicitly.
- Verified against Hermes v0.23.3, Claude Code 2.1.331, OpenCode 1.19.6 (plus OpenCode 2.x V2 path pending runtime verification).

### Follow-up defect fixes

An independent audit of the v1.3.0 read path found defects the release benchmarks could not surface, because they degrade silently rather than lowering a score. The items below are fixed in the follow-up commits; each was reproduced on a temporary database first, and the storage ones are covered by a regression test that was shown to fail against the unfixed code. Schema migration **v14** normalizes timestamp formats and **v15** adds indexes; migration 14 now checks column existence first, so a database upgraded from v1.2.22 whose `user_memory` predates `created_at` skips that one UPDATE instead of aborting the upgrade. Both migrations are applied idempotently on open.

| Area | Change |
|------|--------|
| **Transaction scope** | `transaction()` no longer relies on process-global state: the batch flag is thread-local and the same thread reuses the outer transaction, so a nested helper can never commit early or roll back a caller's batch |
| **Reflection persistence scope** | Reflection-derived knowledge is written to the source records' project/profile instead of landing in the shared default bucket, so a reflection from a scoped session no longer becomes globally visible |
| **Delete atomicity** | `delete_memory`, `delete_user_memories` and `delete_expired` run their multi-table cascades inside one transaction — a mid-way failure used to leave a user's memory half-erased with no rollback |
| **TTL sweep safety** | `_expired()` now treats only a timestamp that parses **and** predates the cutoff as expired. An unparseable value (legacy garbage, truncated ISO string, hand-edited row) is kept instead of being hard-deleted |
| **Read-path locking** | Every loader and search entry point takes the store lock; previously reads shared the connection unlocked, risking `recursive use of cursors not allowed` under concurrent traffic |
| **Loader bounds** | `load_research_notes` was the only loader without a `LIMIT` and read the whole table; it is now bounded by `storage.load_limit` like its siblings |
| **Scoped-read indexes** | Migration v15 adds `idx_context_updated`, `idx_transcripts_updated`, `idx_evolution_created`, `idx_context_user_updated`, `idx_transcripts_user_updated` and `idx_knowledge_scope_norm`. Ordering by `updated_at` (and filtering by user/profile) no longer costs a full scan plus a temp B-tree |
| **Scope predicates** | The tenant/project/profile predicate was an OR-chain (`user_id = ? OR user_id = 'default'`, `project = ? OR project IS NULL OR project = ''`), which SQLite can only use for an index's first column. It is now written as `IN` over a normalized value — the same result set, verifiable by a differential test over 216 scope combinations, but seekable |
| **Lexical fallback** | `search_knowledge_like` no longer evaluates its `LIKE` patterns twice (the second OR-chain filtered nothing, since the score already required ≥1 hit) and always produces well-formed SQL when no scope argument is supplied |
| **FTS update trigger** | The knowledge FTS trigger is now `AFTER UPDATE OF content, id, user_id, project, profile, tags` with a `WHEN old IS NOT new` guard. Lifecycle updates (`trust_score`, `access_count`, `last_access_at`) fired on every retrieve and re-indexed unchanged text twice per row |
| **Config robustness** | A config whose root node or a section is not a mapping no longer crashes construction or `get_section()`; the invalid section falls back to the documented defaults (`storage: [1,2,3]` and `retrieval: "oops"` both load cleanly) |
| **Legacy schema upgrade** | Migration 14 verifies that the target table/column exists before issuing its timestamp-normalizing `UPDATE`. A v1.2.22 database whose `user_memory` came from the old composite-PK rebuild has no `created_at`; that one statement is skipped instead of aborting the whole upgrade. The migration was exercised against a copy of the stage-0 v1.2.22 backup (`user_version=12`): it reached v15, kept all row counts, and left `user_memory` without a fabricated timestamp column |
| **Auth fail-closed** | Authentication is now a three-state decision: explicit empty key = off; literal/resolvable key = on; `${VAR}` reference that resolves empty = `misconfigured`. In the misconfigured state every protected API/MCP/hook route returns 401, `/ready` returns 503 with `auth_misconfigured`, and the key comparison uses `hmac.compare_digest`. A typo in the variable name can no longer silently disable authentication |
| **Liveness and docs exposure** | `/health` is liveness-only (`status`, `storage`) and no longer exposes the database filename or version. FastAPI's `/docs`, `/redoc`, and `/openapi.json` return 404 whenever auth is enabled or misconfigured; they remain available only in explicit no-auth mode |
| **Batch semantic scoring** | `_batch_score_inner` now parses explicit `[i] score` labels by index, accepts plain space-separated replies when labels are absent, and falls back to per-item scoring on a count/label mismatch instead of silently zero-padding or reading prompt indexes as scores |
| **Weight loading** | `load_weights_for_user` clamps numeric values to `_WEIGHT_SPEC`, replaces non-finite/non-numeric values with defaults, and projects the result onto the feasible region (sum = 1 and every dimension in range). A corrupt row such as `relevance=99 / recency=-5` can no longer reverse relevance scoring |
| **Fallback reflection prompt** | The English and Chinese `reflect` templates now include required `confidence` (0.0–1.0), and `ReflectionOutput.confidence` has a safe 0.7 default for older callers |
| **Tests** | The v1.3.0 release commit collected 280 tests; the follow-up fixes bring the suite to **294 passed**. New coverage includes auth fail-closed states, v13 migration-upgrade from a legacy `user_memory`, label-paired batch scoring, reflection prompt/model confidence, weight clamping/normalization, and hidden docs under auth. `tests/test_storage.py` remains at 57 (delete atomicity, TTL safety, lock acquisition on 11 read entry points, loader bounds, `EXPLAIN QUERY PLAN` index assertions, 216-combination scope differential, FTS trigger firing via `conn.total_changes`) |

### Defects reproduced but **not yet fixed**

These are confirmed with runnable reproductions and remain open, so the audit is not mistaken for a complete fix pass.

| Item | Observed behaviour |
|------|--------------------|
| **Retry policy** | Permanent 4xx responses are still retried three times with fixed backoff and `Retry-After` is ignored |

---

## v1.2.22 — Configurable Scale Limits + Injection/Delete Hardening (2026-12-02)

Operational hardening patch. No schema migration. 194 → 201 tests.
This release intentionally changes two defaults and one API contract; see
**Breaking/behavioral changes** below.

### Server

| Area | Change |
|------|--------|
| **Configurable mirror cap** | `retrieval.max_items` (default **20,000**, legacy 5,000) controls the per-agent in-memory knowledge/experience/task mirrors. Eviction now logs a warning instead of silently dropping rows |
| **Configurable startup load** | `storage.load_limit` (default **20,000**, legacy 5,000) bounds `load_*` mirror loads; DB-side retrieval remains available for rows beyond the mirror |
| **Configurable content cap** | `storage.max_content_chars` (default **4,000**, legacy 2,000) replaces the hard-coded knowledge truncation in `store()` and `add_research_note()`; truncation is debug-logged |
| **Injection hardening** | `context_block` now neutralizes control tags (`system`, `assistant`, `user`, `tool`, `developer`, `instruction(s)`) in addition to its own `echomind-memory` tags. Ordinary markup (e.g. `<div>`) is preserved |
| **Delete confirmation** | `POST /api/memory/delete-user` now requires `confirm` to exactly equal `user_id`; mismatch/missing returns 400 |
| **RL regression coverage** | B1/B2 were already fixed (v1.2.10 mapping + top-level trust preference); this release adds a regression assertion for research/context source mapping |
| **Tests** | Added config/cap/truncation/control-tag/delete-confirm tests (194 → 201) |

### Breaking / behavioral changes

- `delete-user` callers **must** send `confirm=<user_id>`; old clients receive 400.
- Defaults for mirror cap/load limit/content cap are raised; RSS/startup/DB size can
  increase for long-content or large single-process deployments. Set the new config
  keys back to 5,000/2,000 to restore legacy behavior.
- The 2,000-char limit is not a full long-session fix: LongMemEval sessions can exceed
  28k chars; chunking/DB-side retrieval is v1.3 work.

### Compatibility

- Verified against Hermes v0.23.3, Claude Code 2.1.331, OpenCode 1.19.6.
- **Migration:** none.

---

## v1.2.21 — Automatic Memory for Claude Code & OpenCode (2026-11-12)

Adds automatic recall/store integrations for Claude Code and OpenCode on top of
the existing MCP tool surface. No schema migration. 171 → 194 tests.

### Server

| Area | Change |
|------|--------|
| **Hook endpoints** | New fail-open `POST /api/hooks/claude` and `POST /api/hooks/opencode`. They reuse `retrieve_for_task` / `store`, never raise to the client, accept non-object JSON bodies, and require `X-API-Key` when auth is configured |
| **Bounded context** | New `core/context_block.py` renders a factual `<echomind-memory>` block, hard-capped by `hooks.max_context_chars` (default 8000). Memory text is escaped (own tags, ANSI, bidi controls) and deduplicated before injection |
| **Session briefing** | `MainMemoryAgent.memory_briefing()` composes preferences, high-value knowledge and recent experience for session start; knowledge and experience are project-scoped, failed experience is marked |
| **Idempotent storage** | Per-turn fingerprints over the recent message window + `SqliteStore.context_exists()` dedupe Stop/SessionEnd; OpenCode idle and compaction share the last-message-id turn key. Only user/assistant text is stored (tool output/system rows dropped, sidechain rows excluded) |
| **No memory pollution** | Hook stores use transport `platform="http"` with `origin_client` = `claude-code`/`opencode`; they do not generate experience entries, do not mark turns completed, and do not infer user preferences from assistant text |
| **Identity mapping** | `project` = explicit payload → `hooks.project` → `ECHOMIND_HOOK_PROJECT` → `basename(cwd)`; user/profile default to config. HTTP identity headers are supported |

### Client plugins

| Client | Change |
|--------|--------|
| **Claude Code (2.1.x)** | New plugin under `integrations/claude-code/`: `.claude-plugin/plugin.json`, `.mcp.json`, `hooks/hooks.json`, a stdlib hook script, and a skill. All five events run through the same script, so `ECHOMIND_URL` and `ECHOMIND_HOOK_USER/PROFILE/PROJECT` apply everywhere; recall is capped at 3 s |
| **OpenCode (1.19.x)** | New V1 plugin under `integrations/opencode/echomind-memory/`. The install key is the singular `plugin` array; a defensive `setup(ctx)` V2 path stays inert on 1.19.x (the V2 API is not shipped there). Recall is capped at 2 s, idle stores only new messages, and failures are logged once per minute |
| **MCP preserved** | Both integrations keep all 8 `echomind_*` tools; optional MCP headers pass `ECHOMIND_API_KEY` |

### Docs / tests

- New `docs/INTEGRATIONS.md` / `INTEGRATIONS.zh-CN.md` and `docs/PRIVACY.md`;
  also published as a blog article (`blog/echomind-client-integrations-article[-en].md`).
  The guide and article also cover the native Hermes v0.23.1 integration for comparison.
- `docs/API*.md` documents both hook endpoints; README/INSTALL list the plugins.
- `echomind_config.yaml` / `config.example.yaml` gain a `hooks:` section.
- 19 new hook tests (context cap, injection escaping, dedup, briefing with project
  scope, Claude/OpenCode handlers, recent-window fingerprints, idempotent store and
  retry after failure, OpenCode idle/compaction dedupe, hook store side effects,
  project mapping, fail-open, `context_exists`).

### Audit fixes (folded into v1.2.21)

- **Injection**: recalled memory can no longer close the `<echomind-memory>` block
  (tags, ANSI escapes and bidi controls are neutralized; duplicate items dropped).
- **Retry safety**: a failed hook store releases its in-process dedupe marker, so
  SessionEnd/PreCompact can retry the turn.
- **Turn identity**: fingerprints hash the recent message window instead of only
  the last assistant reply; identical endings no longer drop a turn.
- **OpenCode compaction**: compaction sends the same last-message-id turn key as
  `session.idle`, so it dedupes instead of writing a second context row.
- **Project scope**: `memory_briefing` filters experience by project; OpenCode no
  longer overrides the server's `hooks.project` with a derived basename.
- **Provenance**: hook rows use `platform="http"` and `origin_client` = client.
- **Verification**: added tests for injection escaping, dedup, fingerprinting,
  retry-after-failure, compaction/idle dedupe, hook side effects and project
  filtering.

**Install verification fixes (2026-11-13):** hook routes bind the JSON body with
`Body(...)` (the previous `Any` signature made FastAPI look for a query parameter
and returned 422); the OpenCode 1.19.x V1 loader is given a root `index.ts` (the
implementation moved out of `src/`, package `exports` updated); `plugin.yaml`
declares upper-bounded `python_dependencies` so Hermes installs numpy/PyYAML for
the in-process provider. The OpenCode plugin also stops surfacing the expected V1
fallback as a TUI toast; diagnostics are debug-log only (`ECHOMIND_DEBUG=1`), and
`ECHOMIND_TOAST=1` enables a 2-second outage toast at most once per 10 minutes.

**Follow-up audit fixes (2026-11-24):** knowledge recall is now user/project-scoped
instead of session-scoped (the `session_id` filter was removed, restoring
cross-session recall — verified live: a fact stored in one session is recalled in a
new one). Hook recalls no longer get down-ranked by the cross-origin soft penalty,
while hook stores keep the client `origin_client` provenance. Claude store events
persist only the trailing user/assistant pair, removing overlapping-window bloat in
`context_memory`; OpenCode's `unseenMessages` falls back to the last two messages
when the stored id has slid out of the window, so it no longer re-stores the full
window. Four new regressions cover cross-session recall, transport-agnostic recall,
last-turn-pair storage and route-level JSON body binding.

**Compatibility:** verified against current agents — Hermes v0.23.3
(`agent/memory_provider.py` byte-identical to v0.23.1), Claude Code 2.1.331,
OpenCode 1.19.6 (V1 runtime-tested). The V2 plugin path targets OpenCode 2.x
(V2 GA, `@opencode/plugin` 2.4.x) and is pending runtime verification.
**Migration:** none.

---

## v1.2.20 — Hermes v0.23.1 Adaptation + Audit Fixes (2026-11-11)

Compatibility update for the **Hermes v0.23.1** `MemoryProvider` contract plus a full fix pass over the independently audited defects. No schema migration. 141 → 171 tests, all green (including the follow-up audit regressions).

### Hermes v0.23.1 adaptation

| Area | Change |
|------|--------|
| **Multiplex isolation (#140058)** | The provider now owns a **per-instance `ConfigManager`** and each `MainMemoryAgent` owns a **per-agent `LLMClient`** built from its own config. Previously the process-wide ConfigManager/LLM singleton plus `set_runtime()` meant one profile's LLM endpoint/api_key overwrote another's in a multi-profile gateway. `new_llm_client()` returns a fresh client and `get_llm_client(config=…)` no longer mutates the global singleton |
| **Provider ABC** | `EchomindMemoryProvider` subclasses `agent.memory_provider.MemoryProvider` when importable (guarded fallback to `object`), so both the default `in_process` loader and `plugins.isolation: host` (which proxies the object as a `MemoryProvider` subclass) work |
| **Background context** | Auto-reflection now runs through an injected `thread_spawner`; the Hermes provider passes `spawn_context_thread`, preserving the profile's `HERMES_HOME`/secret contextvars (plain `threading.Thread` elsewhere) |
| **Optional hooks** | Added `recall_status()` (last-prefetch count), `identity_signature()` (user/profile/project/db_path) and `unavailable_reason()` |
| **Identity provenance** | `turn_author`, `user_id_alt`, `gateway_session_key`, `chat_*` are recorded in the provenance envelope (`author`/`identity` keys, additive) — identity is **not** rebound |
| **Setup schema** | `get_config_schema` emits `type`; `save_config` writes the real `db.path` key (was a dead `storage.db_path`) |

### Security

- **API key via env**: with Hermes v0.23 `memory setup`, secrets are written to `.env` (`ECHOMIND_API_KEY`), not `server.api_key`. `verify_api_key` and the MCP gateway now fall back to `ECHOMIND_API_KEY`/`ECHOMIND_API_TOKEN`, and `server.api_key` supports `${ENV}` expansion via `config_manager.expand_env_value`. Previously the key was silently ignored and HTTP auth stayed disabled.

### Bug fixes

| ID | Fix |
|----|-----|
| P1-1 | Knowledge retrieval now unions the caller's index with the shared `"default"` tenant — global knowledge was invisible once a user had own entries |
| P1-2 | `delete-user` / `cleanup` now purge the in-memory agents (reset + reload); erased memories were still retrievable until restart |
| P1-3 | Reflections with >8 insights are no longer rejected: the keyword path emits at most 8, and a sanitizer trims to the top 8 before coercion (the model cap is only validation tolerance), so an already-persisted reflection can no longer be reported as a failure with the quota refunded |
| P1-4 | `echomind-cli write` now persists preferences/experience to SQLite (was in-memory only, lost on exit) |
| P2-1 | `create_task` honours `task_status` instead of hardcoding `pending` |
| P2-2 | The original `task_id` is persisted in task metadata and restored on reload (last-access no longer double-hashes it) |
| P2-3/P2-9 | Knowledge `access_count` and `trust_score` columns are restored into in-memory metadata on load |
| P2-4 | Retrieval traces use a dedicated session-scoped key so they never collide with turn context rows |
| P2-5 | Autoreflection C2 no longer crashes on scalar growth keys (score was capped at 3/4) |
| P2-6 | `db.path` and `db.pragmas` are honoured; `retrieval.experience_limit` / `experience_min_success_rate_initial` are wired; removed dead `relevance_multiplier` / `preference_score_boost` / `experience_min_success_rate_final` |
| P2-7 | In-memory store iteration takes a snapshot (concurrent `store()` can no longer raise "dictionary changed size") |
| P2-8 | New `extract_knowledge` flag: the Hermes `sync_turn` hook no longer persists every assistant reply as a knowledge entry (explicit stores keep the default `True`) |
| P2-10 | `_TransactionContext.__enter__` releases its lock if `BEGIN` fails |
| P3-* | habits malformed-JSON default `{}`; `_parse_score` digit-boundary fix; transcript summary persists `user_id`; delete-user `profile` passthrough; `_retrieve` respects profile; local-hour habit inference; `julianday` growth queries; MCP schema default alignment |


### Follow-up audit fixes (same release)

Second pass over the initial v1.2.20 commit. IDs are prefixed `F` to distinguish them from the first-pass table above.

| ID | Fix |
|----|-----|
| F-P1-1 | `echomind-cli write` no longer double-nests preferences: it passes the flat payload plus `platform="code_cli"`, and `save_user`'s no-platform branch adopts an already-nested input instead of wrapping it again (`{"_default": {"_default": …}}` made every preference invisible to `_extract_platform_prefs`) |
| F-P1-2 | Retrieval-trace rows (`messages=[]`) are excluded from `search_context`, and the trace key is session-scoped when a session id is available. A freshly-written trace row always outranked the previous turn's conversation row by `updated_at` and consumed one of the `context_limit=2` slots — halving real context recall, and creating one trace row per turn |
| F-P1-3 | Hermes LLM auto-sync now understands the v0.23.1 schema: `model.default` / `model.base_url` / `model.provider` plus `providers.<name>.{api\|base_url,api_key,model}`, expands `${ENV}` values, and refuses non-OpenAI-compatible providers with a warning. Previously `model.default` was never read and a `${VAR}` base_url was written verbatim (MissingSchema + 3 retries with backoff on every call) |
| F-P2-1 | `POST /api/config/reload` and `/api/config/parameter` call `memory_agent.refresh_config()`. The per-agent LLM client introduced in v1.2.20 was never rebuilt, so hot-updating `llm.*` required a restart despite the documented behavior |
| F-P2-2 | Removed the actually-dead `retrieval.experience_top_k` / `experience_min_success_rate_final` / `preference_score_boost` / `relevance_multiplier` keys from `FALLBACK_CONFIG` and the sample configs, and documented that `experience_min_success_rate_initial` is a switch (>0.5 drops failed experiences) rather than a rate |
| F-P2-3 | Trace rows are now bounded to one per session and never consume the context recall budget; the trace remains write-only evidence (still no consumer — documented) |
| F-P2-4 | `save_config` no longer discards the whole save when `db:` is a scalar; it writes the file (which holds `server.api_key`) with mode 0600, creates its directory owner-only, and `backup_paths` honours the configured `db.path` |
| F-P2-5 | `identity_signature()` returns config-derived values on an uninitialized instance (it used to be a constant, so the gateway's cached-agent invalidation could never fire) |
| F-P2-6 | delete-user/cleanup serialize their reset+reload under `_reload_lock` and restore the RL active-user cursor afterwards (a reload used to switch the optimizer to whichever user it found first) |
| F-P2-7 | The fallback reflection engine coerces `confidence` to float before thresholding and normalizes scalar list fields, matching the native engine. A string confidence used to raise TypeError, silently downgrading the whole LLM reflection to keyword extraction |
| F-P2-8 | `_get_llm_client` logs at warning level and no longer caches a construction failure forever; `_resolve_api_key` tolerates a YAML-null key; `_resolve_endpoint` expands `${ENV}`; `chat()` fails fast on a non-http(s) endpoint instead of retrying a guaranteed schema error |
| F-P2-9 | Documented that the sanitizer keeps the top 8 insights by design (the model's 64 cap is validation tolerance), rather than the earlier ">8 insights are not discarded" wording |
| F-P3 | `_parse_score("10.5")` → 1.0 (clamped) instead of 0.0; MCP `_safe_bool` (string `"false"` no longer reads as True); experience eviction clears `_summary_index`; `_search`/`_retrieve` refuse non-primary contexts; `initialize()` re-entry closes the previous agent; per-instance config resolves `default_user`; dead module-level LLM helpers removed; trailing newline in `adapters/__init__.py` |

**Behavior notes:** `retrieval.experience_min_success_rate_initial` (default 0.7) is now actually honoured as a **switch**: values >0.5 drop failed experiences; set 0.5 (or lower) to include them. The Hermes per-turn path passes `extract_knowledge=false`. **Migration:** none.

---

## v1.2.19 — Recuris Absorption Top-4: Trace, Attribution, Fingerprint & Paired Gate (2026-10-15)

Implements the four highest-value absorptions from the Recuris analysis ([arXiv:2608.24876](https://arxiv.org/abs/2608.24876), `doc/竞品对比/recuris-analysis-report.md` 附录 F) on the v1.2.18 module layout — turning reflection from "summarize" into "attribute", and gating knowledge updates on paired evidence.

| Area | Change |
|------|--------|
| **Structured retrieval trace (migration v12)** | `context_memory` gains a `trace` column (schema `trace-v1`: query / `retrieved[]` with id+source+importance / counts-by-source / captured_at). `retrieve_for_task` assembles and persists it — reusing the aggregated retrieval dict, no extra scan — so the reflection layer can **attribute** a failure to a memory component (Recuris: localization 13.0% without trace vs 64.8% with). `save_context_trace` updates the trace without rewriting messages; legacy rows keep `trace='{}'` |
| **Component-attributed reflection** | `ReflectionOutput` gains `primary_owner` (knowledge/experience/task/context/user/research/none) and `failure_type` (knowledge_gap/invocation_miss/none), default `""` — backward compatible. Normalization lives in `ReflectiveAgent._normalize_attribution`, **the single point covering BOTH engines** (the native engine returns `ReflectionOutput` directly and previously bypassed the fallback's normalization — verified). The keyword path emits heuristic defaults marked `attribution:"heuristic"`. en/zh `reflect` prompts ask for attribution with explicit abstention ("none" when unsure — never convert ambiguity into an attribution). `save_reflection` rides owner/failure_type in the `meta` JSON (no migration needed) |
| **Fingerprint: unobserved ≠ signal** | `verify_improvement` takes `observed_count` — a verification window whose knowledge entries were **never retrieved** (access_count = 0) reports `insufficient` instead of letting decode noise pose as a learning signal; `_maybe_verify_improvement` supplies the count; `record_feedback` now records `task_type` on `save_hit` (previously always `''` — per-user only statistics) |
| **Validation-gated knowledge updates** | New `core/learning/paired_gate.py`: `held_out_paired_gate` bootstraps over **items (clusters), not samples** (samples within one item are correlated — resampling them would report a falsely narrow interval), accepts only when the CI excludes zero AND regressions ≤ `reg_cap`, and **abstains** on "not significant" (abstention is a valid outcome, not a rejection — aligned with Recuris "significantly harmful rejects, weak evidence does not"). `material` floors dense-score noise (0.97 vs 0.95 must not flip the regression counter). Wired into the reflection merge behind `reflection.gate_enabled` (**grayscale default OFF**) with `gate_reg_cap: 1` / `gate_n_boot: 3000` |

**Migration:** v12 runs automatically on first connect (idempotent `ADD COLUMN` + index). No behavior change for existing flows: the trace records what retrieval already did; the gate is OFF by default; attribution fields default to `""`.

---

## v1.2.18 — Internal Refactor: Top-2 File Split (2026-09-23)

Structural refactor of the two largest modules. **No behavior change** — every existing call site, import path and DB migration is preserved through same-named delegates and re-exports; verified by a parity harness + the full suite (74 → 113 tests, all green) and a production-DB-copy schema check.

| Area | Change |
|------|--------|
| **MainMemoryAgent (2959 → 2578 lines)** | Extracted the self-free leaf helpers into independently-testable modules: `core/scoring.py` (`score_base` / `parse_db_ts` / `freshness` / `gspo_cluster` / `diversify_top_k`) and `core/lang_novelty.py` (`add_core_grams` / `core_term_novelty` / `jaccard_similarity` / `classify_relation`) |
| **Models** | `MemoryRecord` sunk to `core/models/memory_record.py` (re-exported from `core.memory_agent` + `core.models`, identity stable) so scoring can reference it without a circular import |
| **Sub-agents (2752 → 2578)** | Extracted the self-bound cohesive blocks: `core/lifecycle.py` (`MemoryLifecycle` — Active→Stale→Archived + cognitive_pos migration), `core/agents/evolution_agent.py` (`KnowledgeEvolutionAgent` — known-term corpus cache + relation detection), `core/agents/entity_agent.py` (`EntityAgent`) |
| **SqliteStore (2370 → 1972 lines)** | Extracted the static schema DDL and pure row/key helpers: `core/storage/schema.py` (`SCHEMA_VERSION` / `_MIGRATIONS` / `_PROFILE_TABLES` / `BASE_SCHEMA_SQL` / `PROFILE_INDEX_SQL`), `core/storage/keys.py` (`stable_memory_key`), `core/storage/rows.py` (`_normalize_row` / `_safe_json_loads` / null-default constants). DDL is byte-for-byte identical |
| **Tests** | New `tests/test_scoring.py` — 39 unit tests for the previously ZERO-coverage scoring/GSPO/novelty hot spots (74 → 113) |

**Migration:** none — no schema/tables/columns changed; DDL bytes, migration order and `PRAGMA user_version` semantics are identical (verified against a copy of the live DB: user_version 11 unchanged, all 14 memory tables + columns identical).

**Compatibility:** all public imports unchanged (`core.memory_agent.MainMemoryAgent/MemoryRecord`, `core.storage.sqlite_store.SqliteStore/stable_memory_key`, `core.__init__` re-exports, `plugin.yaml` entry). Refactor is behavior-preserving.

---

## v1.2.17 — Review Verifications & Eviction/Join Hardening (2026-09-23)

Follow-up review round on the v1.2.16 baseline. Every implemented fix was re-verified against the live SQLite engine (48 assertions across 15 findings + full-chain store/retrieve/query/delete smoke, all green); two latent data-integrity bugs surfaced by the verification were fixed, and the two remaining resource-management findings were implemented.

| Area | Change |
|------|--------|
| **TTL binding-count bug (P1-6 follow-up)** | `delete_expired`'s `_expired()` helper expanded into a CASE expression containing TWO `julianday(datetime('now', ?))` occurrences, but the statement was executed with ONE bound "-N days" parameter — every table with both `last_access_at` and a fallback timestamp column (knowledge/experience/task) raised `ProgrammingError` as soon as any row aged. The placeholder is now numbered (`?1`), so a single binding serves every branch |
| **Schema-gated queries (P0-1)** | `_query_rows` gates profile/project/origin/tags predicates on `PRAGMA table_info` — before, tagged or profile-scoped `query_memory` silently dropped whole memory types whose table lacked those columns (reflections has no profile/tags, several have no origin_*). Verified: tagged all-types query no longer skips any table |
| **Sparse-tag prefilter verified (P1-1)** | 150-row fixture with a single `#audit` row: OR/AND/case-insensitive/untagged/all-types all match exactly (json_valid guard keeps legacy non-JSON tags from breaking json_each) |
| **Double-write eviction (P2-5)** | `main.py` call-agent capacity eviction no longer calls `agent.shutdown()` eagerly — the victim may still be mid-call on another thread. Capacity eviction tags the agent for reclamation; the atexit sweep closes tagged agents when no further calls can race. Verified: evicted agent's DB stays open until exit; atexit closes it |
| **Bounded atexit join budget (P2-6)** | `_cleanup_call_agents` now sweeps the cached agents under ONE shared 30s deadline (each agent takes the remaining budget), instead of joining up to 8 agents × up to 185s each. Verified: 8 slow agents finish in 30.00s; budgets passed to agents decrease as expected |
| **Config fallback agreement re-verified (P0-2, P2-9)** | With an isolated config: a valid `batch_size: [7]` reads `[7]` from both `get()` and `get_section()`; an invalid `max_daily: -3` falls back to `[5, 20]` in both; a runtime override on the same key wins in both — the two APIs can no longer disagree |
| **Reflection batch clamp re-verified (P1-9, P1-8)** | `_run` clamps the drawn batch to `>= min_records` — verified a deterministic `batch_size=5` draw yields `get_recent_episodic(count=6)`, so a due reflection is never dropped by an under-min_records fetch. The correction path passes a concrete batch |
| **Cross-user state isolation re-verified (P1-7)** | A `retrieve_for_task` by user A leaves user B's memory_states untouched |
| **Delete paths re-verified (P1-2/3/4, P2-8)** | Reflection replay is idempotent (first write wins); profile-scoped `delete_user_memories` keeps other profiles' rows and cascades that profile's context_archive; `delete_expired` cascades memory_states/evolution/archive while preserving fresh rows |
| **Reflection knowledge persistence re-verified (P1-12)** | `store_reflection_knowledge` writes tenant-scoped (`user_id`, `domain=insight`, `origin_client=reflection`) rows that SURVIVE restart, and invalidates the core-term cache (P2-12 reset verified too) |

**Migration:** none. Behavior notes: (1) capacity eviction used to close DBs immediately — it now defers to exit, so concurrent callers on an evicted agent can't hit a closed connection; memory is reclaimed at process exit. (2) `delete_expired` prevented the `ProgrammingError` it would have raised on aged knowledge/experience/task rows in v1.2.16 — deployments that saw those errors in logs should be fixed now.

---

## v1.2.16 — Full-Data-Path Audit Fixes: Shutdown Unification, Tenancy, TTL & Integrity (2026-09-22)

This round deep-read the full memory data path (store → read → delete → adapter). 32 findings were fixed across every layer — the reflection/exit path is now one unified contract, knowledge/tag/state-machine retrieval is tenancy-correct, deletion cascades consistently, and config/tool-call hardening removes silent failure modes.

| Area | Change |
|------|--------|
| **Shutdown unification (P0-1, P1-8/9/10/13)** | `MainMemoryAgent.shutdown()` is now the single exit contract for all four entrypoints (main.py atexit, hermes_provider, http lifespan, call-agent eviction): flush pending reflections to their recorded user+profile, join the reflection thread bounded by the LLM retry budget (`max(30, 3×timeout+5)`s), then disable persistence. Fixes: the atexit path called `_trigger_auto_reflection(platform=...)` without the required `user_id` → guaranteed TypeError swallowed on every Hermes exit; the HTTP lifespan never joined the reflection thread (reflections dropped on every restart); the fixed 30s join abandoned reflections when a slow LLM retried past 30s. `store()` correction and count paths now pass the extracted batch (`_get_adaptive_batch`), and `_run` clamps `batch_size` up to `min_records` — the batch-vs-min_records contradiction that made ~1/8 of reflection triggers deterministically drop records is closed at a single point |
| **Sparse-tag retrieval (P1-1)** | Tags were filtered in Python AFTER `LIMIT ?`, so a query for a sparse tag (1 row in 150) returned nothing. A LIKE pre-filter (`json_each` element + raw JSON string, case-insensitive) is now pushed into the SQL before the limit, with the fetch multiplier reduced to 2× |
| **Profile-scoped reflections delete (P1-3)** | `delete_user_memories` for a profile no longer wipes every profile's reflections (the table lacks a profile column); profile-scoped deletes skip it, user-wide deletes keep the full semantics |
| **Delete-cascade parity (P1-4, P2-8)** | `delete_expired` now cascades to `memory_states`, `knowledge_evolution` and `context_archive` exactly like `delete_memory`; the HTTP single-record DELETE now routes through `MainMemoryAgent.delete_memory`, which also drops the record from the in-memory fast paths (knowledge `_content_index`/store, experience indices, context/ task stores) — previously a deleted row stayed retrievable until restart |
| **TTL timestamp parity (P1-5, P2-18)** | `delete_expired` compared ISO and SQLite timestamps as STRINGS, so legacy ISO rows on the same calendar day as the cutoff permanently escaped deletion; comparison now uses `julianday()` on both sides, which parses both formats correctly |
| **Memory-state scan scoping (P1-7)** | `_update_memory_states` SELECTs now carry `WHERE user_id = ?` (four tables) plus `ORDER BY created_at DESC LIMIT ?`, so one user's retrieval can no longer archive another user's memories; state transitions batch into one transaction (`_migrate_cognitive_pos` stays outside — it commits privately) |
| **In-memory write-ahead mirror (P1-11)** | `store()` mirrored knowledge/experience into memory AFTER the DB commit, so a late in-memory failure left DB-written/unmirrored half-state returning False; the memory mirror now completes BEFORE the DB transaction, so the side-effect chain is atomic |
| **Reflection knowledge persistence & tenancy (P1-12, P2-7)** | Reflection-derived insights/knowledge/rules were merged with metadata lacking `user_id` → they landed in the shared "default" bucket (retrievable by EVERY user) and were never persisted, vanishing on restart. `_merge_semantic`/`_procedural` now carry the real `user_id`, and `store_reflection_knowledge` persists tenant-scoped (`md5(user \x00 content)` ids, metadata with user/domain/epistemic mode) idempotent rows (ON CONFLICT: access_count+1) with the core-term cache invalidated |
| **Reflection idempotency (P1-2)** | `save_reflection` switched from `INSERT OR REPLACE` (whole-row overwrite on same-id replay) to `INSERT OR IGNORE` — first-write wins |
| **Retrieved last_access in RAM (P1-6)** | knowledge/experience in-memory entries got their `last_access_at` refreshed on retrieval to match the DB, so archived state and freshness scoring share one source |
| **Config consistency & packaging (P2-9, P2-16)** | `get_section()` now substitutes `FALLBACK_CONFIG` values for schema-invalid keys (previously popped → section MISSING, disagreeing with `get()`); bundled keywords/language YAMLs load via `importlib.resources` first, then the source tree — pip-installed wheels no longer silently degrade to empty domain detection (`package_data` includes them) |
| **RL concurrency & guards (P2-13, P2-14)** | `add_feedback` bucket swap (`del`+`setdefault`) moved inside the lock; `_update_weights` guards n==0 (no ZeroDivision on empty-bucket direct calls) |
| **MCP / HTTP hardening (P2-15, P2-10, P2-11, P2-17)** | `turn` parses via `_safe_int` (no ValueError leak on `"abc"`); autoreflection/archive error responses return generic `detail` (paths/SQL no longer leaked); CORS allows DELETE; `main.py` call-agent cache is bounded at 8 with graceful shutdown eviction |
| **Cache invalidation on reload (P2-12)** | `refresh_config` clears `research_agent._domain_cache` alongside the other derived caches |

**Migration:** none — no new tables or columns. Behavior notes: (1) Reflection knowledge is now persisted and tenant-scoped; previously-merged in-memory-only insights are not back-filled. (2) Memory-state transitions no longer cross user boundaries. (3) Profile-scoped deletes no longer affect other profiles' reflections. Verified: batched E2E/regression checks per finding — sparse tags, profile deletes, TTL cascades, in-memory delete, cross-user state scan, restart persistence, half-write rollback, RL bucket swap, bundled-YAML loading, config fallback semantics, HTTP error opacity.

---

## v1.2.15 — Deep-Audit Fixes: Dead-Path Reactivation, Tenant Scoping & MCP Isolation (2026-09-21)

External deep-audit round: four high-severity findings had left three advertised capabilities (auto-reflection, the lifecycle state machine, knowledge evolution detection) as dead code on the main paths — every finding was reproduced, fixed, and covered by regression/integration checks. Plus unified default-user identity and MCP client isolation.

| Area | Change |
|------|--------|
| **Auto-reflection dead path** | `_trigger_auto_reflection._run` assigned to the closure's own `batch_size` on the RHS — an `UnboundLocalError` on EVERY auto-reflection, silently swallowed by the except → renamed to a distinct local (`bs`); every scheduled reflection now actually runs |
| **Lifecycle state machine dead path** | The state scan's SELECT referenced `last_updated`, a column that exists only on `user_memory` — `no such column` on the first table killed the whole scan in debug silence (zero Active→Stale→Archived transitions ever) → column dropped (`_freshness` already falls back `last_access_at` → `created_at`) and the scan-failure path is now a warning, not debug |
| **Knowledge evolution dead path** | `_detect_knowledge_evolution` ran AFTER the new entry was saved + mirrored, so the new entry itself was always in the candidate set with Jaccard 1.0 and the post-loop self-reference check (`best_id == knowledge_id`) made detection a deterministic no-op → the self entry is excluded inside the candidate loop |
| **Evolution provenance** | `store()` / `POST /api/memory/store` / MCP `echomind_store` accept a `turn` index, threaded through to the evolution rows (`origin_turn` — previously always 0) |
| **GSPO opt-in (behavior change)** | Cluster aggregation overwrote the five-factor RL scores with one geometric mean per cluster and defaulted ON → now opt-in (`rl.gspo.enabled`, default **false**), and an empty `session_id` no longer merges every same-source record into one cluster |
| **Tenant-scoped knowledge ids** | `kb_id` was a bare content md5 — user B's identical insert UPDATEd over user A's row (`user_id=excluded.user_id`) → the hash now carries the tenant (`user_id \x00 content`), and the in-memory content-hash dedup (`knowledge_agent.add_document`, reload index) is scoped the same way |
| **MCP identity isolation** | The HTTP `/mcp` endpoint serves many clients from ONE process, so the single module-global client identity let client B's calls be attributed to whichever client initialized last → HTTP connections key the captured identity by `Mcp-Session-Id` (or `X-Session-Id`), with `X-Client-Name` as a per-request override; the stdio gateway keeps the module global (one process per connection) |
| **Hot-path LLM gate** | `_detect_research_domain`'s sync LLM fallback sat on the retrieve path — 60s timeout × 3 attempts ≈ 181s worst case per retrieval → opt-in via `retrieval.llm_domain_detect` (default **false**; keyword match + "general" fallback remain) and hard-bounded to 5s per call |
| **MCP endpoint auth** | `POST/GET /mcp` were the only unauthenticated routes on a full-memory read/write surface → they now require the same `X-API-Key` as `/api/*` (still open when no key is configured, matching `verify_api_key`); the stdio→HTTP bridge already sends the key |
| **Unified default_user identity** | Entrypoints that do not receive an explicit `user_id` now scope memories to the configured top-level `default_user` (open-source default `"default"`) instead of per-session ids or the shared `"cli"`: `mcp_common._default_user_id()` replaces six `"cli"`/`""` fallbacks, `hermes_provider` stops fragmenting one user's memory across per-session identities (10 such identities observed in a live DB), and `main.py` routes eight fallbacks through the same helper. `clientInfo` inference stays provenance-only (`origin_client`); identity and origin remain separate dimensions |

**Migration:** none — no new tables or columns. Behavior notes: (1) `rl.gspo.enabled` defaults to false; set it true to restore cluster aggregation. (2) `retrieval.llm_domain_detect` defaults to false; set it true to re-enable the LLM semantic domain fallback. (3) Existing `k:` knowledge ids are NOT re-keyed — new-id inserts create one-time duplicates for previously-collided rows, cleanable manually. (4) MCP clients talking to a key-configured server must send `X-API-Key` on `/mcp` (stdio gateways need no change). Verified: 74 regression tests + targeted integration checks (state transitions, evolution rows with `origin_turn`, cross-user dedup, per-session MCP identity).

---

## v1.2.14 — Source Provenance: Origin Tracking, Tag Filters & Structured Query (2026-09-19)

Every memory record now carries a self-describing source envelope — **transport** (mcp/http/hermes/cli) + **origin client** (claude-code/opencode/...) + project + tags + captured time — and can be retrieved by any combination of those predicates, from any supported entrypoint.

| Area | Change |
|------|--------|
| **Tag provenance** | `echomind_store` / `store()` accept caller `tags` (priority); auto topic tags fill the remainder (case-preserving, casefold-deduped, ≤12 tags, ≤32 chars). `echomind_retrieve` / `retrieve_for_task` accept `tags` + `tags_match_all` (OR default, AND opt-in) — the agent-level tag filters existed but were never invoked before |
| **Origin columns** | Migration v10 adds `origin_platform` (transport) and `origin_client` (producing client) to knowledge/experience/task/research/transcript (+ `origin_client` on context/reflections, whose legacy `platform` column is kept and dual-written) with composite indexes; empty defaults keep legacy rows visible to any origin filter |
| **MCP client inference** | The `initialize` handshake's `clientInfo.name` is captured (normalized) as the connection's `origin_client` — a store from Claude Code is recorded as `mcp`/`claude-code` with no caller effort; explicit arguments override |
| **Cross-origin soft penalty** | Records whose origin differs from the querying transport are down-weighted ×0.5 (config `retrieval.origin_cross_soft_enabled` / `origin_cross_soft_penalty`, switchable); legacy rows without an origin are never penalized |
| **Provenance envelope** | `store()` snapshots a full envelope (`schema: envelope-v1`) into task/knowledge/experience metadata; `envelope_from_record` rebuilds a fallback from flat origin fields so pre-envelope records still render |
| **Visible sources** | The markdown archive gains an Origin column per knowledge/experience/task row — `[2026-09-19][mcp/claude-code][projA][代码习惯,coding]` — and MCP `echomind_retrieve` output shows `origin=` per entry |
| **echomind_query** | New structured provenance query (MCP tool + `POST /api/memory/query` + `query_memory` skill + CLI `query` subcommand): exact predicates on project / tags (OR/AND) / origin_client / origin_platform / date range (inclusive; one day = `date_from=date_to`) / memory type, no relevance scoring, merged across 7 memory tables |
| **Robustness** | Every new filter is a bound parameter (no SQL string interpolation); unknown `memory_type` values raise ValueError → HTTP 400; tables without origin columns are skipped, not fatal |

**Migration:** v10 runs automatically on first connect (idempotent `ADD COLUMN` + `CREATE INDEX`, BUSY-retried). No data changes; legacy rows keep their current recall. Ranking note: the cross-origin soft penalty changes ordering when querying across transports — disable via `origin_cross_soft_enabled: false` to restore.

---

## v1.2.13 — Deep-Review Hardening: Isolation, Concurrency & Scoring Consistency (2026-09-13)

Deep code-review hardening across three phases — tenant isolation, RL/transactional concurrency, and unified retrieval/scoring semantics — with behavioral changes to ranking noted below.

| Area | Change |
|------|--------|
| **Tenant isolation** | Knowledge dedup (`search_knowledge_by_content`) is scoped by `user_id`/`profile` — one user's dedup can no longer key off (or silently skip because of) another user's row; `record_feedback` passes `profile` through the Hermes `call()` path (previously crossed into the `default` profile's RL weights) |
| **Delete cascade & profile safety** | `delete_user_memories` no longer deletes `session_transcripts` across profiles (only `reflections` lacks a profile column); single-record and user-wide deletes now cascade to `memory_states`, `knowledge_evolution`, `hit_history`, `reflection_daily_count` (orphan rows and inflated health stats eliminated) |
| **RL read concurrency** | `load_weights_for_user` returns the effective weight snapshot and scoring uses exactly that snapshot; `get_current_weights` is serialized — the load-then-read window that let one user score with another's weights is closed |
| **Transactional IO** | LLM entity extraction moved out of the `store()` write transaction — the `BEGIN IMMEDIATE` lock is never held across network IO (previously an LLM timeout blocked every writer and rolled back the whole memory batch) |
| **Reflection quota atomicity** | Reserve-then-refund: the daily limit is enforced by a single atomic conditional upsert (cross-process TOCTOU closed); failed reflections (parse error / low confidence) refund their slot and never consume quota |
| **Unified scoring (behavior change)** | New `_score_base` normalizes weighted signals per source: freshness is the single recency lever (knowledge no longer double-decays), the domain boost is multiplicative, and `trust_score` now drives experience ranking (the fixed `recency_multiplier` constant is removed) |
| **Retrieval consistency** | `max_results` is honored inside `retrieve_for_task` (previously core always capped at 8, so HTTP `max_results>8` was silently ignored); platform defaults are explicit per entrypoint (`http`/`hermes`/`mcp`); the in-memory context uses the same key as the DB row |
| **Diversity selection** | `_diversify_top_k` is two-pass bucketed: each domain gets one guaranteed representative (previously a dense single domain could occupy every slot) |
| **Config validation** | Validation never deletes user YAML values (rejected keys fall back at read time); list/tuple elements are range-checked (a negative `max_daily` list previously disabled reflection silently); config hot-reload clears all derived caches and hot-refreshes the daily limit; per-path `get_config_manager` instances are cached |
| **Security** | `/api/config/parameter` enforces a section whitelist and protects `api_key` from runtime overwrite; unknown memory types return 400 (not 500); MCP notifications return an empty 202 body |
| **Lifecycle & observability** | Pending reflections are flushed and the reflection thread joined before `call()`-agent teardown and cleared on session reset; data-loss and LLM-config-sync failures log warnings instead of debug-silent |
| **Robustness & tests** | Fallback engine normalizes list-shaped LLM fields (valid-but-misshaped responses are no longer discarded); chunking enforces a hard upper bound on over-long single lines; CLI gains action whitelist, stdin schema validation and try/finally cleanup; `tests/test_api.py` runs on a temp DB (previously touched the real `~/.echomind/memory.db`); dead code removed (`_pending_reflection_event`, `old_cols`, duplicate chunking branch) |

**Note (behavior change):** ranking order changes with the unified scoring — knowledge ages at the documented half-life speed (previously quadratic), experience recency is now time-based, and `trust_score` participates in experience ranking. Existing RL weights remain valid; recalibrate after observing retrieval quality for 1–2 weeks. `retrieval.recency_multiplier` is deprecated (commented in the config templates; uncommenting has no effect).

**No migration required:** no new tables or columns; all changes are in-place code and config-comment updates.

---

## v1.2.12 — Algorithm Improvement: Core-Term Novelty, RL Verification & Chunking (2026-08-26)

Algorithms improvement — core-term novelty ratio, candidate significance verification, and code-block-safe chunking — into EchoMind's LLM + RL architecture as zero-LLM fast heuristics on the hot path.

| Area | Change |
|------|--------|
| **Core-term novelty ratio** | `_core_term_novelty` / `_known_core_terms` extract 3-4 char CJK core n-grams and gate `_detect_knowledge_evolution`: a sentence that mostly overlaps an old one but carries a brand-new concept (novelty ≥ 0.85) is no longer downgraded to `replaces`/`enriches` via the sentence-level Jaccard |
| **Known-term corpus** | built from the in-memory `knowledge_agent.store` first, with a SQL DB fallback (`get_knowledge_content`) when the store is below `_MIN_TERM_STORE_SIZE` (cold start / eviction), plus cache invalidation on write/evict — replacing AEIS's incomplete `query_nodes(limit=80)` sampling |
| **RL significance verification** | `verify_improvement(hits_bool, baseline_bool)` uses binomial standard error (success > baseline + 2·SE); `hit_history` SQLite table persists binary hits (fixing AEIS's non-persistent equivalent); `record_feedback` logs hits and runs verification every 50 feedbacks with a conservative failure ladder (halve LR on first miss) |
| **Code-block-safe chunking** | `chunk_text()` (core/chunking.py) extracts fenced code blocks whole, never splitting on inner blank lines, slicing over-long blocks in line groups; `add_research_note` keeps the 2000-char cap and chunks with `chunk:i` tracing tags |

**Note:** `hit_history` is a new table; no migration impacting existing data. The novelty gate is a soft signal and does not replace the LLM relation classifier.

---

## v1.2.11 — Project Scoping & Hermes Persona Fix (2026-08-24)

Fixes cross-agent memory contamination for the MCP (DSH/Zcode) and Hermes paths by making `project` a live scoping key and restoring Hermes profile (persona) isolation.

| Area | Change |
|------|--------|
| **Project scoping** | `default_project` top-level config key now consumed at runtime (`ConfigManager.get_top_level`) and used by the MCP gateway to resolve the project when a client omits it — no longer a dead config key, and MCP traffic stops landing in the shared `"default"` namespace silently |
| **Hermes persona isolation** | `initialize()` prefers the host-supplied `agent_identity` (the active Hermes profile/persona name) as the memory `profile`; `_derive_profile(hermes_home)` is now only a fallback, and `project` is no longer hardcoded to `"hermes"` |
| **Diagnostics** | `retrieve_for_task`/`store` emit a warning when `project` is still `"default"` so unscoped writes are observable |
| **Knowledge dedup** | knowledge primary key changed from task-scoped to content-scoped (`k:<content_hash>`), so `ON CONFLICT(id)` actually fires — fixing unbounded knowledge_memory growth and broken dedup |
| **Preferences double-nesting** | `store()` persists the raw nested preferences instead of the flat `get(platform=)` expansion; `_merge_platform_prefs` adopts already-nested input wholesale, preventing `_default` pollution and double-nesting |
| **Feedback profile passthrough** | `/api/memory/feedback` (HTTP and MCP) now passes `profile` through so RL weights are isolated per profile, closing the persona-level RL leak |
| **Keyword entity fallback** | FALLBACK_CONFIG adds an `entities.technologies` section so keyword entity extraction has a source when no LLM is available (previously always empty) |

**Note:** `platform` remains a soft-weight (same-platform ×1.0, cross-platform ×0.5) for the context source; knowledge/experience/task scoping is by `user_id + project + profile`. No schema migration in this release.

> Known low-impact issues intentionally not fixed (deferred for a focused refactor): `session_id` is semantically split between context (stable key) and task/experience (raw id) but this does not affect retrieval; `sync_to_code_project` export is not filtered by project.

---

## v1.2.10 — Algorithm Optimization Pass (2026-08-15)

Algorithmic pass closing the reflection loop and hardening the RL learning path with per-user isolation.

| Area | Change |
|------|--------|
| **Reflection loop** | `_reflective_fallback.py` implements the 4 `_merge_*`/`_save_reflection` stubs + consumes `_process_reflection` output (P1-A); adds the positive `_reinforce_weights` arm symmetric to `decay_all`, plus a few-shot prompt-build bug fix (P1-B) |
| **RL credit assignment** | `_update_weights` credits only dimensions whose mapped sources actually appeared in the feedback (P2-B) — previously softmax + M-4 neutral fallback diluted every positive feedback and no dimension's share ever rose |
| **Normalization invariants** | Declared `_WEIGHT_INVARIANT_UPDATE/DECAY = "linear"` + wired periodic anti-divergence `decay_all` into `_update_weights` (P3-A); `decay_all` normalize-then-clamp order fixed (range invariant) |
| **Daily limit per-user + durable** | Daily reflection limit is now per `(user_id, date)` and persisted to SQLite (`reflection_daily_count`), surviving restarts (P5-B) |
| **RL meta-state per-user** | LR/exploration schedule, history, divergence snapshots, cumulative counters keyed per user — one user's feedback no longer advances another's trajectory (P5-A) |
| **Storage indexes** | Added idempotent join/lookup indexes (knowledge content, task/experience by user+created, reflections by user+created) (P6-A) |

**Tests:** 102 passed (including new daily-limit, meta-state isolation, reflection-loop, RL projection, stable-ID, storage, and freshness regression tests).

**Follow-up audit round (post-release fixes):**
- **HIGH-1**: `/api/reflect` passes `user_id` to `_check_daily_limit`, so hitting the daily limit returns 429 instead of a TypeError-500 (restores the limit/parse-failure status distinction).
- **Daily-limit authority (MED-2)**: on every read the count is re-read from the store (not seeded once per instance), so HTTP + Hermes sharing one DB no longer each run their counter to the limit (2×..N× overshoot). Regression test for cross-instance visibility.
- **RL empty-credit no-op (MED-3)**: a feedback with empty `retrieved_memories` (empty `present_set`) credits no dimension and no longer advances the exploration schedule it never earned.
- **RL threading (MED-5)**: load/decay/flush serialize on a per-optimizer lock.
- **Single-writer reflection persist (MED-6)**: removed the duplicate `_run` `auto:` save; the fallback `_process_reflection` is the single writer, symmetric with the native engine.
- **Reflection id uniqueness (MED-7)**: id now uses `time.time_ns()` — no same-second PK collide/overwrite.
- **Mixed-language tokenization (MED-8)**: CJK bigrams are extracted regardless of overall language detection, so mixed zh/en strings (and kana/hangul) no longer drop all hanzi from the Jaccard used for knowledge evolution.
- **Experience relevance vs frequency (MED-9)**: `find_similar_tasks` relevance is now query-token coverage, not a disguised frequency function — frequency is no longer double-counted.
- **Preference platform passthrough (MED-10)**: reflection-derived preferences land in the platform-specific bucket, not only `_default`.
- **Low-confidence discard (P1-A #9)**: below-threshold fallback reflection returns `None` (neither persists nor consumes quota), matching the native engine.
- **Polish**: prune stale daily-count cache keys (#7); drop the redundant `task_memory(user_id)` index (#10); hoist module-level imports (O1); fold dead `_compute_rcw_advantages` wrapper + correct clamp/decay comments (F8/F4/F5).

---
## v1.2.9 — Markdown Rendering & Hermes v0.20 Adaptation (2026-08-12)

| Feature | Description |
|---------|-------------|
| **Markdown Memory Archive** | `export_memory_to_markdown()` produces complete .md (9 sections); `core/markdown_renderer.py` zero new deps |
| **Compact Inject Layer** | `_format_prefetch_context` now emits `<memory-context>` blocks (Hermes v0.20 compatible) |
| **Hermes v0.20 Adaptation** | Root `__init__.py` `register(ctx)` + `plugin.yaml` `kind: exclusive` |
| **Cognitive Position Implementation** | cognitive_pos (nok/fok/exo) full lifecycle |
| **HTTP Endpoint** | `GET /api/memory/archive` |
| **Bug Fixes** | register placement (BUG-1), dead test (BUG-2), search_all dead code (BUG-3) |

**Tests:** 62 passed.

---
## v1.2.8 — Self-Reflection Absorption Phase 1+2 (2026-08-11)

| Feature | Description |
|---------|-------------|
| **Epistemic Mode** | knowledge entries now carry `epistemic_mode` in metadata (user_provided / reasoned / fuzzy / referenced), resolved from source at write time — zero LLM cost |
| **Provenance columns** | Migration v9 adds `origin_agent`, `origin_session_id`, `origin_turn` to `knowledge_evolution` for memory-supply-chain tracking |
| **Self-Reflection Score** | `compute_autoreflection_score()` evaluates 4-criterion maturity: situated-awareness, architectural-congruence, analysis-from-architecture, incorporation — returns (score 0-4, diagnostic summary) |
| **System Prompt Diagnostics** | `system_prompt_block()` now appends real-time memory health (stats, RL weights, evolution status) to the agent's context |
| **Knowledge Search** | search results include `epistemic_mode` and `epistemic_detail` for downstream trust evaluation |
| **Cognitive Position** | knowledge entries track `cognitive_pos` (nok/fok/exo) in metadata — contextual proximity supplementing Ebbinghaus |

**Tests:** Added 8 regression tests (epistemic resolver, provenance migration columns, autoreflection scoring, knowledge search); full suite 56 passed.

---
## v1.2.7 — Deep Code Review Fixes & Regression Tests (2026-08-04)

**Review method:** full deepseek-v4-flash code review + 4-parallel agent audit of memory data-links, then fix + 48-test suite (33 existing + 15 new).

| Area | Fixes |
|------|-------|
| **Data-link / Freshness** | `_load_from_db` restores all timestamps (Ebbinghaus survives restart); unified `last_access_at` format; knowledge `last_access_at` propagated; user `model_dump(mode=json)`; `_freshness` handles datetime objects |
| **Transaction** | `_batch_active` + `_maybe_commit()` gating → `transaction()` now truly atomic (rollback on failure) |
| **Persistence** | Completed UPSERT `DO UPDATE SET` for task/experience/knowledge/paper/note; migration v3 preserves `created_at` |
| **Dispatch/API** | `main.py` forwards `project`/`session_id`/`title`/`correction`; `api_delete_user` → HTTP 500; `mcp_gateway` thin wrapper (version 1.2.7); reflect profile scoping |
| **RL/Safety** | daily-limit resets across UTC days; `db._lock` on state writes; single freshness; `_content_index` rebuild on load; safe JSON loads; transcript upsert; `batch_score` parse |
| **Critical bug** | `models/context.py` missing `Optional` import (fixed) |

**Tests:** fixed conftest + storage/core assertions; added `tests/test_regressions.py` (15 tests).

---
## v1.2.6 — Bug Fix & Reliability Release (2026-07-31)

**Fixes: 42 issues across 3 audit rounds covering core engine, storage layer, and API layer.**

| Category | Fixes | Key Changes |
|----------|:---:|-------------|
| **Critical** | 8 | Hermes LLM sync dead code restored, sync_turn crash fix, /api/reflect exception handling, HTTP params gaps filled |
| **High** | 13 | knowledge/experience last_access_at update fix, RL decay_all redesign, predict_score semantic fix, config priority corrected |
| **Medium** | 13 | context LRU order fix, memory state decay for context, HTTP 500 error codes, LLM retry with exponential backoff |
| **Low** | 8 | Config validation, per-user RL weight isolation, code dedup in MCP gateway, return type unification |

**Architecture Changes:**
- `mcp_gateway.py` refactored from 372-line duplicate to 80-line thin wrapper delegating to `mcp_common.py`
- `StoreRequest` and `ReflectRequest` now include `project`/`session_id`/`correction`/`profile` fields
- MCP tools now pass `project`/`session_id`/`profile` parameters
- `ExperienceEntry` model now includes `last_access_at` field
- `ContextMessage.content` now accepts None (tool-call message compatibility)
- Config validation added for critical parameters
- Migration v4 indexes expanded to include `context_memory` and `research_papers`

**API Changes:**
| Endpoint | Change |
|----------|--------|
| `POST /api/memory/store` | New params: `project`, `session_id`, `correction` |
| `POST /api/memory/retrieve` | New params: `project`, `session_id` |
| `POST /api/reflect` | New param: `profile` |
| MCP `echomind_reflect` | Added Phase 2 support (`llm_response` param) |
| MCP `echomind_retrieve`/`echomind_store` | Added `project`/`session_id`/`profile` params |

---

**Core Highlights:**
*RL advantage baseline, RCW per-source weighting, knowledge diversity, profile export.*

| Feature | Description |
|------|------|
| **RL Advantage Baseline** | Linear-recency weighted history baseline replaces raw reward — more stable weight updates |
| **RCW Per-Source Weighting** | Relevance × trust scores mapped to weight dimensions — fairer per-source reward contribution |
| **KPop-Aware Decay** | KL-divergence-triggered extra weight decay when policy diverges from snapshots |
| **Knowledge Diversity** | Domain-aware top-K retrieval ensures retrieval results span multiple knowledge domains |
| **Profile Export** | Human-readable `profile.md` with preferences, knowledge, experience, papers, hot domains |
| **Hot Domain Tracking** | Tag and domain statistics surfaced in behavior hints for agent awareness |


---
## v1.2.2 New Features

**Core Highlights:**
*Memory lifecycle management, knowledge evolution tracking, entity extraction, Streamable HTTP MCP.*

| Feature | Description |
|------|------|
| **Memory State Machine** | Active → Stale → Archived → Superseded lifecycle tracking, automatic state transitions via Ebbinghaus freshness |
| **Knowledge Evolution** | Jaccard + LLM hybrid detection (Replaces/Enriches/Confirms/Challenges) |
| **Memory Health Report** | Health summary section in output |
| **Flags System** | Automatic needs_verification and contradiction detection for knowledge entries |
| **Entity Extraction** | LLM-first keyword-fallback (technologies/concepts) |
| **Streamable HTTP MCP** | `POST /mcp` + `GET /mcp` — EchoMind MCP now accessible remotely via JSON-RPC over HTTP |
| **Shared MCP Tool Layer** | Single source of truth for MCP tools shared across stdio and HTTP transports |


---
## v1.2.0 New Features

**Core Highlights:**
*MCP stdio gateway for Claude Code, Ebbinghaus forgetting curve, session-isolated context, memory CRUD.*

| Feature | Description |
|------|------|
| **MCP stdio Gateway** | 7 native Claude Code tools (retrieve/store/search/feedback/reflect/delete/health) via stdio JSON-RPC |
| **Ebbinghaus Forgetting Curve** | Freshness-based memory scoring across all 6 memory types, auto-excludes stale records |
| **Memory Delete API** | DELETE endpoints for individual records, full user data, and TTL-based cleanup |
| **Session-Isolated Context** | Each session_id gets an independent context window with LRU eviction (up to 5 active sessions) |
| **Session Message Archive** | Evicted session messages preserved in data table |
| **User Correction Detection** | zh/en keyword matching for correction signals triggers immediate reflection |
| **6-Category Preference Inference** | code_style, response_style, platform, language, depth, tone — keyword-driven from config |
| **Adaptive Reflection Batch** |  based on weekly user activity |
| **RL Cosine Decay + Epsilon-Greedy** | Cosine learning rate decay prevents late-stage weight oscillations; epsilon-greedy exploration escapes local optima |
| **SQLite Schema Migrations** | Structured  list with transactional rollback — replaces ad-hoc ALTER TABLE |
| **Atomic Batch Writes** |  wraps 5 save calls in a single  transaction |
| **Hermes Agent v0.17.0** | Full MemoryProvider compatibility including `get_config_schema()`, `backup_paths()`, and `save_config()` |


---
## v1.1.0 New Features

**Core Highlights:**
*Introducing a **dedicated Reflection Engine Agent** that proactively distills semantic memory and procedural memory from raw episodic memory. Analogous to human "bedtime reflection" or the Reflexion/SRMA architecture.*

| Feature | Description |
|------|------|
| **Self-Evolving Engine Agent** 🧠 | Automatically extracts long-term knowledge from raw conversations. Auto-triggers **self-reflection** to distill raw interaction records into persistent knowledge, user preferences, and procedural rules — achieving true memory self-evolution |
| **Upgraded RL Capabilities** | RL weight range mode, random sampling, automatic convergence from user feedback |
| **Configurable Domain Prompts** | Domain prompts are now configuration-driven — no code changes needed for tuning |
| **Confidence Filtering** | Reflection results below the confidence threshold are automatically discarded, **preventing hallucination pollution of memory** |
| **Memory Source Tracking** | Complete storage of reflection records with platform tags and source traceability |
| **Importance Scoring** | Scores memory importance, preserving valuable memories |
| **Multi-Trigger Retrieval** | Keywords + RL weights + LLM semantics — a true "semantic memory system" |
| **Memory Isolation** | Isolation by user, project, session, topic, and research domain — no more memory chaos |
| **Architecture Upgrade** | New reflection engine architecture supporting highly flexible prompt configuration |


---

## Academic References by Version

The technical design of the Self-Reflective Agent component in the v1.1.0 release is inspired by the following research:

### 1. SAGE: Self-evolving Agents with Reflective and Memory-Augmented Abilities

Liang, X., He, Y., Xia, Y., Song, X., Wang, J., Tao, M., Sun, L., Yuan, X., Su, J., Li, K., Chen, J., Yang, J., Chen, S., & Shi, T. (2024).

- **Paper:** [arXiv:2409.00872](https://arxiv.org/abs/2409.00872)
- **Journal:** *Neurocomputing* (2025)
- **Release Version:** Echomind Memory Engine v1.1.0


### 2. SRMA: Self-Reflective Memory Consolidation in Agentic Architectures

Satya, P. R. B. (2026).

- **Paper:** [IJCA Vol.187 No.73](https://www.ijcaonline.org/archives/volume187/number73/self-reflective-memory-consolidation-in-agentic-architectures/)
- **Journal:** *International Journal of Computer Applications*, 187(73)
- **Release Version:** Echomind Memory Engine v1.1.0


### 3. Lewis (2026) "Autoreflection: How Agentic Strange Loops Turn Human Culture into AI Infrastructure"

- **Paper:** https://arxiv.org/abs/2608.03800
- **Release Version:** Echomind Memory Engine v1.2.8
- **Scope:** epistemic knowledge classification, provenance tracking, architectural self-diagnosis, self-reflection scoring

### 4. Recuris: Recursive Experiential–Working Memory Evolution for Long-Horizon Agent Harnesses

Yu, Z., Wu, Y., Yin, Z., Chen, K., Zhao, Z., Wang, M., Yan, S., & Yang, L. (2026). National University of Singapore · Stanford University · University of Oxford · Princeton University.

- **Paper:** [arXiv:2608.24876](https://arxiv.org/abs/2608.24876)
- **Release Version:** Echomind Memory Engine v1.2.19
- **Scope:** structured retrieval trace , component-attributed reflection, fingerprint principle, paired bootstrap validation gate for knowledge-update admission.

---

## Acknowledgments

We sincerely thank the authors of the above papers for their pioneering work on self-reflective memory mechanisms. Their research has provided valuable theoretical foundations and inspiration for the design of EchoMind Memory Engine's Self-Reflective Agent.

Some of the technical design decisions in this project's engineering implementation benefit from the inspiration of the above groundbreaking research. We extend our sincere academic gratitude to the paper authors.
At the same time, EchoMind Memory Engine's main difference from the above scientific research lies in its adoption of a testable, verifiable, mature engineering implementation — making it directly usable in production Multi-Agent systems without additional infrastructure. This is a production-grade agent application.



---

## Historical Version Notes


### v1.0.10 — Full Hermes v0.14.0 Compatibility (2026-05-17)

**Added (MemoryProvider ABC compatibility):**

| Method | Description |
|------|------|
| `queue_prefetch()` | Compatible with the new Hermes v0.13.0+ interface, eliminating per-turn AttributeError logs (was previously causing error logs on every turn) |
| `on_session_switch()` | Fixes session ID corruption after `/resume` `/branch` `/reset` operations (fixes session ID corruption after session switch operations) |
| `on_pre_compress()` | Auto-saves memories about to be discarded before context compression (auto-saves memories before context compression discards them) |
| `on_delegation()` | Captures sub-agent task experience into long-term memory (captures sub-agent task experience into long-term memory) |



### v1.0.9 — OpenClaw / OpenCode / Claude Code Three-Platform Compatibility Fix (2026-05-16)

| Fix | Affected Platforms |
|--------|---------|
| `main.py` added `call()` dispatch function | OpenClaw |
| `http_api.py` retrieve/store endpoints pass through `platform` parameter | All platforms |
| `code_format/cli.py` fixed async→sync crash | OpenCode |
| `skill.yaml` added `platform` parameter + `openclaw.call` declaration | OpenClaw |

### v1.0.8 — Platform-Aware Memory + Hermes Adapter (2026-05-15)

- Platform-aware memory: same-platform weight ×1.0, cross-platform ×0.5
- Hermes Agent plugin: implements MemoryProvider interface, auto-save/load each turn
- WAL concurrency mode + automatic data migration


## v1.0.8 Existing Features

| Feature | Description |
|------|------|
| **Hermes Adapter Plugin** | Implements Hermes Agent memory interface for auto-save/load each turn. Code-driven, no LLM decisions needed, 100% reliable |
| **Platform-Aware Memory** | All context memory tagged with platform labels (hermes/openclaw/opencode); same-platform weight ×1.0, cross-platform ×0.5; user preferences isolated by platform |
| **WAL Concurrency Mode** | Supports multi-process concurrent read/write |
| **Auto-Migration** | Old table structures auto-migrated on upgrade |
| **User Preferences Isolated by Platform** | Different users, different apps, different platforms have independent preferences — keep your memories isolated |







---
