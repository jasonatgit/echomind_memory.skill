# core/_reflective_fallback.py
# Keyword-based reflection module: builds prompts and extracts keywords.

import re
import logging
from collections import Counter

logger = logging.getLogger("ReflectiveFallback")

# Capability marker consumed by core.reflective_agent to pick an engine that
# implements the current reflection contract (trace->prompt, gate verdict,
# persisted meta). Missing markers mean an older engine is skipped.
_REFLECTION_ENGINE_FEATURES = frozenset({
    "trace_context",
    "reflection_gate",
    "reflection_meta",
})


def _build_prompt(context, config):
    return ""


def _load_few_shot():
    return []


def _get_extra_params():
    return {}


def _parse_result(raw):
    """Parse LLM JSON response, returning raw string if not valid JSON."""
    if isinstance(raw, str) and raw.strip():
        try:
            import json
            return json.loads(raw)
        except (json.JSONDecodeError, ValueError):
            return raw
    return raw


# ── Keyword extraction: extract high-frequency terms as basic reflection ──


def _extract_keywords(records, top_k=10):
    """Extract top-K frequent words with TF-IDF weighting from records.
    Handles mixed EN/ZH text: trigrams for EN, bigrams+trigrams for ZH.
    Stopwords sourced from lang_utils language profiles (no hardcoded lists).
    No jieba dependency.
    """
    from .lang_utils import get_stopwords
    en_sw = get_stopwords("en")
    zh_sw = get_stopwords("zh")

    # Collect all text
    texts = []
    for r in records:
        if isinstance(r, dict):
            texts.append(r.get("content", "") or r.get("text", "") or "")
        elif isinstance(r, str):
            texts.append(r)
    all_text = " ".join(texts).strip()
    if not all_text:
        return []

    tokens = []

    # EN words: regex word boundaries (2+ chars)
    en_words = re.findall(r'\b[a-zA-Z]{2,}\b', all_text.lower())
    tokens.extend(w for w in en_words if w not in en_sw)

    # EN trigrams (3-word phrases) for richer context
    en_filtered = [w for w in en_words if w not in en_sw]
    for i in range(len(en_filtered) - 2):
        trigram = "_".join(en_filtered[i:i+3])
        tokens.append(trigram)

    # ZH "words": 2-3 char n-grams (no jieba)
    zh_chars = re.findall(r'[\u4e00-\u9fff]+', all_text)
    for segment in zh_chars:
        if len(segment) >= 2:
            for i in range(len(segment) - 1):
                bigram = segment[i:i+2]
                if bigram not in zh_sw:
                    tokens.append(bigram)
        if len(segment) >= 3:
            for i in range(len(segment) - 2):
                trigram = segment[i:i+3]
                if trigram not in zh_sw:
                    tokens.append(trigram)

    # TF-IDF: normalize by document frequency (approximate IDF)
    counter = Counter(tokens)
    total = sum(counter.values())
    if total > 0:
        scored = {w: c/total for w, c in counter.items()}
        sorted_words = sorted(scored.items(), key=lambda x: x[1], reverse=True)
        return [word for word, _ in sorted_words[:top_k]]
    return [word for word, _ in counter.most_common(top_k)]


def _reflect_records(
    records, user_id, platform, llm_fn, config, store, memory
):
    """Keyword-based reflection.

    Two-phase API:
    - llm_fn=None → returns (prompt: str, record_ids: list) for two-phase HTTP API
    - llm_fn=callable → runs full reflection, returns ReflectionOutput dict or None

    With ``llm_fn=None`` this returns ``(prompt, record_ids)`` for the
    two-phase HTTP API. With a callable it runs LLM reflection and falls back
    to keyword extraction when the call fails or returns nothing.
    """
    if llm_fn is None:
        # Two-phase HTTP API: return prompt for caller-side LLM processing
        prompt = _prepare_reflection_context(records)
        record_ids = [r.get("id", f"rec_{i}") for i, r in enumerate(records)]
        return (prompt, record_ids)

    # Hermes auto path: llm_fn provided → use LLM for reflection. The old code
    # gated this on the process-wide ConfigManager's llm.provider, which under a
    # multiplexed gateway could describe a DIFFERENT profile than this agent's;
    # the presence of llm_fn is the correct, instance-local signal.
    try:
        prompt = _prepare_reflection_context(records)
        raw_response = llm_fn(prompt)
        if raw_response:
            return _process_reflection(
                raw_response, records, user_id, platform, config, store, memory,
            )
    except Exception:
        logger.debug("reflection: LLM call failed, using keyword extraction")
        pass

    keywords = _extract_keywords(records)
    if not keywords:
        return None

    # P1-4: typed output — separate insights, preferences, rules, knowledge
    output = {
        "key_insights": keywords[:8],
        "user_preferences": [],
        "procedural_rules": [],
        "new_knowledge": [],
        "importance_scores": {},
        "forget_suggestions": [],
        "confidence": 0.3,
        "source": "keyword",
        # Recuris absorption #1: the keyword path cannot attribute reliably —
        # give the heuristic default (knowledge/knowledge_gap) and mark it so
        # consumers can tell heuristic attribution from LLM attribution.
        "primary_owner": "knowledge",
        "failure_type": "knowledge_gap",
        "attribution": "heuristic",
    }

    # Try to classify keywords into categories
    pref_kw = {"like", "prefer", "want", "need", "okay", "good",
               "preference", "style", "format", "language",
               "habit", "usually", "always", "never", "avoid", "不"}
    rule_kw = {"rule", "must", "should", "always", "never", "require"}

    for kw in keywords:
        kw_lower = kw.lower()
        if any(p in kw_lower or p in kw for p in pref_kw):
            output["user_preferences"].append(kw)
        elif any(r in kw_lower or r in kw for r in rule_kw):
            output["procedural_rules"].append(kw)
        else:
            output["new_knowledge"].append(kw)

    return output


def _process_reflection(
    raw_response, records, user_id, platform, config, store, memory_agent
):
    """Process LLM reflection result.

    When called without a valid LLM response, returns an empty valid result
    so the caller does not receive None (which triggers HTTP 400).

    When the parsed output's confidence meets the configured minimum, the
    reflection is "consumed": insights/knowledge/rules back to the knowledge
    store, preferences to the user store, RL decay for forget areas, and the
    record persisted. The dict is still returned so the caller can coerce it
    to ReflectionOutput (the two-phase HTTP caller produces its own prompt /
    process_result instead of calling this directly).
    """
    if not raw_response:
        # No LLM response → return empty valid result, not None
        return {
            "key_insights": [],
            "user_preferences": [],
            "procedural_rules": [],
            "new_knowledge": [],
            "importance_scores": {},
            "forget_suggestions": [],
            "confidence": 0.3,
            "source": "empty",
        }
    # Parse as JSON; falls back to raw string on failure.
    output = _parse_result(raw_response)
    if not isinstance(output, dict):
        return output

    # Recuris absorption #1: normalize the attribution fields. The LLM is
    # asked for primary_owner (one of six memory components) and failure_type
    # (knowledge_gap|invocation_miss|none); anything unknown or missing
    # degrades to "" (not attributed) — never blocks the reflection.
    _VALID_OWNERS = {"knowledge", "experience", "task", "context", "user", "research", "none"}
    _VALID_FAILURES = {"knowledge_gap", "invocation_miss", "none"}
    owner = str(output.get("primary_owner") or "").strip().casefold()
    output["primary_owner"] = owner if owner in _VALID_OWNERS else ""
    ftype = str(output.get("failure_type") or "").strip().casefold()
    output["failure_type"] = ftype if ftype in _VALID_FAILURES else ""

    # P3.5+: LLMs in the wild return list-shaped fields as dicts ("concise":
    # true) or scalars; the ReflectionOutput contract is List[str], and a
    # dict-shaped field made the coercion in reflect_with_llm fail — the
    # whole reflection was discarded. Normalize the four list fields so a
    # valid-but-misshaped LLM response still consumes.
    for field in ("key_insights", "user_preferences", "procedural_rules",
                  "new_knowledge", "forget_suggestions"):
        val = output.get(field)
        if isinstance(val, dict):
            output[field] = [f"{k}={v}" if not isinstance(v, str) else f"{k}:{v}"
                             for k, v in val.items()]
        elif isinstance(val, str):
            output[field] = [val] if val else []
        elif val is None:
            output[field] = []
        elif isinstance(val, list):
            output[field] = [str(v) for v in val]
        else:
            # Scalars (int/bool/...) are not List[str]; previously left as-is
            # and the downstream coercion raised, discarding the reflection.
            output[field] = []

    # v1.2.20: confidence must be numeric BEFORE the threshold compare. An
    # LLM returning "confidence": "0.9" raised TypeError here; _reflect_records
    # caught it and silently degraded the entire LLM reflection to keyword
    # extraction. Mirrors ReflectiveAgent._sanitize_output_dict so the two
    # engines behave identically.
    try:
        output["confidence"] = max(
            0.0, min(1.0, float(output.get("confidence") or 0.0)))
    except (TypeError, ValueError):
        output["confidence"] = 0.0

    # Keep the durable record within the ReflectionOutput contract (key_insights
    # is capped at 8) so the caller's coercion cannot reject an already-persisted
    # reflection.
    output["key_insights"] = list(output.get("key_insights") or [])[:8]

    min_conf = 0.65
    try:
        if config is not None:
            min_conf = config.get("min_confidence", min_conf)
    except Exception:
        pass

    # v1.3.2 (Phase 0): collect compact retrieval traces carried by the
    # episodic records (attached by get_recent_episodic) so the attribution/
    # meta layer records what was retrieved when the reflected sessions ran.
    _record_traces = []
    for r in (records or []):
        if isinstance(r, dict) and isinstance(r.get("trace"), dict) and r["trace"]:
            _record_traces.append({
                "session_id": (r.get("session_id") or r.get("task_id")
                               or r.get("id", "")),
                "trace": r["trace"],
            })
    output["trace_used"] = bool(_record_traces)
    confidence = output.get("confidence", 0.0)
    if confidence < min_conf:
        logger.debug(
            f"Reflection confidence {confidence} < {min_conf}, not consuming"
        )
        # Audit (#9): return None so a low-confidence reflection neither
        # persists nor consumes the daily quota. The native engine returns None
        # here (discard), so returning the raw output made the fallback
        # inconsistent — it counted (and the old code surfaced) reflections the
        # native would drop. Returning None keeps both engines aligned with the
        # "confidence < threshold auto-discards" contract.
        return None

    # Recuris absorption #4: validation-gated admission for the knowledge
    # merge. The paired bootstrap gate (core/learning/paired_gate) compares
    # the per-entry historical hit rate before/after this rewrite; a candidate
    # is admitted only when the CI excludes zero AND regressions stay within
    # reg_cap. "Not significant" ABSTAINS (keeps the current knowledge —
    # abstention is a valid outcome, not a rejection). Grayscale: gate_enabled
    # defaults to false, so the gate is a no-op until enabled.
    gate_enabled = False
    gate_reg_cap = 1
    gate_n_boot = 3000
    gate_mode = "shadow"
    gate_enforce = False
    try:
        if config is not None:
            gate_enabled = bool(config.get("gate_enabled", False))
            gate_reg_cap = int(config.get("gate_reg_cap", 1))
            gate_n_boot = int(config.get("gate_n_boot", 3000))
            gate_mode = str(config.get("gate_mode", "shadow") or "shadow").lower()
            gate_enforce = bool(config.get("gate_enforce", False))
    except Exception:
        pass
    if gate_enabled and gate_mode != "off" and memory_agent is not None and store is not None:
        try:
            # v1.3.2 (Phase 0): _entry_hit_scores prefers DB-observed rows
            # (access_count > 0 only). The old held_out_paired_gate(items, items)
            # compared identical sides — a fake comparison. Without real paired
            # before/after evidence the honest outcome is a SHADOW verdict (no
            # action), not a fabricated significance test.
            items = _entry_hit_scores(store, memory_agent, user_id)
            observed_n = len(items)
            if observed_n < 2:
                logger.info(
                    "reflection gate: only %d observed entries — shadow abstain",
                    observed_n)
                output["gate"] = {
                    "accept": False, "status": "insufficient",
                    "mode": "shadow",
                    "reason": f"only {observed_n} observed entries",
                    "n_items": observed_n,
                }
            else:
                paired = None
                getter = getattr(store, "get_gate_paired_samples", None)
                if callable(getter):
                    try:
                        paired = getter(user_id)
                    except Exception:
                        paired = None
                if paired and gate_mode == "enforce" and gate_enforce:
                    from .learning.paired_gate import held_out_paired_gate
                    base_i, cand_i = paired
                    verdict = held_out_paired_gate(
                        base_i, cand_i, reg_cap=gate_reg_cap, n_boot=gate_n_boot)
                    verdict["mode"] = "enforce"
                    verdict["enforced"] = True
                    output["gate"] = verdict
                else:
                    enforce_missing = (
                        gate_mode == "enforce" and gate_enforce and not paired)
                    output["gate"] = {
                        "accept": False,
                        "status": "insufficient" if enforce_missing else "shadow",
                        "mode": "enforce" if enforce_missing else "shadow",
                        "reason": (
                            "enforce requested but no real paired samples available"
                            if enforce_missing else
                            "shadow evaluation: post-merge paired evidence not measured yet"
                        ),
                        "n_items": observed_n,
                    }
        except Exception as e:
            # Gate failure must never block the reflection pipeline.
            logger.warning("reflection gate failed (open path): %s", e)

    # Consume the reflection into the memory stores.
    # v1.3.2 (Phase 0): expose trace usage on the returned output too.
    output["trace_used"] = bool(_record_traces)
    output["retrieval_traces"] = _record_traces[:8]
    # Enforce mode blocks only the gate-governed knowledge writes
    # (new_knowledge / procedural_rules) when a real paired verdict rejected
    # them. The returned output reflects what was accepted; blocked model
    # output stays available under gate.blocked_items for audit.
    result = output
    gate_verdict = output.get("gate") if isinstance(output.get("gate"), dict) else {}
    if (gate_mode == "enforce" and gate_enforce
            and gate_verdict.get("enforced")
            and not gate_verdict.get("accept")):
        result = dict(output)
        blocked_items = {
            "new_knowledge": list(output.get("new_knowledge") or []),
            "procedural_rules": list(output.get("procedural_rules") or []),
        }
        result["new_knowledge"] = []
        result["procedural_rules"] = []
        gate_verdict["blocked_knowledge"] = True
        gate_verdict["blocked_items"] = blocked_items
        result["gate"] = gate_verdict
        output = result
    consume_output = result
    if memory_agent is not None:
        knowledge_agent = getattr(memory_agent, "knowledge_agent", None)
        if knowledge_agent is not None:
            # P1-12 (v1.2.16 audit): pass user_id so reflection knowledge lands
            # in the user's own tenant, not the shared "default" bucket.
            _merge_semantic(consume_output, knowledge_agent, user_id)
            _merge_procedural(consume_output, knowledge_agent, user_id)
        user_agent = getattr(memory_agent, "user_agent", None)
        if user_agent is not None:
            _merge_user_preferences(consume_output, user_id, platform, user_agent)
        _update_rl_weights(consume_output, memory_agent)
        # P1-12: persist the reflection-derived knowledge to SQLite so it
        # survives restart. _merge_semantic/_merge_procedural only updated the
        # in-memory store; without this the insights vanished on reload and
        # could never be retrieved after a restart.
        try:
            persist = getattr(memory_agent, "store_reflection_knowledge", None)
            if persist is not None:
                items = list(consume_output.get("key_insights") or []) + \
                        list(consume_output.get("new_knowledge") or []) + \
                        list(consume_output.get("procedural_rules") or [])
                if items:
                    # Reflection must land in the scope of the source records,
                    # not the shared default bucket.
                    from collections import Counter
                    projects = Counter(str(r.get("project") or "default")
                                       for r in (records or [])
                                       if isinstance(r, dict))
                    profiles = Counter(str(r.get("profile") or "default")
                                       for r in (records or [])
                                       if isinstance(r, dict))
                    scope_project = projects.most_common(1)[0][0] if projects else None
                    scope_profile = profiles.most_common(1)[0][0] if profiles else None
                    persist(user_id, items, project=scope_project,
                            profile=scope_profile, platform=platform)
        except Exception as e:
            logger.warning(f"Failed to persist reflection knowledge: {e}")

    # Persist a reflection record (gated by the persistence flag).
    import time as _time
    # Audit (MED-7): the id must be unique per reflection. Second-granularity
    # int(time.time()) let two same-user reflections in the same second collide
    # on the reflections PK, so the second INSERT OR REPLACE silently overwrote
    # the first. time.time_ns() (sub-nanosecond-resolution wall clock) makes
    # same-process same-second collisions practically impossible, matching the
    # native engine's uuid-based uniqueness without changing the id prefix.
    record = {
        "id": f"reflection:{user_id}:{_time.time_ns()}",
        "user_id": user_id,
        "platform": platform,
        "source_episodic_ids": [r.get("id", f"rec_{i}") for i, r in enumerate(records)],
        "reflection": {
            "key_insights": output.get("key_insights", []),
            "user_preferences": output.get("user_preferences", []),
            "procedural_rules": output.get("procedural_rules", []),
            "new_knowledge": output.get("new_knowledge", []),
            "importance_scores": output.get("importance_scores", {}),
            "forget_suggestions": output.get("forget_suggestions", []),
            "confidence": confidence,
            # Recuris absorption #1: component attribution rides the record.
            "primary_owner": output.get("primary_owner", ""),
            "failure_type": output.get("failure_type", ""),
            # v1.2.19 audit (P2-E): carry how the attribution was derived
            # (llm / heuristic / empty) so consumers can tell LLM attribution
            # from the keyword-path default instead of mistaking it for a real
            # component decision.
            "attribution": output.get("attribution", "empty"),
        },
        "meta": {
            "source": output.get("source", "reflection"),
            "trace_used": bool(output.get("trace_used", False)),
            "retrieval_traces": _record_traces[:8],
            "gate": output.get("gate") if isinstance(output.get("gate"), dict) else {},
        },
    }
    if store is not None:
        _save_reflection(record, store, memory_agent)

    logger.info(f"Reflection consumed for {user_id}/{platform} (conf={confidence})")
    return output


def _prepare_reflection_context(records):
    """Build a keyword-based prompt for two-phase reflection API."""
    keywords = _extract_keywords(records, top_k=10)
    if not keywords:
        return ""
    texts = []
    all_raw = ""
    for r in records:
        txt = ""
        if isinstance(r, dict):
            txt = r.get("content", "") or r.get("text", "") or r.get("title", "")
            if txt:
                texts.append(txt[:200])
        elif isinstance(r, str):
            txt = r[:200]
            texts.append(txt)
        all_raw += " " + txt
    record_text = "\n".join(f"- {t}" for t in texts[:10])
    keyword_text = ", ".join(keywords[:8])
    trace_lines = []
    for r in (records or []):
        if not isinstance(r, dict):
            continue
        tr = r.get("trace")
        if not isinstance(tr, dict) or not tr:
            continue
        tr_query = str(tr.get("query") or "")[:200].replace("\n", " ")
        src_counts = tr.get("retrieved_counts_by_source") or {}
        top_ids = [
            f"{h.get('id', '')}:{h.get('source', '')}"
            for h in (tr.get("retrieved") or [])[:10]
            if isinstance(h, dict)
        ]
        trace_lines.append(
            f"- session={r.get('session_id', '')} query=\"{tr_query}\" "
            f"top_n={tr.get('top_n', 0)} sources={src_counts} "
            f"top_ids={','.join(top_ids)}")
        if len(trace_lines) >= 8:
            break
    if trace_lines:
        record_text += ("\n\nRetrieval traces (from the sessions being reflected on; "
                        "use for attribution):\n" + "\n".join(trace_lines))
    from .lang_utils import detect_language, get_prompt
    lang = detect_language(all_raw)
    prompt = get_prompt("reflect", lang, keywords=keyword_text, records=record_text)
    if not prompt:
        return ""
    return prompt


def _entry_hit_scores(store, memory_agent, user_id: str) -> dict:
    """Per-entry observability scores for the paired gate (Recuris #4).

    Returns {entry_id: score} where score = min(1.0, access_count / 5) for
    this user's knowledge entries. v1.3.2 (Phase 0): read from SQLite when
    available (only rows observed via access_count > 0), falling back to the
    in-memory store only for fake/offline stores without a DB.
    """
    scores = {}
    try:
        conn = getattr(store, "_conn", None)
        if conn is not None:
            with store._lock:
                rows = conn.execute(
                    "SELECT id, access_count FROM knowledge_memory "
                    "WHERE user_id=? AND access_count > 0",
                    (user_id,),
                ).fetchall()
            for row in rows:
                try:
                    acc = int(row[1] or 0)
                except (TypeError, ValueError):
                    acc = 0
                if acc > 0:
                    scores[row[0]] = min(1.0, acc / 5.0)
            return scores
    except Exception:
        logger.debug("_entry_hit_scores DB read failed; falling back", exc_info=True)
    knowledge_agent = getattr(memory_agent, "knowledge_agent", None)
    if knowledge_agent is None:
        return scores
    try:
        for entry_id, entry in knowledge_agent.store.items():
            uid = getattr(entry, "user_id", "") or ""
            if user_id and uid not in (user_id, "default"):
                continue
            meta = getattr(entry, "metadata", {}) or {}
            acc = meta.get("access_count", 0) if isinstance(meta, dict) else 0
            try:
                acc = int(acc)
            except (TypeError, ValueError):
                acc = 0
            if acc > 0:
                scores[entry_id] = min(1.0, acc / 5.0)
    except Exception:
        pass
    return scores


def _merge_semantic(output, knowledge_agent, user_id=None):
    """P1-A: write reflection insights/new knowledge back to the knowledge store.

    Consumes the output dict schema (output.key_insights / output.new_knowledge).
    Guarded per item so a bad entry never aborts the whole merge.

    P1-12 (v1.2.16 audit): carries ``user_id`` into each item's metadata so the
    entries are NOT dropped into the shared "default" bucket — a reflection for
    user A used to be retrievable by every user (knowledge_agent.search treats
    "default" as globally shared). Persistent persistence is handled by
    memory_agent.store_reflection_knowledge, which calls back with the items.
    """
    if not isinstance(output, dict):
        return
    for insight in output.get("key_insights") or []:
        try:
            meta = {"domain": "insight", "source": "reflection"}
            if user_id:
                meta["user_id"] = user_id
            knowledge_agent.add_document(content=insight, metadata=meta)
        except Exception as e:
            logger.warning(f"Failed to store reflection insight: {e}")
    for item in output.get("new_knowledge") or []:
        try:
            meta = {"domain": "knowledge", "source": "reflection"}
            if user_id:
                meta["user_id"] = user_id
            knowledge_agent.add_document(content=item, metadata=meta)
        except Exception as e:
            logger.warning(f"Failed to store reflection knowledge: {e}")


def _merge_procedural(output, knowledge_agent, user_id=None):
    """P1-A: write reflection procedural rules back to the knowledge store."""
    if not isinstance(output, dict):
        return
    for rule in output.get("procedural_rules") or []:
        try:
            meta = {"domain": "procedural", "source": "reflection"}
            if user_id:
                meta["user_id"] = user_id
            knowledge_agent.add_document(content=rule, metadata=meta)
        except Exception as e:
            logger.warning(f"Failed to store reflection rule: {e}")


def _merge_user_preferences(output, user_id, platform, user_agent):
    """P1-A: write reflection-derived user preferences back to the user store.

    Supports both "key=value" entries (parsed into a nested dict) and bare
    keys (stored as True).
    """
    if not isinstance(output, dict):
        return
    prefs_list = output.get("user_preferences") or []
    if not prefs_list:
        return
    prefs = {}
    for p in prefs_list:
        if not isinstance(p, str) or not p.strip():
            continue
        if "=" in p:
            k, v = p.split("=", 1)
            prefs[k.strip()] = v.strip()
        else:
            prefs[p.strip()] = True
    if not prefs:
        return
    try:
        # Audit (MED-10): pass platform through so reflection-derived
        # preferences land in the platform-specific bucket, not _default only.
        # user_agent.update() nests into both _default and the named platform
        # when platform is given, matching the store's per-platform contract.
        user_agent.update(user_id, "preferences", prefs, source="reflection",
                          platform=platform)
        logger.info(f"Updated {len(prefs)} reflection preferences for {user_id}/{platform}")
    except Exception as e:
        logger.warning(f"Failed to update reflection preferences: {e}")


def _update_rl_weights(output, memory_agent):
    """P1-A: deprioritize forget-suggestion areas from the reflection via decay_all.

    A single decay_all call regardless of suggestion count, so N suggestions
    don't compound exponential decay (0.95^N).
    """
    if not isinstance(output, dict) or not hasattr(memory_agent, "rl_optimizer"):
        return
    suggestions = output.get("forget_suggestions") or []
    if suggestions and hasattr(memory_agent.rl_optimizer, "decay_all"):
        try:
            memory_agent.rl_optimizer.decay_all()
            logger.info(
                f"RL weights decayed based on {len(suggestions)} reflection forget suggestion(s)"
            )
        except Exception as e:
            logger.warning(f"Failed to update RL weights: {e}")


def _save_reflection(record, store, memory_agent=None):
    """P1-A: persist a completed reflection record (respecting the persistence gate).

    Gate on the persistence flag when a memory agent is available
    (memory_agent.is_persistence_enabled()); when no agent is passed, fall
    through to the store so a caller that only has a store can still persist.
    """
    if not isinstance(record, dict) or store is None:
        return
    if memory_agent is not None and hasattr(memory_agent, "is_persistence_enabled"):
        if not memory_agent.is_persistence_enabled():
            return
    try:
        store.save_reflection(record)
    except Exception as e:
        logger.warning(f"Failed to save reflection: {e}")
