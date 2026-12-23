# echomind_memory.skill/memory_agent.py

import json
import math
import os
import threading
import random
import re
import hashlib
from datetime import datetime, timezone
from typing import List, Dict, Any, Optional
from pydantic import BaseModel, Field
import logging

logger = logging.getLogger("MemoryAgent")
logger.setLevel(logging.INFO)

from .models.context import ContextMessage, ContextMemory
from .models.task import TaskMemory
from .models.user import UserMemory
from .models.knowledge import KnowledgeEntry
from .models.experience import ExperienceEntry
from .models.memory_record import MemoryRecord
from .provenance import merge_tags
from .models.research import ResearchPaper, ResearchNote
from .reflective_agent import ReflectiveAgent
from .agents import (
    ContextMemoryAgent, TaskMemoryAgent, UserMemoryAgent,
    KnowledgeMemoryAgent, ExperienceMemoryAgent, ResearchMemoryAgent,
)


from .learning.rl_weight_optimizer import RLWeightOptimizer
from .storage.sqlite_store import SqliteStore, stable_memory_key
from .lang_utils import detect_language, get_features, get_inference_keywords, tokenize as adaptive_tokenize
from .chunking import chunk_text
from .evidence import compute_evidence
from . import scoring as _scoring
from . import lang_novelty as _lang_novelty
from .lifecycle import MemoryLifecycle
from .agents.evolution_agent import KnowledgeEvolutionAgent
from .agents.entity_agent import EntityAgent


class MainMemoryAgent:
    # ── Importance scoring constants ──
    _SCORE_USER_BASE = 0.8
    _SCORE_USER_PREF_BOOST = 0.2
    _SCORE_USER_HABITS_MULT = 0.8
    _SCORE_EXPERIENCE_BASE = 0.6
    # P4: frequency normalization cap — experience task frequency is unbounded
    # and multiplied by weights["frequency"], letting a hot task dominate
    # arbitrarily. Normalize log1p(freq)/log1p(cap) to [0,1] (config-overridable,
    # default 20 uses: freq 20 ↦ log1p(20)/log1p(20)=1.0; no config key needed,
    # cfg.get falls back to this class default).
    _SCORE_EXPERIENCE_FREQ_MAX = 20
    _SCORE_TASK_PROGRESS = 0.9
    _SCORE_TASK_HISTORY = 0.6
    _SCORE_CONTEXT_BASE = 0.7
    _SCORE_CROSS_PLATFORM_MULT = 0.5
    _SCORE_DOMAIN_BOOST = 0.1
    _SCORE_RESEARCH_DOMAIN_BOOST = 0.15
    _SCORE_FAILED_MULT = 1.3
    _SCORE_COMPLETED_MULT = 0.9
    _SCORE_RECENCY_DECAY_DAYS = 30
    _SCORE_RESEARCH_IMPORTANCE_WEIGHT = 0.3
    _DECAY_HALF_LIFE = 69  # days — freshness = 2^(-days / half_life)
    _FRESHNESS_STALE_THRESHOLD = 0.3  # below this → stale state
    _FRESHNESS_ARCHIVE_THRESHOLD = 0.1  # below this → archived
    # Cognitive-position (nok/fok/exo) freshness thresholds. Independently
    # tunable from the lifecycle thresholds above so the two axes can drift
    # apart later, but default to the same values for now.
    _COGNITIVE_FOK_THRESHOLD = 0.3  # freshness below this → fok (fading)
    _COGNITIVE_EXO_THRESHOLD = 0.1  # freshness below this → exo (external)

    # ── Core-term novelty (absorbed from AEIS longterm_gate._novelty) ──
    # New-concept detection thresholds + in-memory store floor that triggers the
    # DB fallback when building the "known core terms" set.
    _NOVELTY_THRESHOLD = 0.85      # novelty >= this → "new-concept sentence", skip replace/enrich downgrade
    _MIN_TERM_STORE_SIZE = 20      # in-memory knowledge entries below this → DB fallback
    _TERM_LIMIT = 500              # known-term corpus cap (memory & DB)

    def __init__(self, db_path: str = None, config_manager=None,
                 thread_spawner=None):
        from .config_manager import get_config_manager
        self.cfg = config_manager or get_config_manager()

        # v1.2.22: cap/truncation/load limits are configurable so scale can be
        # tuned without code changes. Defaults are intentionally higher than
        # the legacy 5,000/2,000 constants; see docs/CHANGELOG.
        try:
            self._max_items = max(1, int(self.cfg.get(
                "retrieval", "max_items", default=20000)))
        except (TypeError, ValueError):
            self._max_items = 20000
        try:
            self._max_content_chars = max(256, int(self.cfg.get(
                "storage", "max_content_chars", default=4000)))
        except (TypeError, ValueError):
            self._max_content_chars = 4000
        try:
            self._load_limit = max(1, int(self.cfg.get(
                "storage", "load_limit", default=20000)))
        except (TypeError, ValueError):
            self._load_limit = 20000
        try:
            self._retrieval_engine = str(self.cfg.get(
                "retrieval", "engine", default="fts") or "fts").lower()
        except Exception:
            self._retrieval_engine = "fts"
        try:
            self._evidence_threshold = float(self.cfg.get(
                "retrieval", "evidence_threshold", default=0.30))
        except (TypeError, ValueError):
            self._evidence_threshold = 0.30
        try:
            self._chunk_chars = max(256, int(self.cfg.get(
                "storage", "chunk_chars", default=1500)))
        except (TypeError, ValueError):
            self._chunk_chars = 1500
        try:
            self._hot_cache_limit = max(1, int(self.cfg.get(
                "storage", "hot_cache_limit", default=2000)))
        except (TypeError, ValueError):
            self._hot_cache_limit = 2000
        try:
            self._hot_context_limit = max(1, int(self.cfg.get(
                "storage", "hot_context_limit", default=100)))
        except (TypeError, ValueError):
            self._hot_context_limit = 100

        self.context_agent = ContextMemoryAgent(max_sessions=5)
        self.task_agent = TaskMemoryAgent(max_items=self._max_items)
        self.user_agent = UserMemoryAgent()
        self.knowledge_agent = KnowledgeMemoryAgent(max_items=self._max_items)
        self.experience_agent = ExperienceMemoryAgent(max_items=self._max_items)
        self.research_agent = ResearchMemoryAgent()

        # DB path: explicit argument > config db.path > ~/.echomind/memory.db.
        # db.pragmas from the same config section is applied on connect().
        if db_path is None:
            try:
                cfg_db = self.cfg.get("db", "path", default=None)
            except Exception:
                cfg_db = None
            if cfg_db:
                db_path = os.path.expanduser(str(cfg_db))
        try:
            cfg_pragmas = self.cfg.get_section("db").get("pragmas")
        except Exception:
            cfg_pragmas = None
        try:
            fts_all_tables = bool(self.cfg.get(
                "retrieval", "fts_all_tables", default=True))
        except Exception:
            fts_all_tables = True
        try:
            fts_trigram_enabled = bool(self.cfg.get(
                "retrieval", "fts_trigram_enabled", default=True))
        except Exception:
            fts_trigram_enabled = True
        self.db = SqliteStore(
            db_path,
            pragmas=cfg_pragmas if isinstance(cfg_pragmas, list) else None,
            load_limit=self._load_limit,
            fts_all_tables=fts_all_tables,
            fts_trigram_enabled=fts_trigram_enabled)

        # Optional context-propagating thread spawner (Hermes v0.23 passes
        # spawn_context_thread). Core stays framework-agnostic; without one we
        # fall back to a plain daemon thread.
        self._thread_spawner = thread_spawner
        # Per-agent LLM client: isolated from the process-wide singleton so a
        # multiplexed gateway cannot leak one profile's endpoint/api_key into
        # another's reflection/domain-detect calls.
        self._llm_client = None
        self._llm_client_built = False

        rl_config = self.cfg.get_section("rl")
        self.rl_optimizer = RLWeightOptimizer(
            initial_weights=rl_config.get("initial_weights", {
                "relevance": 0.4,
            }),
            learning_rate=rl_config.get("learning_rate", 0.07),
            decay_factor=rl_config.get("decay_factor", 0.97),
            max_buffer_size=rl_config.get("max_buffer_size", 50),
            kpop_threshold=rl_config.get("kpop", {}).get("threshold", 2.0),
            kpop_max_extra=rl_config.get("kpop", {}).get("max_extra", 0.3),
        )
        self._persistence_enabled = False
        self._store_count: dict = {}
        self._pending_reflection = False
        # P0-1 (v1.2.16 audit): which user/profile a pending reflection belongs
        # to. The Hermes store path sets these so the atexit/HTTP shutdown can
        # flush to the correct account (previously only a bare bool existed and
        # main.py's atexit call could not supply the required user_id).
        self._pending_reflection_user = ""
        self._pending_reflection_profile = ""
        self._pending_reflection_project = ""
        # P2-2 (v1.2.17 review): platform of the pending reflection, so shutdown
        # attributes it to the right transport rather than hardcoding hermes.
        self._pending_reflection_platform = ""
        self._store_lock = threading.Lock()
        # v1.2.20: serialize the reset+reload that follows a bulk DB delete.
        # Two concurrent delete/cleanup calls could otherwise interleave their
        # clear/load phases; RLock so the helper can be called with the lock held.
        self._reload_lock = threading.RLock()
        self._research_kw_cache = None
        # RL significance verification:
        # baseline hits (fixed window) + per-user feedback counter since last verify
        self._baseline_hits: Dict[str, List[bool]] = {}
        self._feedback_since_verify: Dict[str, int] = {}
        self._verify_fail_count: Dict[str, int] = {}
        self._VERIFY_EVERY = 50  # run verification per this many feedbacks
        # C-H1/P3: track the in-flight auto-reflection thread so shutdown can
        # join() it before closing the DB (a daemon thread left behind races
        # disable_persistence() and silently drops the reflection).
        self._reflection_thread = None

        ref_config = self.cfg.get_section("reflection")
        self.reflective = ReflectiveAgent(self.db, self, config=ref_config)

        # P2 (v1.2.18 refactor): lifecycle state machine extracted to
        # core/lifecycle.py; the two delegate methods below call into it.
        self.lifecycle = MemoryLifecycle(
            self.db, self.knowledge_agent, self.cfg,
            freshness_fn=self._freshness,
            persistence_enabled_fn=lambda: self._persistence_enabled,
            stale_threshold=self._FRESHNESS_STALE_THRESHOLD,
            archive_threshold=self._FRESHNESS_ARCHIVE_THRESHOLD,
            cognitive_fok_threshold=self._COGNITIVE_FOK_THRESHOLD,
            cognitive_exo_threshold=self._COGNITIVE_EXO_THRESHOLD,
        )
        # P2 (v1.2.18 refactor): evolution detection + entity extraction moved
        # to core/agents/*; the delegates below call into them.
        self.evolution_agent = KnowledgeEvolutionAgent(
            self.db, self.knowledge_agent, self.cfg,
            llm_getter=lambda: (self._get_llm_client() if hasattr(self, '_get_llm_client') else None),
            persistence_enabled_fn=lambda: self._persistence_enabled,
            novelty_threshold=self._NOVELTY_THRESHOLD,
            min_term_store_size=self._MIN_TERM_STORE_SIZE,
            term_limit=self._TERM_LIMIT,
        )
        self.entity_agent = EntityAgent(
            self.cfg,
            llm_getter=lambda: (self._get_llm_client() if hasattr(self, '_get_llm_client') else None),
        )

    def enable_persistence(self):
        if self._persistence_enabled:
            return
        self.db.connect()
        self.db.ensure_tables()
        self._persistence_enabled = True
        self.context_agent.bind_store(self.db)
        self._load_from_db()  # Load history on startup
        logger.info("SQLite persistence enabled (7 tables, 6 memory types loaded)")

    def _load_from_db(self):
        """Restore all memories from SQLite to memory agents."""
        all_data = self.db.load_all(
            hot_knowledge_limit=(self._hot_cache_limit
                                 if self._retrieval_engine == "fts" else None),
            hot_context_limit=(self._hot_context_limit
                               if self._retrieval_engine == "fts" else None))
        loaded = {"users": 0, "tasks": 0, "experiences": 0, "contexts": 0,
                   "knowledge": 0, "papers": 0, "notes": 0}

        # 1. User memory
        for u in all_data.get("users", []):
            uid = u["user_id"]
            uprofile = u.get("profile", "default")
            store_key = f"{uid}:{uprofile}"
            self.user_agent.store[store_key] = UserMemory(
                user_id=uid, profile=uprofile,
                preferences=u["preferences"],
                habits=u["habits"], history=u["history"],
                version=u.get("version", 1))
            self.user_agent.cache[store_key] = self.user_agent.store[store_key]
            loaded["users"] += 1

        # 2. Task memory
        for t in all_data.get("tasks", []):
            _t_meta = t.get("metadata") if isinstance(t.get("metadata"), dict) else {}
            # The DB primary key is the hashed stable_memory_key, so the ORIGINAL
            # task_id is restored from metadata (falling back to the hashed id for
            # legacy rows). Without this, get_recent_tasks() returned the hashed
            # key after a restart and last_access reconstruction double-hashed it.
            _raw_task_id = (_t_meta.get("task_id") or t.get("task_id")
                            or t.get("id", ""))
            task = TaskMemory(
                user_id=t["user_id"], project=t.get("project","default"),
                # A1/P7 fix: restore the task's profile on reload. Without it,
                # a non-default-profile task would be born as "default" here,
                # silently breaking task-level profile isolation (research and
                # knowledge rows DO restore profile; tasks were the odd one out).
                profile=t.get("profile","default"),
                session_id=t.get("session_id",""),
                session_title=t.get("session_title",""),
                task_id=_raw_task_id,
                title=t.get("title",""), status=t.get("status","pending"),
                steps=t.get("steps",[]), tags=t.get("tags",[]),
                created_at=self._parse_db_ts(t.get("created_at")),
                updated_at=self._parse_db_ts(t.get("updated_at")))
            task.metadata = t.get("metadata", {})
            self.task_agent.store[t.get("id", "")] = task
            loaded["tasks"] += 1

        # 3. Experience memory
        for e in all_data.get("experiences", []):
            exp = ExperienceEntry(
                user_id=e.get("user_id",""), project=e.get("project","default"),
                profile=e.get("profile","default"),
                session_id=e.get("session_id",""),
                session_title=e.get("session_title",""),
                task_type=e.get("task_type","default"),
                success=bool(e.get("success",0)),
                steps_sequence=e.get("steps_sequence",[]),
                summary=e.get("summary",""), tags=e.get("tags",[]),
                created_at=self._parse_db_ts(e.get("created_at")),
                last_access_at=self._parse_db_ts(e.get("last_access_at")))
            exp.frequency = e.get("frequency", 1)  # restore persisted frequency
            # v1.2.14 provenance: restore origin columns into in-memory
            # metadata so origin-filtered retrieval covers reloaded rows.
            # P2-4 fix (v1.2.14 review): the provenance envelope now persists
            # in the experience metadata column (migration v11), so exports
            # keep the real envelope instead of falling back.
            _exp_meta = {
                "origin_platform": e.get("origin_platform", ""),
                "origin_client": e.get("origin_client", ""),
            }
            _exp_env = e.get("metadata")
            if isinstance(_exp_env, str):
                try:
                    _exp_env = json.loads(_exp_env)
                except Exception as _env_err:
                    # P3.3: a malformed metadata JSON silently dropped the
                    # provenance envelope; make the failure observable.
                    logger.warning(
                        "experience metadata JSON unparsable (id=%s): %s",
                        e.get("id", ""), _env_err)
                    _exp_env = None
            if isinstance(_exp_env, dict) and isinstance(_exp_env.get("envelope"), dict):
                _exp_meta["envelope"] = _exp_env["envelope"]
            exp.metadata = _exp_meta
            self.experience_agent.store[e.get("id","")] = exp
            exp.id = e.get("id", exp.id)  # align model id with DB key before indexing
            self.experience_agent._index_entry(exp)
            self.experience_agent._summary_index[int(hashlib.md5(f"{exp.user_id}:{exp.summary}".encode()).hexdigest(), 16) % (2**63 - 1)] = e.get("id","")
            loaded["experiences"] += 1

        # 4. Context memory（Restore with session isolation）
        # Load in reverse order (oldest first) so LRU eviction removes oldest, not newest
        for c in reversed(all_data.get("contexts", [])):
            session_id = c.get("session_id", "")
            messages = c.get("messages", [])
            for msg in messages:
                if isinstance(msg, dict) and "role" in msg:
                    self.context_agent.add_message(msg, session_id=session_id)
            loaded["contexts"] += 1

        # 5. Knowledge memory
        for k in all_data.get("knowledge", []):
            metadata = dict(k.get("metadata", {}))
            metadata.setdefault("project", k.get("project", "default"))
            # P8/A-M1 fix: carry the knowledge row's profile into in-memory
            # metadata so knowledge_agent.search's profile filter applies to
            # reloaded entries too (metadata.setdefault reads metadata first,
            # so any migration-era profile already stored wins).
            metadata.setdefault("profile", k.get("profile", "default"))
            metadata.setdefault("session_id", k.get("session_id", ""))
            metadata.setdefault("session_title", k.get("session_title", ""))
            metadata.setdefault("tags", k.get("tags", []))
            metadata.setdefault("entry_type", k.get("entry_type", "fact"))
            metadata.setdefault("prerequisites", k.get("prerequisites", []))
            metadata.setdefault("output_template", k.get("output_template", ""))
            # v1.2.14 provenance: restore origin columns so origin-filtered
            # retrieval covers reloaded entries too.
            metadata.setdefault("origin_platform", k.get("origin_platform", ""))
            metadata.setdefault("origin_client", k.get("origin_client", ""))
            # Column-backed counters/trust live outside the metadata JSON; mirror
            # them in so scoring, export and the RL fingerprint gate agree with
            # the DB after a reload (previously only the JSON blob was restored,
            # so access_count reset to 0 and trust_score was always the 0.5 default).
            # ``or`` guards: the columns are nullable, and a NULL must restore
            # as 0 / 0.5 rather than a None that later breaks numeric scoring.
            metadata.setdefault("access_count", k.get("access_count") or 0)
            _trust = k.get("trust_score")
            metadata.setdefault("trust_score",
                                0.5 if _trust is None else _trust)
            if "category" not in metadata and "domain" in k:
                metadata["category"] = k["domain"]
            entry = KnowledgeEntry(
                content=k.get("content",""),
                metadata=metadata,
                user_id=k.get("user_id", k.get("metadata", {}).get("user_id", "default")),
                created_at=self._parse_db_ts(k.get("created_at")),
                last_access_at=k.get("last_access_at") or "")
            entry.id = k.get("id", entry.id)
            self.knowledge_agent.store[entry.id] = entry
            self.knowledge_agent._add_to_index(entry)
            # F5 (v1.2.15 audit): the index key is tenant-scoped, matching
            # add_document's hash so cross-user same-content rows don't
            # collapse into one in-memory entry.
            _emeta = entry.metadata if isinstance(entry.metadata, dict) else {}
            self.knowledge_agent._content_index[
                self.knowledge_agent._tenant_content_hash(
                    self.knowledge_agent._entry_uid(entry), entry.content,
                    project=_emeta.get("project", ""),
                    profile=_emeta.get("profile", ""))
            ] = entry.id
            loaded["knowledge"] += 1

        # 6. Research papers
        for p in all_data.get("research_papers", []):
            paper = ResearchPaper(
                id=p.get("id",""), user_id=p.get("user_id","default"),
                project=p.get("project","default"),
                profile=p.get("profile","default"),
                title=p.get("title",""),
                authors=p.get("authors",[]), year=p.get("year"),
                journal=p.get("journal",""), abstract=p.get("abstract",""),
                keywords=p.get("keywords",[]), domain=p.get("domain","general"),
                paper_type=p.get("paper_type","theory"),
                key_points=p.get("key_points",[]),
                importance_score=p.get("importance_score",0.5),
                created_at=self._parse_db_ts(p.get("created_at")),
                last_access_at=p.get("last_access_at") or "")
            # v1.2.14 provenance (P2-3 review fix): restore origin fields into
            # the paper's metadata so the markdown export renders a source line.
            _p_meta = dict(paper.metadata)
            _p_meta.setdefault("origin_platform", p.get("origin_platform", ""))
            _p_meta.setdefault("origin_client", p.get("origin_client", ""))
            if isinstance(p.get("metadata"), dict) and isinstance(p["metadata"].get("envelope"), dict):
                _p_meta.setdefault("envelope", p["metadata"]["envelope"])
            paper.metadata = _p_meta
            self.research_agent.papers[paper.id] = paper
            loaded["papers"] += 1

        # 7. Research notes
        for n in all_data.get("research_notes", []):
            note = ResearchNote(id=n.get("id",""), user_id=n.get("user_id",""),
                project=n.get("project","default"),
                profile=n.get("profile","default"),
                topic=n.get("topic",""), content=n.get("content",""),
                linked_papers=n.get("linked_papers",[]),
                tags=n.get("tags",[]),
                created_at=self._parse_db_ts(n.get("created_at")),
                updated_at=self._parse_db_ts(n.get("updated_at")))
            self.research_agent.notes[note.id] = note
            loaded["notes"] += 1

        if sum(loaded.values()) > 0:
            logger.info(f"Loaded from DB: {loaded}")
        else:
            logger.info("Empty DB — fresh start")

        # 8. RL Weight restoration — use first user found (deterministic, not "last found")
        saved_weights = self.db.load_rl_weights("default")
        # P5-A audit (MED-4): remember WHICH user's weights were restored so we
        # can set the optimizer's active-user cursor to match. Previously the
        # weights (possibly a specific user's) were loaded while _active_user_id
        # stayed "default", leaving the read-through meta-state out of sync with
        # the loaded weights until the first explicit per-user reload.
        saved_user = "default"
        if not saved_weights and loaded.get("users", 0) > 0 and self.user_agent.store:
            for store_key, u in list(self.user_agent.store.items()):
                w = self.db.load_rl_weights(u.user_id, profile=u.profile)
                if w:
                    saved_weights = w
                    saved_user = u.user_id
                    break  # Use first found, not last
        # If no user-specific weights found, try loading from user preferences JSON
        if not saved_weights and loaded.get("users", 0) > 0:
            for store_key, u in list(self.user_agent.store.items()):
                prefs = u.preferences if hasattr(u, 'preferences') else {}
                if isinstance(prefs, dict) and 'rl_weights' in prefs:
                    raw = prefs['rl_weights']
                    if isinstance(raw, str):
                        try:
                            # P3.1 fix (v1.2.14 review follow-up): the local
                            # `import json` made `json` a function-local name
                            # for the WHOLE of _load_from_db, so the earlier
                            # experience-envelope json.loads raised
                            # UnboundLocalError and every envelope was
                            # silently dropped. The module-level import at the
                            # top of this file covers all uses here.
                            raw = json.loads(raw)
                        except (json.JSONDecodeError, TypeError):
                            raw = None
                    # A-M2/P16 fix: guard against a non-dict / corrupted value
                    # (e.g. a list from a bad merge). The eager indexing below
                    # (weights["relevance"], etc.) would otherwise crash
                    # retrieve_for_task. Only accept a dict of numbers.
                    if isinstance(raw, dict) and all(
                        isinstance(key, str) and isinstance(val, (int, float))
                        for key, val in raw.items()
                    ):
                        saved_weights = raw
                        saved_user = u.user_id
                        logger.info("RL weights restored from preferences JSON for %s", u.user_id)
                    else:
                        logger.warning("RL weights in preferences JSON for %s are invalid (type=%s); ignoring",
                                       u.user_id, type(raw).__name__)
                    break
        if saved_weights:
            # Route through load_weights_for_user so missing/partial dimensions
            # are schema-completed (B-M1/P9) instead of crashing later in
            # _compute_importance's eager weights["..."] indexing.
            self.rl_optimizer.load_weights_for_user(saved_weights, user_id=saved_user)
            logger.info(f"RL weights restored: {self.rl_optimizer.get_current_weights()}")

        # P1-1: Initialize memory states for loaded records
        self._update_memory_states()

    def disable_persistence(self):
        self._persistence_enabled = False
        if hasattr(self, 'db') and self.db:
            self.db.close()

    def is_persistence_enabled(self) -> bool:
        return self._persistence_enabled

    def refresh_config(self):
        """Re-read captured config sections after cfg.on_reload event."""
        self._research_kw_cache = None
        # Rebuild this agent's LLM client from the (possibly changed) config.
        self._llm_client = None
        self._llm_client_built = False
        # P2.6: clear every cache derived from config, so a reload actually
        # takes effect everywhere (previously the LLM domain map and the
        # core-term novelty cache kept stale pre-reload data).
        self.__dict__.pop("_llm_domain_cache", None)
        if getattr(self, "evolution_agent", None) is not None:
            self.evolution_agent.cache = {}
        # P2-12 (v1.2.16 audit): the research agent's domain list is loaded
        # lazily from ConfigManager and likewise must drop its derived cache on
        # reload, or an edited domain_keywords never takes effect until restart.
        self.research_agent._domain_cache = None
        try:
            self.reflective.config = self.cfg.get_section("reflection")
            # P2.6: the daily limit is derived from reflection.max_daily and
            # was frozen at ReflectiveAgent.__init__ — recompute it so a
            # max_daily hot-update takes effect.
            if hasattr(self.reflective, "refresh_daily_limit"):
                self.reflective.refresh_daily_limit()
        except Exception:
            pass

    def clear_pending_reflection(self):
        # P3.1: the dead threading.Event is gone — the boolean plus the store
        # lock is the actual synchronization (the Event was never set/wait-ed).
        self._pending_reflection = False
        self._pending_reflection_user = ""
        self._pending_reflection_profile = ""
        self._pending_reflection_project = ""
        self._pending_reflection_platform = ""

    def _set_pending(self, user_id: str, profile: str = None,
                     platform: str = None, project: str = None):
        """Mark a pending auto-reflection and the user/profile it belongs to.

        P0-1 (v1.2.16 audit): a bare boolean told the exit path only that a
        reflection was due, not for whom — so main.py's atexit call could not
        supply the required user_id and every Hermes pending reflection was
        dropped at exit. Storing the owner makes shutdown() flush to the right
        user+profile instead of the configured default.

        P2-2 (v1.2.17 review): platform is recorded too. shutdown() used to
        hardcode platform="hermes", so HTTP/atexit flushes were misattributed
        to the hermes platform and skewed platform-weighted retrieval.
        """
        self._pending_reflection = True
        self._pending_reflection_user = user_id
        self._pending_reflection_profile = profile or ""
        if project:
            self._pending_reflection_project = project
        if platform:
            self._pending_reflection_platform = platform

    def _set_pending_owner(self, user_id: str, profile: str = None,
                           platform: str = None, project: str = None):
        """Record WHO a reflection would belong to, WITHOUT marking one due.

        P2-7 (v1.2.17 review): hermes_provider.shutdown() used _set_pending() as
        a best-effort owner hint, but that method sets _pending_reflection=True
        — so every Hermes session exit fabricated a pending reflection and
        fired a real LLM reflection that was never due, burning the daily
        quota. Owner attribution must not schedule work.
        """
        self._pending_reflection_user = user_id
        self._pending_reflection_profile = profile or ""
        if project:
            self._pending_reflection_project = project
        if platform:
            self._pending_reflection_platform = platform

    def shutdown(self, join_timeout: float = None):
        """Gracefully flush pending reflections and close persistence.

        P0-1/P1-10/P1-13 (v1.2.16 audit): the exit/cleanup paths were split
        across three entry points (main.py atexit, http_api lifespan, and
        hermes_provider.shutdown) with inconsistent behavior — main.py omitted
        the required user_id (TypeError dropped silently), http_api never
        joined the reflection thread, and every join bound was 30s against an
        LLM budget of up to ~3×60s retries. All three now call this one method:
        flush the pending reflection to its recorded owner, join the in-flight
        thread (bounded by the LLM budget), THEN disable persistence so the
        DB is never closed under a still-running reflection thread.
        """
        if not self._persistence_enabled:
            return
        try:
            if self._pending_reflection:
                owner = self._pending_reflection_user or ""
                profile = self._pending_reflection_profile or None
                # P2-2 (v1.2.17 review): attribute to the recorded transport,
                # not a hardcoded "hermes" (which mislabeled every HTTP/atexit
                # flush and skewed platform-weighted retrieval).
                platform = self._pending_reflection_platform or "http"
                self._trigger_auto_reflection(
                    owner, profile=profile, platform=platform)
        except Exception:
            logger.exception("shutdown: failed to schedule pending reflection")
        t = getattr(self, "_reflection_thread", None)
        if t is not None and t.is_alive():
            # P1-13 (v1.2.16 audit): bound the wait by the LLM budget instead of
            # a fixed 30s — chat() retries up to 3×timeout (default 60s), so a
            # slow endpoint legitimately needs longer; give it the full budget
            # plus a little slack rather than abandoning a due reflection.
            if join_timeout is None:
                llm_timeout = 60
                try:
                    llm_timeout = int(self.cfg.get("llm", "timeout", default=60) or 60)
                except Exception:
                    pass
                join_timeout = max(30, 3 * llm_timeout + 5)
            t.join(timeout=join_timeout)
            if t.is_alive():
                logger.warning(
                    "shutdown: reflection thread still alive after %.0fs — "
                    "reflection may be dropped", join_timeout)
        try:
            self.disable_persistence()
        except Exception:
            logger.exception("shutdown: disable_persistence failed")
        self.clear_pending_reflection()

    def _trigger_auto_reflection(self, user_id: str, profile: str = None,
                                 platform: str = "http",
                                 batch_size: int = None):
        """Schedule auto-reflection in background thread (non-blocking).

        C-M1/P14: accepts profile and platform so the Hermes path can scope the
        episodic records to the active profile and attribute the reflection to
        "hermes" instead of the hardcoded "http". Non-Hermes callers keep the
        original "http" behavior.

        M2/P11: accepts the already-drawn batch_size from the trigger path.
        Previously _run re-drew random.uniform(config_range) on its own, so a
        small second draw could fall under min_records and deterministically
        drop a reflection that the trigger had already decided to fire.
        """
        import threading
        agent = self

        def _run():
            try:
                # F1 (v1.2.15 audit): the old form assigned to the closure's
                # own name on the RHS — reading `batch_size` before assignment
                # raised UnboundLocalError on EVERY auto-reflection and the
                # except below swallowed it. Use a distinct local name.
                min_records = agent.reflective.config.get("min_records", 6)
                bs = batch_size if batch_size is not None else agent.reflective.config.get("batch_size", 8)
                if isinstance(bs, (list, tuple)):
                    bs = int(random.uniform(bs[0], bs[1]))
                # P1-9 (v1.2.16 audit): clamp the drawn batch to min_records.
                # The shipped batch_size range ([5,12] in echomind_config and
                # FALLBACK_CONFIG) can roll 5 while min_records=6, and a
                # sub-min batch made len(records) < min_records deterministically
                # drop the scheduled reflection. Clamping here covers the count
                # path, the correction path and any direct caller at once.
                bs = max(int(bs), min_records)
                records = agent.get_recent_episodic(user_id, count=bs,
                                                    profile=profile)
                if len(records) < min_records:
                    return
                llm = agent._get_llm_client()
                if llm and llm.available:
                    result = agent.reflective.reflect_with_llm(
                        records, user_id, platform, llm.chat)
                    if result:
                        # Audit (MED-6): the reflection record is ALREADY persisted
                        # by _process_reflection (reached via reflect_with_llm ->
                        # _reflect_records) in both the fallback and native engines,
                        # on both the auto and the HTTP two-phase paths. The previous
                        # duplicate db.save_reflection(auto:...) emitted a SECOND row
                        # per auto-reflection with identical content (and a
                        # second-granularity id). Removing it leaves _process_reflection
                        # as the single writer — which also stops persisting
                        # low-confidence results (they return without persisting).
                        logger.info(
                            "Auto-reflection: %d insights (confidence=%.2f) — "
                            "record persisted by _process_reflection",
                            len(result.key_insights), result.confidence)
            except Exception as e:
                # P3.3: this is a data-loss path (a due reflection is dropped);
                # it must be observable, not debug-silent.
                logger.warning("Auto-reflection failed: %s", e)

        t = None
        spawner = getattr(self, "_thread_spawner", None)
        if callable(spawner):
            try:
                t = spawner(target=_run, name="echomind-reflection", daemon=True)
            except Exception:
                logger.debug("thread_spawner failed; using plain thread", exc_info=True)
                t = None
        if t is None:
            t = threading.Thread(target=_run, daemon=True)
        self._reflection_thread = t
        t.start()

    @staticmethod
    def _flatten_domain_keywords(domain_entry) -> list:
        """Extract zh+en keyword lists from either flat or nested domain entry format."""
        if not isinstance(domain_entry, dict):
            return []
        if "keywords" in domain_entry and isinstance(domain_entry["keywords"], dict):
            inner = domain_entry["keywords"]
            return inner.get("zh", []) + inner.get("en", [])
        return domain_entry.get("zh", []) + domain_entry.get("en", [])

    def _extract_task_features(self, task_context: str) -> Dict[str, Any]:
        if self._research_kw_cache is None:
            domain_keywords = self.cfg.get("domain", "keywords", default={})
            research_keywords = []
            for domain_id, entry in domain_keywords.items():
                research_keywords.extend(self._flatten_domain_keywords(entry))
            self._research_kw_cache = set(kw.lower() for kw in research_keywords)
        research_keywords = self._research_kw_cache
        lang = detect_language(task_context)
        feat_cfg = get_features(lang)
        research_domain = self._detect_research_domain(task_context, lang)
        features = {
            "is_complex": any(k in task_context.lower() for k in feat_cfg.get("complex", [])),
            "has_history": any(k in task_context.lower() for k in feat_cfg.get("history", [])),
            "domain": research_domain,
            "task_type": "analysis" if any(k in task_context.lower() for k in feat_cfg.get("analysis", [])) else "general",
            "requires_research": any(k in task_context.lower() for k in research_keywords),
            "requires_knowledge": any(k in task_context.lower() for k in
                feat_cfg.get("knowledge", ["knowledge", "documentation", "standard", "agreement"])),
            "research_domain": research_domain,
            "language": lang,
        }
        return features

    def _extract_task_tags(self, context: List[Dict]) -> List[str]:
        """Extract topic tags from conversation context via keyword heuristics."""
        topic_kw = self.cfg.get_section("topic_keywords") or {}
        if not topic_kw:
            return []
        combined = " ".join(m.get("content", "") for m in context).lower()
        matched = set()
        for tag, langs in topic_kw.items():
            if isinstance(langs, dict):
                all_kw = langs.get("zh", []) + langs.get("en", [])
            elif isinstance(langs, list):
                all_kw = langs
            else:
                continue
            if any(k.lower() in combined for k in all_kw):
                matched.add(tag)
        return list(matched)[:5]

    def _detect_research_domain(self, text: str, lang: str = None) -> str:
        """Hybrid domain detection: keyword match → LLM semantic fallback.

        Keyword matching is fast and free — always tried first.
        If no keyword match and LLM is available, uses LLM for semantic
        domain detection (e.g. 'ML' → 'ai', 'rowing data' → custom domain).
        """
        domain_keywords = self.cfg.get("domain", "keywords", default={})
        t = text.lower()

        # Phase 1: fast keyword match
        for domain_id, entry in domain_keywords.items():
            all_kw = self._flatten_domain_keywords(entry)
            if any(k.lower() in t for k in all_kw):
                return domain_id

        # Phase 2: LLM semantic fallback (only when keyword match fails)
        # F7 (v1.2.15 audit): this sync LLM call sat on the hot retrieve path
        # — 60s timeout × 3 attempts ≈ 181s worst case per retrieval. Domain
        # detection has a "general" fallback, so the LLM phase is opt-in via
        # retrieval.llm_domain_detect (default off) and hard-bounded to 5s.
        try:
            llm_gate = self.cfg.get("retrieval", "llm_domain_detect", default=False)
        except Exception:
            llm_gate = False
        if not llm_gate:
            return self.cfg.get("domain", "default", default="general")
        # D4 fix: cache the LLM result per normalized text key so repeated
        # in-session retrievals with the same query don't synchronously call the
        # LLM on the hot retrieve path (blocking + token cost). The cache is
        # bounded to avoid unbounded growth.
        _cache = self.__dict__.setdefault("_llm_domain_cache", {})
        cache_key = hashlib.md5(t.encode("utf-8")).hexdigest() if isinstance(t, str) else ""
        if cache_key and cache_key in _cache:
            return _cache[cache_key]
        try:
            llm = self._get_llm_client()
            if llm is not None and llm.available:
                result = self._llm_detect_domain(llm, text, domain_keywords, lang or "en")
                if cache_key:
                    if len(_cache) >= 512:
                        _cache.pop(next(iter(_cache)))
                    _cache[cache_key] = result
                return result
        except Exception:
            logger.debug("LLM domain detection unavailable, falling back to keyword match")
            pass

        return self.cfg.get("domain", "default", default="general")

    def _llm_detect_domain(self, llm, text: str, domain_keywords: dict,
                           lang: str = "en") -> str:
        """Use LLM to determine which domain best matches the text."""
        domain_list = "\n".join(
            f"- {did}: {self._flatten_domain_keywords(kw)[:3]}"
            for did, kw in domain_keywords.items()
        )
        from .lang_utils import get_prompt
        prompt = get_prompt("domain_detect", lang,
                            domain_list=domain_list, text=text[:300])
        if not prompt:
            prompt = (
                "Which research domain best matches this text? "
                "Reply with ONLY the domain ID from the list below.\n\n"
                f"Domains:\n{domain_list}\n\n"
                f"Text: {text[:300]}"
            )
        # F7 (v1.2.15 audit): override the 60s config timeout — a domain
        # detection must never block a retrieval for minutes.
        result = llm.chat(prompt, temperature=0, max_tokens=20, timeout=5).strip()
        # L-5 fix: match domain IDs exactly (normalize punctuation/whitespace)
        # instead of a raw substring scan. Substring matching mis-triggers when
        # an ID is a prefix of another (e.g. "ai" matching "ai_ethics" output)
        # or when a keyword inside the text happens to contain an ID literally.
        # Longest IDs first so a prefix relationship can't shadow the real one.
        cleaned = "".join(ch for ch in result if ch.isalnum() or ch == "_")
        for did in sorted(domain_keywords, key=len, reverse=True):
            if cleaned == did:
                return did
        return self.cfg.get("domain", "default", default="general")

    def _get_llm_client(self):
        """Per-agent LLM client built from this agent's own config.

        Deliberately NOT the module-level singleton: under a multi-profile
        gateway each agent must use its own endpoint/api_key. ``None`` means the
        LLM is disabled (provider=none) or construction failed.
        """
        if not getattr(self, "_llm_client_built", False):
            try:
                from .llm_client import new_llm_client
                self._llm_client = new_llm_client(self.cfg.get_section("llm"))
                self._llm_client_built = True
            except Exception:
                # v1.2.20: do NOT cache the failure. The old code set
                # _llm_client_built=True in every case, so one transient /
                # malformed config (e.g. a YAML-null api_key) disabled the LLM
                # for the agent's whole lifetime with only a debug log. Stay
                # unbuilt so the next call retries; construction is local and
                # cheap (no network).
                logger.warning("Per-agent LLM client init failed; will retry",
                               exc_info=True)
                self._llm_client = None
        return self._llm_client

    @staticmethod
    def _record_origin(record: Any) -> tuple:
        """Extract (origin_platform, origin_client) from an aggregated record.

        v1.2.14: knowledge/experience records carry origin in their metadata
        dict; context rows carry it as top-level keys from the DB columns.
        Missing values read as "" (legacy rows), which the origin filter always
        passes.
        """
        if isinstance(record, dict):
            meta = record.get("metadata")
            meta = meta if isinstance(meta, dict) else {}
            platform = record.get("origin_platform") or meta.get("origin_platform") or ""
            client = record.get("origin_client") or meta.get("origin_client") or ""
            return str(platform), str(client)
        meta = getattr(record, "metadata", None)
        meta = meta if isinstance(meta, dict) else {}
        return (str(meta.get("origin_platform", "")), str(meta.get("origin_client", "")))

    def _filter_by_origin(self, retrieved: Dict[str, Any],
                          origin_platform: str = None,
                          origin_client: str = None) -> Dict[str, Any]:
        """Hard-filter aggregated retrieval results by origin (v1.2.14).

        Query values that are empty/None mean no filtering. Records with an
        EMPTY origin (legacy pre-v1.2.14 rows) always pass, so existing recall
        is unchanged. A record whose origin is set and differs from the query
        is dropped.
        """
        want_platform = (origin_platform or "").strip().casefold()
        want_client = (origin_client or "").strip().casefold()
        if not want_platform and not want_client:
            return retrieved
        filtered: Dict[str, Any] = {}
        for source, records in retrieved.items():
            if source == "user" or not isinstance(records, list):
                # user memory has no row-level origin; non-list payloads
                # (e.g. task_progress dict) are passed through untouched.
                filtered[source] = records
                continue
            kept = []
            for rec in records:
                rec_platform, rec_client = self._record_origin(rec)
                if want_platform and rec_platform and rec_platform.casefold() != want_platform:
                    continue
                if want_client and rec_client and rec_client.casefold() != want_client:
                    continue
                kept.append(rec)
            filtered[source] = kept
        return filtered

    @staticmethod
    def _merge_knowledge_hits(primary: List[Dict], secondary: List[Dict],
                              limit: int = 10) -> List[Dict]:
        """Merge two knowledge candidate lists, deduplicating whole documents.

        ``primary`` (DB/FTS) wins ties, but its parent key still suppresses a
        duplicate sibling from ``secondary`` (legacy RAM). This prevents both
        double-counting chunks and the old FTS-short-circuits-legacy behavior.
        """
        merged: List[Dict] = []
        seen: set = set()
        for hit in list(primary or []) + list(secondary or []):
            if not isinstance(hit, dict):
                continue
            meta = hit.get("metadata") if isinstance(hit.get("metadata"), dict) else {}
            key = str(meta.get("parent_id") or hit.get("parent_id")
                      or meta.get("id") or hit.get("id") or
                      str(hit.get("content") or "")[:80])
            if key in seen:
                continue
            seen.add(key)
            merged.append(hit)
            if len(merged) >= max(1, int(limit)):
                break
        return merged

    def retrieve_for_task(self, task_context: str, user_id: str,
                         task_id: Optional[str] = None,
                         platform: Optional[str] = None,
                         project: str = "default",
                         session_id: str = "",
                         profile: str = "default",
                         max_results: int = 8,
                         tags: List[str] = None,
                         tags_match_all: bool = False,
                         origin_platform: str = None,
                         origin_client: str = None) -> Dict[str, Any]:
        """Retrieve ranked memory for a task.

        P2.1: ``max_results`` is honored HERE — the diversity selection runs
        with this cap and the returned ``working_memory``/``retrieved_memories``
        already contain at most this many items. Adapters no longer second-
        slice (previously core always capped at 8 and each entrypoint sliced
        differently, so max_results>8 was silently ignored in HTTP and the
        cap semantics differed across the three entrypoints).

        v1.2.14: ``tags`` filter knowledge/experience/research results by tag
        (case-insensitive). ``tags_match_all=False`` (default) matches any
        query tag (OR); ``True`` requires every query tag (AND). Empty/None
        tags mean no tag filtering.

        v1.2.14 provenance: ``origin_platform``/``origin_client`` hard-filter
        the retrieved sources. A query value that is empty/None means no
        filtering; records with an EMPTY origin (legacy rows) always pass, so
        pre-v1.2.14 data keeps its current recall.
        """
        if project == "default":
            logger.warning(
                "retrieve_for_task: project is 'default' — memory is unscoped by "
                "project, so cross-agent contamination may occur. Set project "
                "explicitly (see config default_project).")
        logger.info(f"Retrieving memory for task: {task_context[:50]}...")
        features = self._extract_task_features(task_context)
        retrieved = {}

        retrieval_cfg = self.cfg.get_section("retrieval")
        exp_top_k = retrieval_cfg.get("experience_limit", 5)
        exp_min_rate = retrieval_cfg.get("experience_min_success_rate_initial", 0.7)
        context_limit = retrieval_cfg.get("context_limit", 2)
        research_top_k = retrieval_cfg.get("research_top_k", 5)

        retrieved["user"] = self.user_agent.get(user_id, platform=platform)

        # Always retrieve knowledge and experience (Bug fix: previously gated on rigid keywords)
        # v1.2.14: tags plumbed through to the agent-level filters.
        knowledge_hits = []
        if self._retrieval_engine == "fts" and self._persistence_enabled:
            # v1.3.2 (Phase 0): search_knowledge_fts supports CJK via the trigram
            # index and returns [] for short (<3 char) CJK queries; lexical
            # LIKE remains the fallback below when FTS is unavailable/empty.
            try:
                knowledge_hits = self.db.search_knowledge_fts(
                    task_context, user_id=user_id, project=project,
                    profile=profile, tags=tags, tags_match_all=tags_match_all,
                    limit=5)
            except Exception as exc:
                logger.debug("FTS knowledge search failed, falling back: %s", exc)
                knowledge_hits = []
            if not knowledge_hits:
                try:
                    knowledge_hits = self.db.search_knowledge_like(
                        task_context, user_id=user_id, project=project,
                        profile=profile, tags=tags, tags_match_all=tags_match_all,
                        limit=5)
                except Exception as exc:
                    logger.debug("DB lexical knowledge search failed, falling back: %s", exc)
                    knowledge_hits = []
        legacy_knowledge = self.knowledge_agent.search(
            query=task_context, domain=features.get("research_domain", "general"), user_id=user_id,
            project=project, session_id=session_id, top_k=5,
            profile=profile, tags=tags, tags_match_all=tags_match_all)
        # FTS/BM25 and the legacy lexical scorer have different failure modes
        # (tokenization, stopwords, truncation). Merge both candidate sets and
        # deduplicate by parent instead of letting a non-empty FTS result hide
        # a better-ranked legacy candidate.
        knowledge_hits = self._merge_knowledge_hits(
            knowledge_hits, legacy_knowledge, limit=10)
        # v1.3.2 (Phase 0): near-duplicate candidate suppression v0 before
        # scoring/diversification. Disabled if similarity_threshold >= 1.0.
        try:
            near_cfg = retrieval_cfg.get("near_dup", {}) or {}
            if near_cfg.get("enabled", True) and knowledge_hits:
                from .retrieval.near_dup import collapse_near_duplicates
                knowledge_hits = collapse_near_duplicates(
                    knowledge_hits, query=task_context,
                    similarity_threshold=float(near_cfg.get("similarity_threshold", 0.90)),
                )
        except Exception as exc:
            logger.debug("near-dup collapse skipped: %s", exc)
        retrieved["knowledge"] = knowledge_hits
        legacy_experience = self.experience_agent.find_similar_tasks(
            task_context=task_context, task_type=features["task_type"],
            user_id=user_id, project=project, session_id=session_id,
            min_success_rate=exp_min_rate, limit=exp_top_k,
            profile=profile, tags=tags, tags_match_all=tags_match_all)
        experience_hits = legacy_experience
        if self._retrieval_engine == "fts" and self._persistence_enabled:
            try:
                db_exp = self.db.search_experience_fts(
                    task_context, user_id=user_id, project=project,
                    profile=profile, tags=tags, tags_match_all=tags_match_all,
                    limit=exp_top_k) if hasattr(self.db, "search_experience_fts") else []
                if db_exp:
                    if session_id:
                        db_exp = [r for r in db_exp if r.get("session_id") == session_id]
                    if exp_min_rate > 0.5:
                        db_exp = [r for r in db_exp if r.get("success")]
                    merged_exp = []
                    seen_exp = set()
                    for r in list(db_exp) + list(legacy_experience or []):
                        rid = r.get("id") or (r.get("metadata") or {}).get("id") or ""
                        if rid and rid in seen_exp:
                            continue
                        if rid:
                            seen_exp.add(rid)
                        merged_exp.append(r)
                        if len(merged_exp) >= max(1, int(exp_top_k)):
                            break
                    experience_hits = merged_exp
            except Exception as exc:
                logger.debug("FTS experience search failed, falling back: %s", exc)
        retrieved["experience"] = experience_hits
        if features["has_history"]:
            if task_id:
                composite_id = stable_memory_key(user_id, task_id)
                tp = self.task_agent.get_task_progress(composite_id)
                # L-1 fix: carry task_id/user_id so the freshness updater can
                # refresh task_memory.last_access_at (get_task_progress alone
                # does not expose them, so the row never refreshed).
                if tp:
                    tp["task_id"] = task_id
                    tp["user_id"] = user_id
                retrieved["task_progress"] = tp
            else:
                legacy_tasks = self.task_agent.get_recent_tasks(
                    user_id=user_id, task_type=features["task_type"],
                    project=project, limit=5,
                    profile=profile)
                task_hits = legacy_tasks
                if self._retrieval_engine == "fts" and self._persistence_enabled:
                    try:
                        db_tasks = self.db.search_task_fts(
                            task_context, user_id=user_id, project=project,
                            profile=profile, tags=tags, tags_match_all=tags_match_all,
                            limit=5) if hasattr(self.db, "search_task_fts") else []
                        if db_tasks:
                            merged_tasks = []
                            seen_t = set()
                            for r in list(db_tasks) + list(legacy_tasks or []):
                                # Both DB FTS and legacy report the original
                                # task_id; the DB row's stable `id` differs
                                # from the legacy key and used to duplicate.
                                rid = (r.get("task_id") or r.get("id")
                                       or r.get("title") or "")
                                if rid and rid in seen_t:
                                    continue
                                if rid:
                                    seen_t.add(rid)
                                merged_tasks.append(r)
                                if len(merged_tasks) >= 5:
                                    break
                            task_hits = merged_tasks
                    except Exception as exc:
                        logger.debug("FTS task search failed, falling back: %s", exc)
                retrieved["task_history"] = task_hits
        if features.get("requires_research"):
            legacy_research = self.research_agent.search_papers(
                query=task_context, domain=features.get("research_domain"),
                user_id=user_id, project=project, top_k=research_top_k,
                profile=profile, tags=tags, tags_match_all=tags_match_all)
            research_hits = legacy_research
            if self._retrieval_engine == "fts" and self._persistence_enabled:
                try:
                    db_research = self.db.search_research_fts(
                        task_context, user_id=user_id, project=project,
                        profile=profile, tags=tags, tags_match_all=tags_match_all,
                        limit=research_top_k) if hasattr(self.db, "search_research_fts") else []
                    if db_research:
                        rdom = features.get("research_domain")
                        if rdom and rdom != "general":
                            db_research = [r for r in db_research if r.get("domain") == rdom]
                        merged_research = []
                        seen_r = set()
                        for r in list(db_research) + list(legacy_research or []):
                            rid = r.get("id") or r.get("title") or ""
                            if rid and rid in seen_r:
                                continue
                            if rid:
                                seen_r.add(rid)
                            merged_research.append(r)
                            if len(merged_research) >= max(1, int(research_top_k)):
                                break
                        research_hits = merged_research
                except Exception as exc:
                    logger.debug("FTS research search failed, falling back: %s", exc)
            retrieved["research"] = research_hits

        if features.get("requires_research"):
            legacy_notes = self.research_agent.search_notes(
                query=task_context, user_id=user_id, project=project,
                top_k=research_top_k, profile=profile, tags=tags,
                tags_match_all=tags_match_all)
            notes_hits = legacy_notes
            if self._retrieval_engine == "fts" and self._persistence_enabled:
                try:
                    db_notes = self.db.search_notes_fts(
                        task_context, user_id=user_id, project=project,
                        profile=profile, tags=tags, tags_match_all=tags_match_all,
                        limit=research_top_k) if hasattr(self.db, "search_notes_fts") else []
                    if db_notes:
                        merged_notes = []
                        seen_n = set()
                        for r in list(db_notes) + list(legacy_notes or []):
                            rid = r.get("id") or r.get("topic") or ""
                            if rid and rid in seen_n:
                                continue
                            if rid:
                                seen_n.add(rid)
                            merged_notes.append(r)
                            if len(merged_notes) >= max(1, int(research_top_k)):
                                break
                        notes_hits = merged_notes
                except Exception as exc:
                    logger.debug("FTS notes search failed, falling back: %s", exc)
            if notes_hits:
                retrieved["notes"] = notes_hits

        if self._persistence_enabled:
            recent_contexts = self.db.search_context(user_id, platform=platform, limit=context_limit, profile=profile)
            if project != "default" and recent_contexts:
                recent_contexts = [c for c in recent_contexts if c.get("project", "default") == project]
            if recent_contexts:
                retrieved["context"] = recent_contexts

        # v1.2.14 provenance: hard origin filter over the aggregated sources
        # (query value empty → no filtering; record origin empty → pass).
        if origin_platform or origin_client:
            retrieved = self._filter_by_origin(retrieved, origin_platform, origin_client)

        # Load per-user RL weights for isolated scoring. P1-4: capture the
        # RETURNED snapshot and score against exactly what was loaded — the
        # load-then-read-later pattern left a window where another thread's
        # load landed in between.
        scoring_weights = None
        if self._persistence_enabled:
            user_weights = self.db.load_rl_weights(user_id, profile=profile)
            scoring_weights = self.rl_optimizer.load_weights_for_user(user_weights, user_id=user_id)

        scored = self._compute_importance(retrieved, task_context, user_id, platform, features,
                                          weights=scoring_weights)
        # P0-2: Group-by-domain sampling — ensure knowledge diversity in top-8
        ranked = sorted(scored, key=lambda x: x.importance, reverse=True)
        top_memories = self._diversify_top_k(ranked, top_k=max(1, int(max_results)))
        confidence = (sum(m.importance for m in top_memories)
                      / max(len(top_memories), 1))

        # Update last_access_at for retrieved records so freshness reflects true access time
        if self._persistence_enabled:
            self._update_last_access_for_retrieved(retrieved, user_id)

        # P1-4: behavior_hints — expose RL state and user preferences as structured hints
        user_prefs = retrieved.get("user", {})
        prefs = user_prefs.get("preferences", {}) if isinstance(user_prefs, dict) else {}
        cw = self.rl_optimizer.get_current_weights()
        behavior_hints = {
            "preferred_response_style": prefs.get("response_style", ""),
            "preferred_code_style": prefs.get("code_style", ""),
            "content_language": prefs.get("language", ""),
            "preferred_depth": prefs.get("depth", ""),
            "preferred_tone": prefs.get("tone", ""),
            "success_rate_estimate": round(self._estimate_success_rate(user_id=user_id), 3),
            "rl_state": {
                "relevance_weight": round(cw.get("relevance", 0.5), 3),
                "recency_weight": round(cw.get("recency", 0.5), 3),
                "frequency_weight": round(cw.get("frequency", 0.5), 3),
                "explicit_feedback_weight": round(cw.get("explicit_feedback", 0.5), 3),
                "trust_weight": round(cw.get("trust_score", 0.5), 3),
            },
            "rl_weights": {k: round(v, 3) for k, v in cw.items()},
            "hot_domains": self._get_hot_domains(threshold=3),
        }

        self._update_memory_states(user_id)

        # Recuris absorption #2 (structured trace): persist what was retrieved
        # and what the task state was, so the reflection layer can ATTRIBUTE a
        # failure to a memory component instead of only summarizing (Recuris:
        # localization 13.0% without trace vs 64.8% with). Best-effort — a
        # trace failure never breaks retrieval.
        try:
            self._persist_retrieval_trace(
                task_context=task_context, user_id=user_id,
                task_id=task_id, platform=platform, project=project,
                profile=profile, session_id=session_id,
                retrieved=retrieved, top_memories=top_memories)
        except Exception as e:
            logger.debug("retrieval trace persist failed: %s", e)

        evidence = compute_evidence(
            task_context, top_memories, confidence=float(confidence),
            threshold=self._evidence_threshold)
        return {
            "working_memory": top_memories,
            "behavior_hints": behavior_hints,
            "raw_memory_sources": retrieved,
            "task_features": features,
            "feedback_request": True,
            "retrieved_memories": top_memories,
            "confidence_score": float(confidence),
            "evidence": evidence,
            "user": retrieved.get("user", {}),
        }


    def memory_briefing(self, user_id: str, profile: str = "default",
                        project: str = None,
                        max_items: int = 8) -> List[Dict[str, str]]:
        """Compact "what I know about this user/project" list for session start.

        Used by client hooks (Claude Code SessionStart / OpenCode briefing) to
        seed a new session with durable context without a user query. Returns
        plain ``{"source", "content"}`` items; formatting lives in
        ``core.context_block``.
        """
        items: List[Dict[str, str]] = []
        try:
            u = self.user_agent.get(user_id, profile=profile)
            prefs = u.get("preferences", {}) if isinstance(u, dict) else {}
            if isinstance(prefs, dict):
                flat = {k: v for k, v in prefs.items()
                        if isinstance(v, (str, int, float, bool))}
                if flat:
                    items.append({
                        "source": "user",
                        "content": "Preferences: " + "; ".join(
                            f"{k}={v}" for k, v in list(flat.items())[:8]),
                    })
            habits = u.get("habits", {}) if isinstance(u, dict) else {}
            if isinstance(habits, dict):
                # Only scalars: a nested dict would otherwise leak as Python
                # repr into the prompt.
                habits = {k: v for k, v in habits.items()
                          if isinstance(v, (str, int, float, bool))}
            if habits:
                items.append({
                    "source": "user",
                    "content": "Habits: " + "; ".join(
                        f"{k}={v}" for k, v in list(habits.items())[:6]),
                })
        except Exception:
            logger.debug("memory_briefing: user lookup failed", exc_info=True)

        try:
            entries = []
            if self._persistence_enabled:
                try:
                    entries = self.db.load_knowledge_parents(
                        user_id=user_id, project=project or None,
                        profile=profile, limit=5)
                except Exception:
                    logger.debug("memory_briefing: DB parent lookup failed", exc_info=True)
            if not entries:
                kwargs = {"user_id": user_id, "profile": profile}
                if project:
                    kwargs["project"] = project
                raw_entries = self.knowledge_agent.search_all(**kwargs)
                # Collapse chunks to their parent. Prefer chunk 0 when present;
                # otherwise keep the first candidate. Without this, one long
                # document can occupy every briefing slot with fragments.
                by_parent: Dict[str, Dict[str, Any]] = {}
                for entry in raw_entries:
                    meta = entry.get("metadata") or {}
                    parent = str(meta.get("parent_id") or entry.get("id") or "")
                    if not parent:
                        continue
                    current = by_parent.get(parent)
                    if current is None:
                        by_parent[parent] = entry
                        continue
                    cur_meta = current.get("metadata") or {}
                    if (meta.get("chunk_index") == 0
                            and cur_meta.get("chunk_index") != 0):
                        by_parent[parent] = entry
                entries = list(by_parent.values())

            def _rank(entry: Dict[str, Any]):
                meta = entry.get("metadata") or {}
                cog = str(meta.get("cognitive_pos") or "")
                raw_trust = meta.get("trust_score")
                try:
                    # trust_score 0.0 is a real (low) value, not "missing".
                    trust = 0.5 if raw_trust is None else float(raw_trust)
                except (TypeError, ValueError):
                    trust = 0.5
                return (0 if cog == "nok" else 1, -trust)

            for entry in sorted(entries, key=_rank)[:5]:
                content = (entry.get("content") or "").strip()
                if content:
                    items.append({"source": "knowledge", "content": content})
        except Exception:
            logger.debug("memory_briefing: knowledge lookup failed", exc_info=True)

        try:
            exp_kwargs = {"task_context": "", "task_type": "", "user_id": user_id,
                          "profile": profile, "min_success_rate": 0.0, "limit": 30}
            if project:
                exp_kwargs["project"] = project
            exps = self.experience_agent.find_similar_tasks(**exp_kwargs)
            exps = sorted(
                exps,
                key=lambda e: (-(e.get("frequency") or 1),
                               str(e.get("created_at") or "")),
            )
            for exp in exps[:3]:
                summary = (exp.get("summary") or "").strip()
                if summary:
                    # Failed experiences are useful, but must not be presented
                    # as established practice.
                    if exp.get("success") is False:
                        summary = "[failed] " + summary
                    items.append({"source": "experience", "content": summary})
        except Exception:
            logger.debug("memory_briefing: experience lookup failed", exc_info=True)

        try:
            return items[:max(1, int(max_items))]
        except (TypeError, ValueError):
            return items[:8]

    def _build_retrieval_trace(self, task_context: str, retrieved: Dict[str, Any],
                               top_memories: List) -> Dict[str, Any]:
        """Build the structured trace record (Recuris absorption #2, trace-v1).

        retrieved[] reuses the aggregated `retrieved` dict — no extra scan.
        """
        hits = []
        for m in top_memories:
            hits.append({
                "id": getattr(m, "metadata", {}).get("id", "") if isinstance(getattr(m, "metadata", None), dict) else "",
                "source": m.source,
                "importance": round(m.importance, 3),
            })
        per_source_counts = {src: len(mems) for src, mems in retrieved.items()
                             if isinstance(mems, list)}
        return {
            "schema": "trace-v1",
            "query": (task_context or "")[:200],
            "retrieved": hits,
            "retrieved_counts_by_source": per_source_counts,
            "top_n": len(top_memories),
            "captured_at": datetime.now(timezone.utc).isoformat(),
        }

    def _persist_retrieval_trace(self, task_context: str, user_id: str,
                                 task_id: Optional[str], platform: Optional[str],
                                 project: str, profile: str, session_id: str,
                                 retrieved: Dict[str, Any], top_memories: List):
        """Persist the retrieval trace as a dedicated, session-scoped row.

        Recuris absorption #2: the trace is structured evidence for the
        reflection layer, stored in its own context_memory row
        (messages=[]) whose key is ``<session|task>:trace`` — it can never
        collide with the per-turn conversation row written by store().

        v1.2.20: prefer session_id so the trace is ONE row per session
        (updated in place, bounded); the old task-id-first order created a
        new row per turn. search_context() excludes empty-message rows, so a
        trace row never consumes the context recall budget. Skips silently
        when persistence is off.
        """
        if not self._persistence_enabled:
            return
        trace = self._build_retrieval_trace(task_context, retrieved, top_memories)
        trace_scope = f"{session_id or task_id or 'session'}:trace"
        ctx_key = stable_memory_key(user_id, trace_scope)
        row = self.db._conn.execute(
            "SELECT 1 FROM context_memory WHERE session_id=?", (ctx_key,)).fetchone()
        if row:
            self.db.save_context_trace(ctx_key, trace)
        else:
            # No context row yet for this session — create one carrying the trace.
            self.db.save_context(
                session_id=ctx_key, user_id=user_id, messages=[],
                platform=platform or "default", project=project,
                profile=profile, trace=json.dumps(trace, ensure_ascii=False))

    @staticmethod
    def _score_base(terms, boosts=()) -> float:
        """P2.4: unified base score for RL-driven sources. See core.scoring.score_base."""
        return _scoring.score_base(terms, boosts)

    def _compute_importance(self, retrieved: Dict[str, Any], query: str,
                            user_id: str, platform: Optional[str] = None,
                            features: Dict[str, Any] = None,
                            weights: Optional[Dict[str, float]] = None) -> List[MemoryRecord]:
        research_domain = (features or {}).get("research_domain", "general")

        scored = []
        # P1-4: use the explicitly passed weights snapshot (what this retrieve
        # actually loaded) when available; fall back to a locked read otherwise.
        weights = weights or self.rl_optimizer.get_current_weights()

        # v1.2.14: cross-origin soft penalty. A record whose origin differs
        # from the querying transport is down-weighted (config
        # retrieval.origin_cross_soft_penalty, default 0.5; the
        # origin_cross_soft_enabled switch can turn the whole rule off).
        # Records with no origin (legacy rows) are never penalized.
        soft_enabled = self.cfg.get("retrieval", "origin_cross_soft_enabled", default=True)
        soft_penalty = self.cfg.get("retrieval", "origin_cross_soft_penalty", default=0.5)
        want_platform = (platform or "").strip().casefold()

        def _soft_factor(meta: Any) -> float:
            if not soft_enabled or not want_platform:
                return 1.0
            if isinstance(meta, dict):
                # P1-4 fix (v1.2.14 review): read the origin the record
                # actually carries. Context rows keep their transport in the
                # legacy `platform` column; treat the migration-era 'default'
                # placeholder as empty so legacy rows are never penalized.
                rec_platform = str(
                    meta.get("origin_platform") or meta.get("platform") or ""
                ).strip().casefold()
                if rec_platform == "default":
                    rec_platform = ""
            else:
                rec_platform = ""
            if not rec_platform or rec_platform == want_platform:
                return 1.0
            try:
                return float(soft_penalty)
            except (TypeError, ValueError):
                return 0.5

        for source, memories in retrieved.items():
            if source == "user":
                user_mem = memories
                f = self._freshness(user_mem)
                score = self._SCORE_USER_BASE * f
                if user_mem.get("preferences", {}).get("response_style") == "concise":
                    score += self._SCORE_USER_PREF_BOOST * weights["explicit_feedback"]
                score = min(1.0, score)
                if f < self._FRESHNESS_ARCHIVE_THRESHOLD:
                    continue
                scored.append(MemoryRecord(
                    source=source,
                    content=f"User preferences: {json.dumps(user_mem.get('preferences', {}), ensure_ascii=False)}",
                    importance=round(score, 3), metadata=user_mem,
                    trust_score=0.6,
                ))
                habits = user_mem.get("habits", {})
                if habits:
                    scored.append(MemoryRecord(
                        source=source,
                        content=f"User habits: {json.dumps(habits, ensure_ascii=False)}",
                        importance=round(score * self._SCORE_USER_HABITS_MULT, 3), metadata=habits,
                        trust_score=0.5,
                    ))

            elif source == "knowledge":
                for mem in memories:
                    relevance = mem["relevance"]
                    freshness = self._freshness(mem)  # unified Ebbinghaus freshness (safe tz handling)
                    if freshness < self._FRESHNESS_ARCHIVE_THRESHOLD:
                        continue
                    trust = mem["metadata"].get("trust_score", 0.5)
                    mem_domain = mem["metadata"].get("domain") or mem["metadata"].get("category", "")
                    # P2.4: domain boost is multiplicative (+10%) instead of an
                    # unweighted additive constant inside the weighted sum.
                    boosts = []
                    if research_domain != "general" and mem_domain == research_domain:
                        boosts.append(1.0 + self._SCORE_DOMAIN_BOOST)
                    # P2.4: freshness is the SINGLE recency lever (the final
                    # multiply). The old form had freshness inside the weighted
                    # sum AND as the final multiplier — quadratic decay that
                    # aged knowledge twice as fast as the half-life documents.
                    base = self._score_base([
                        (relevance, weights["relevance"]),
                        (trust, weights["trust_score"]),
                    ], boosts)
                    # v1.2.14: cross-origin soft penalty (metadata carries
                    # origin_platform for post-v1.2.14 entries).
                    score = base * freshness * _soft_factor(mem.get("metadata"))
                    scored.append(MemoryRecord(source=source, content=mem["content"], importance=round(score, 3), metadata=mem, relevance=relevance, trust_score=trust))

            elif source == "experience":
                for mem in memories:
                    freshness = self._freshness(mem)
                    if freshness < self._FRESHNESS_ARCHIVE_THRESHOLD:
                        continue
                    # P4: unify experience relevance (use find_similar_tasks'
                    # relevance instead of the constant _SCORE_EXPERIENCE_BASE,
                    # which ignored it) and normalize raw frequency via log1p so
                    # a hot task can't dominate the score unboundedly.
                    exp_rel = mem.get("relevance", self._SCORE_EXPERIENCE_BASE)
                    freq_cap = self.cfg.get("retrieval", "experience_freq_max", self._SCORE_EXPERIENCE_FREQ_MAX)
                    # Audit (R5): clamp to [0,1] so the "cap" really caps. The
                    # previous form only re-scaled by log1p(cap) without clamping,
                    # so frequency > cap produced freq_n > 1.0 (e.g. freq=100 →
                    # ~1.52) and the hot task dominated the score far beyond the
                    # documented "freq 20 ↦ 1.0" saturation.
                    freq_n = min(1.0, math.log1p(mem.get("frequency", 0)) / max(1.0, math.log1p(freq_cap)))
                    task_status = mem.get("metadata", {}).get("task_status", "")
                    trust = mem.get("metadata", {}).get("trust_score", 0.5) if isinstance(mem.get("metadata"), dict) else 0.5
                    # P2.4: the constant recency_multiplier term is gone — it was
                    # a fixed 0.5 with no relation to time, so RL's recency dim
                    # had zero discriminating effect on experience. Freshness
                    # (the final multiply) is now the recency lever, matching
                    # knowledge/research. trust joins the weighted sum so RL's
                    # trust_score dim drives experience ranking too.
                    boosts = []
                    if task_status == "failed":
                        boosts.append(self._SCORE_FAILED_MULT)
                    elif task_status == "completed":
                        boosts.append(self._SCORE_COMPLETED_MULT)
                    base = self._score_base([
                        (exp_rel, weights["relevance"]),
                        (freq_n, weights["frequency"]),
                        (trust, weights["trust_score"]),
                    ], boosts)
                    # v1.2.14: cross-origin soft penalty (metadata carries
                    # origin_platform for post-v1.2.14 entries).
                    score = base * freshness * _soft_factor(mem.get("metadata"))
                    scored.append(MemoryRecord(source=source, content=mem["summary"], importance=round(score, 3), metadata=mem,
                                               relevance=mem.get("relevance", 0.5), trust_score=trust))

            elif source == "task_progress":
                scored.append(MemoryRecord(
                    source=source,
                    content=f"Task progress: {json.dumps(memories, ensure_ascii=False)}",
                    importance=self._SCORE_TASK_PROGRESS, metadata=memories,
                    relevance=0.7, trust_score=0.6,
                ))

            elif source == "task_history":
                for mem in memories:
                    freshness = self._freshness(mem)
                    if freshness < self._FRESHNESS_ARCHIVE_THRESHOLD:
                        continue
                    scored.append(MemoryRecord(
                        source=source,
                        content=f"Previous task: {mem['title']} ({mem['status']})",
                        importance=self._SCORE_TASK_HISTORY * (0.5 + 0.5 * freshness), metadata=mem,
                        relevance=0.4, trust_score=0.5,
                    ))

            elif source == "research":
                for mem in memories:
                    freshness = self._freshness(mem)
                    if freshness < self._FRESHNESS_ARCHIVE_THRESHOLD:
                        continue
                    mem_paper_domain = mem.get("domain", "")
                    # P2.4: research aligned with the unified form — weighted
                    # signals normalized, domain boost multiplicative, freshness
                    # as the single recency lever.
                    boosts = []
                    if research_domain != "general" and mem_paper_domain == research_domain:
                        boosts.append(1.0 + self._SCORE_RESEARCH_DOMAIN_BOOST)
                    base = self._score_base([
                        (mem.get("relevance", 0.5), weights["relevance"]),
                        (mem.get("importance_score", 0.5), self._SCORE_RESEARCH_IMPORTANCE_WEIGHT),
                    ], boosts)
                    score = base * freshness
                    key_points_str = "; ".join(mem.get("key_points", [])[:3])
                    scored.append(MemoryRecord(
                        source=source,
                        content=f"[{mem.get('domain','general')}] {mem['title']}: {key_points_str}",
                        importance=round(score, 3), metadata=mem,
                        relevance=mem.get("relevance", 0.5), trust_score=0.6,
                    ))

            elif source == "notes":
                for mem in memories:
                    freshness = self._freshness(mem)
                    if freshness < self._FRESHNESS_ARCHIVE_THRESHOLD:
                        continue
                    relevance = float(mem.get("relevance", 0.5) or 0.5)
                    base = self._score_base([
                        (relevance, weights["relevance"]),
                        (0.6, weights["trust_score"]),
                    ], boosts=[])
                    score = base * freshness
                    topic = mem.get("topic") or ""
                    content = mem.get("content") or ""
                    scored.append(MemoryRecord(
                        source="notes",
                        content=f"[note] {topic}: {content}"[:500],
                        importance=round(score, 3), metadata=mem,
                        relevance=relevance, trust_score=0.6,
                    ))

            elif source == "context":
                for ctx in memories:
                    freshness = self._freshness(ctx)
                    if freshness < self._FRESHNESS_ARCHIVE_THRESHOLD:
                        continue
                    messages = ctx.get("messages", [])
                    if not messages:
                        continue
                    ctx_platform = ctx.get("platform", "")
                    # P1-4 fix (v1.2.14 review): the legacy cross-platform
                    # multiplier is replaced by the unified _soft_factor, so
                    # context rows follow the same configurable cross-origin
                    # penalty (origin_cross_soft_enabled/penalty) as
                    # knowledge/experience instead of a hardcoded 0.5.
                    soft = _soft_factor(ctx)
                    scored.append(MemoryRecord(
                        source="context",
                        content=json.dumps(messages, ensure_ascii=False),
                        importance=round(self._SCORE_CONTEXT_BASE * soft * (0.5 + 0.5 * freshness), 3),
                        metadata={
                            "session_id": ctx.get("session_id", ""),
                            "platform": ctx_platform,
                            "messages": messages,
                            "token_count": ctx.get("token_count", 0),
                            # P1-4 fix (v1.2.14 review): carry the origin so
                            # _soft_factor penalizes cross-origin context rows
                            # consistently with knowledge/experience. The
                            # legacy 'default' placeholder reads as empty.
                            "origin_platform": (ctx_platform if ctx_platform != "default" else ""),
                            "origin_client": ctx.get("origin_client", ""),
                        },
                        relevance=0.3, trust_score=0.4,
                    ))

        # F4 (v1.2.15 audit): GSPO aggregation overwrites the five-factor RL
        # scores with one geometric mean per cluster, so it must be opt-in —
        # on by default it silently erased the RL weight learning results at
        # the tail of every ranked list.
        if self.cfg.get_section("rl").get("gspo", {}).get("enabled", False):
            scored = self._gspo_cluster(scored)
        return scored

    def _gspo_cluster(self, scored: List[MemoryRecord]) -> List[MemoryRecord]:
        """GSPO cluster aggregation. See core.scoring.gspo_cluster."""
        return _scoring.gspo_cluster(scored)

    def _diversify_top_k(self, ranked: List[MemoryRecord], top_k: int = 8) -> List[MemoryRecord]:
        """Diversify top-K by domain grouping. See core.scoring.diversify_top_k."""
        return _scoring.diversify_top_k(ranked, top_k)

    @staticmethod
    def _parse_db_ts(value) -> Optional[datetime]:
        """Parse a DB timestamp value. See core.scoring.parse_db_ts."""
        return _scoring.parse_db_ts(value)

    def _freshness(self, record: Dict[str, Any]) -> float:
        """Compute Ebbinghaus freshness. See core.scoring.freshness."""
        return _scoring.freshness(record, self.cfg, self._DECAY_HALF_LIFE)

    def _update_memory_states(self, user_id: str = ""):
        """Scan recent memories and update states. See core.lifecycle.MemoryLifecycle."""
        return self.lifecycle.update_memory_states(user_id)

    def _migrate_cognitive_pos(self, knowledge_id: str, freshness: float):
        """Migrate a knowledge entry's cognitive_pos. See core.lifecycle.MemoryLifecycle."""
        return self.lifecycle.migrate_cognitive_pos(knowledge_id, freshness)

    def store_reflection_knowledge(self, user_id: str, items: List[str],
                                   project: str = None, profile: str = None,
                                   platform: str = None):
        """Persist reflection-derived knowledge with the same scope/chunking path.

        Reflection is not a special storage universe: it must respect the
        project/profile it belongs to and use the same chunk/parent/FTS path as
        regular knowledge. Old callers without scope fall back to the pending
        reflection scope or the real default project/profile.
        """
        if not self._persistence_enabled or not self.db or not items:
            return
        project = (project or getattr(self, "_pending_reflection_project", "")
                   or "default")
        profile = (profile or getattr(self, "_pending_reflection_profile", "")
                   or "default")
        platform = platform or getattr(self, "_pending_reflection_platform", "") or "reflection"
        now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        chunk_size = max(1, min(self._chunk_chars, self._max_content_chars))
        try:
            with self.db.transaction():
                for item in items:
                    if not isinstance(item, str) or not item.strip():
                        continue
                    raw = item.strip()
                    parent_id = "k:" + str(int(hashlib.md5(
                        (f"{user_id}\x00{project}\x00{profile}\x00{raw}"
                         ).encode("utf-8")).hexdigest(), 16) % (2**63 - 1))
                    chunks = chunk_text(raw, max_len=chunk_size) or [raw]
                    for ci, chunk in enumerate(chunks):
                        cid = parent_id if ci == 0 else f"{parent_id}:c{ci}"
                        metadata = {
                            "source": "reflection",
                            "user_id": user_id,
                            "domain": "insight",
                            "project": project,
                            "profile": profile,
                            "parent_id": parent_id,
                            "chunk_index": ci,
                            "chunk_total": len(chunks),
                            "epistemic_mode": self._resolve_epistemic("reflection"),
                            "cognitive_pos": "nok",
                            "created_at": now_str,
                            "last_updated": now_str,
                        }
                        self.db.save_knowledge(
                            knowledge_id=cid, domain="insight", content=chunk,
                            metadata=metadata, user_id=user_id,
                            project=project, profile=profile,
                            tags=["reflection"], language="",
                            origin_platform=platform,
                            origin_client="reflection",
                            parent_id=parent_id, chunk_index=ci,
                            chunk_total=len(chunks))
                        self.knowledge_agent.add_document(
                            chunk, dict(metadata), entry_id=cid)
            self._invalidate_core_term_cache()
        except Exception:
            logger.exception("store_reflection_knowledge failed")

    def _update_last_access_for_retrieved(self, retrieved: Dict[str, Any], user_id: str):
        """Update last_access_at timestamps for records that were just retrieved."""
        if not self._persistence_enabled or not self.db._conn:
            return
        now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")  # match DB datetime('now') format
        for source, records in retrieved.items():
            if source == "user":
                continue  # user memory has no row-level last_access_at
            if source == "task_progress":
                # L-1 fix: task_progress is a single dict (not a list)
                if isinstance(records, dict) and records:
                    records = [records]
                else:
                    continue
            if not isinstance(records, list):
                continue
            for rec in records:
                rec_id = rec.get("id") or rec.get("session_id") or rec.get("task_id") or ""
                if not rec_id:
                    continue
                table_map = {
                    "knowledge": "knowledge_memory",
                    "experience": "experience_memory",
                    "task_progress": "task_memory",
                    "task_history": "task_memory",
                    "context": "context_memory",
                    "research": "research_papers",
                    "notes": "research_notes",
                }
                table = table_map.get(source)
                if not table:
                    continue
                id_col = "id"
                if source == "context":
                    id_col = "session_id"
                elif source in ("task_history", "task_progress") and rec.get("task_id"):
                    # task_memory rows are keyed by stable_memory_key (B5/B6),
                    # so reconstruct that key — the old "user:task" join would
                    # no longer match the hashed id and the update was silently
                    # swallowed by the except below.
                    rec_id = stable_memory_key(
                        rec.get("user_id") or user_id, rec.get("task_id"))
                try:
                    with self.db._lock:
                        # v1.2.19 audit (P2-C): count a retrieval as an observed
                        # hit for the knowledge fingerprint gate. Previously
                        # access_count only grew on re-insert (@ dedup), never on
                        # retrieval, so _entry_hit_scores / verify_improvement
                        # observed ~0 coverage and the admission/fingerprint gate
                        # could never fire. A successful retrieval is the
                        # "was this memory actually used" signal — increment it
                        # (knowledge only; other tables have no such counter).
                        if source == "knowledge":
                            self.db._conn.execute(
                                "UPDATE knowledge_memory SET last_access_at=?, "
                                "access_count = access_count + 1 WHERE id=?",
                                (now, rec_id),
                            )
                        else:
                            self.db._conn.execute(
                                f"UPDATE {table} SET last_access_at=? WHERE {id_col}=?",
                                (now, rec_id),
                            )
                    # L-4 fix: keep the in-RAM ResearchPaper model in sync with the
                    # DB so paper freshness decays on subsequent searches (the RAM
                    # dict is the actual data source for search_papers).
                    if source == "research" and rec_id in self.research_agent.papers:
                        self.research_agent.papers[rec_id].last_access_at = now
                    # P1-6 (v1.2.16 audit): refresh the in-RAM freshness source for
                    # the OTHER sources too. knowledge_agent.search() and
                    # experience_agent.find_similar_tasks() both read
                    # entry.last_access_at from their in-memory models, and the
                    # state-machine (DB) independently archives/stales rows by
                    # last_access_at — if the RAM copy never advances, _freshness()
                    # keeps scoring archived memory at ~1.0 and it is never
                    # filtered out of retrieval. Update knowledge (str) and
                    # experience (datetime) alongside the DB write; task/context
                    # rows are ephemeral and unaffected by the gap.
                    if source == "knowledge":
                        entry = self.knowledge_agent.store.get(rec_id)
                        if entry is not None:
                            entry.last_access_at = now
                            # P2-C: keep the in-RAM access_count in sync with the
                            # DB bump above — _entry_hit_scores() reads it from
                            # the in-memory entry, and without this the paired
                            # gate would still see ~0 coverage after restart
                            # syncs the counters.
                            meta = entry.metadata if isinstance(entry.metadata, dict) else {}
                            meta["access_count"] = int(meta.get("access_count", 0)) + 1
                    elif source == "experience":
                        entry = self.experience_agent.store.get(rec_id)
                        if entry is not None:
                            # ExperienceEntry.last_access_at is Optional[datetime]
                            entry.last_access_at = datetime.now(timezone.utc)
                except Exception:
                    pass
        try:
            with self.db._lock:
                self.db._conn.commit()
        except Exception:
            pass

    def search_transcripts(self, query: str, user_id: str = None,
                           project: str = None, limit: int = 5,
                           profile: str = None):
        if not self._persistence_enabled:
            return []
        return self.db.search_transcripts(query, user_id, project, limit, profile)

    def list_sessions(self, user_id: str, project: str = None,
                      profile: str = None, limit: int = 20,
                      offset: int = 0):
        if not self._persistence_enabled or not user_id:
            return []
        return self.db.list_sessions(
            user_id, project=project, profile=profile,
            limit=limit, offset=offset)

    def read_session(self, session_id: str, user_id: str,
                     project: str = None, profile: str = None,
                     offset: int = 0, limit: int = 100,
                     max_chars_per_message: int = 2000,
                     max_total_chars: int = 16000):
        if not self._persistence_enabled or not session_id or not user_id:
            return None
        return self.db.read_session(
            session_id, user_id, project=project, profile=profile,
            offset=offset, limit=limit,
            max_chars_per_message=max_chars_per_message,
            max_total_chars=max_total_chars)

    def search_sessions(self, query: str, user_id: str, project: str = None,
                        profile: str = None, limit: int = 10,
                        offset: int = 0):
        if not self._persistence_enabled or not query or not user_id:
            return []
        return self.db.search_sessions(
            query, user_id, project=project, profile=profile,
            limit=limit, offset=offset)

    @staticmethod
    def _resolve_epistemic(source: str) -> str:
        """Resolve the epistemic mode (Moltspeak sav-verbs) for a new knowledge entry.

        Returns one of: 'user_provided' | 'reasoned' | 'fuzzy' | 'referenced' | 'unknown'.
        Zero LLM cost — purely heuristic based on source type at write time.

        W-1: dropped the unused `content` parameter; callers now pass the real
        source so different provenance isn't collapsed to a hardcoded 'assistant'.
        """
        if source == "user_direct":
            return "user_provided"
        if source == "reflection":
            return "reasoned"
        if source == "assistant":
            return "fuzzy"
        if source == "external_import":
            return "referenced"
        return "unknown"

    def store(self, user_id: str, task_id: str, context: List[Dict],
              task_status: str, success: bool = False, experience_summary: str = None,
              platform: str = None, title: str = None,
              project: str = "default", session_id: str = "",
              profile: str = "default", correction: bool = False,
              tags: List[str] = None, origin_client: str = None,
              turn: int = 0, extract_knowledge: bool = True,
              author: Dict[str, Any] = None,
              identity_extra: Dict[str, Any] = None,
              generate_experience: bool = True,
              infer_preferences: bool = True) -> bool:
        """
        Store a task interaction and update all memory layers.

        v1.2.14: ``tags`` are caller-supplied and take priority; auto-extracted
        topic tags (``_extract_task_tags`` from topic_keywords) fill the rest.
        The merged list (case-preserving, casefold-deduped, capped at 12) is
        written to task/knowledge/experience memory and drives tag-filtered
        retrieval via ``retrieve_for_task(tags=...)``.

        v1.2.14 provenance: ``platform`` carries the transport (mcp/http/
        hermes/cli) and ``origin_client`` the producing client (claude-code/
        opencode/...). Both are written to the origin_* columns and drive
        origin-filtered retrieval.
        """
        from .provenance import normalize_origin_client
        origin_platform = platform or ""
        # P1-1 fix (v1.2.14 review): the client column records ONLY the
        # producing client. The old platform fallback polluted it — HTTP rows
        # got client='http', Hermes rows client='hermes' via the fallback — so
        # an origin_client filter could never find them and transport/client
        # semantics blurred. Hermes passes origin_client="hermes" explicitly
        # (its provider IS the client); HTTP/MCP callers pass theirs or leave
        # the column empty (empty → transparent to any client filter).
        origin_client_norm = normalize_origin_client(origin_client) if origin_client else ""
        if project == "default":
            logger.warning(
                "store: project is 'default' — memory is unscoped by project; "
                "cross-agent contamination possible. Set project explicitly.")
        try:
            # Extract session title from first user message
            session_title = ""
            # P2.3: the in-memory context now uses the SAME key the DB row
            # uses (stable_memory_key), so get_context() and the DB path see
            # one logical session under one key. Previously the in-memory
            # agent keyed on the raw session_id while save_context keyed on
            # the stable task key — the same session had two identities and
            # the read paths (memory vs DB) could never agree.
            ctx_key = stable_memory_key(user_id, task_id)
            for msg in context:
                if msg.get("role") == "user" and not session_title:
                    content = msg.get("content", "")
                    session_title = f"{datetime.now(timezone.utc).strftime('%m%d-%H%M')}_{content[:120]}"
                self.context_agent.add_message(msg, session_id=ctx_key)
            # Note: add_message above is intentionally outside the DB transaction below.
            # In-memory context is the primary state; DB persistence is secondary.
            # Extract task features before create_task to get task_type
            features = self._extract_task_features(
                " ".join(m.get("content","") for m in context if m.get("role")=="user"))
            self.task_agent.create_task(user_id=user_id, task_id=task_id,
                                        title=title or session_title or "auto-task",
                                        steps=[{"step": "Initialize", "status": task_status}],
                                        profile=profile, project=project,
                                        task_type=features.get("task_type"),
                                        task_status=task_status,
                                        metadata={"task_id": task_id})
            # v1.2.14: caller-supplied tags take priority, auto-extracted topic
            # tags fill the remainder (merge_tags preserves the first spelling
            # seen, casefold-dedups, caps at 12).
            task_tags = merge_tags(tags, self._extract_task_tags(context))

            # v1.2.14 provenance: snapshot the full source envelope once —
            # written into task/knowledge metadata (and the in-memory
            # experience entry) so every record can self-describe where it
            # came from, independent of the origin_* columns. Built
            # unconditionally so both the persistence and in-memory paths
            # carry it.
            from .provenance import build_envelope
            envelope = build_envelope(
                origin_platform=origin_platform,
                origin_client=origin_client_norm,
                project=project,
                tags=task_tags,
                session_id=session_id,
                task_id=task_id,
                author=author,
                identity=identity_extra,
            )
            # Mirror the envelope into the in-memory task (create_task ran
            # before the envelope existed), so the markdown export shows the
            # source for tasks too.
            _mem_task = self.task_agent.store.get(stable_memory_key(user_id, task_id))
            if _mem_task is not None:
                _mem_task.metadata["envelope"] = envelope
            # Automatic integrations (Claude Code / OpenCode hooks) store a
            # transcript every turn. They pass infer_preferences=False: an
            # auto-captured turn is not a user statement about preferences, and
            # the assistant's own phrasing would otherwise be mined as one.
            if infer_preferences:
                self._infer_user_preferences(context, user_id, platform=platform, profile=profile)
                self._infer_habits(user_id, context, profile=profile)

            # Extract task features (Shared by persistence and experience store)
            self._update_user_history(user_id, project, platform, profile=profile)

            if self._persistence_enabled:
                lang = features.get("language", "en")
                user_data = self.user_agent.get(user_id, platform=platform, profile=profile)
                # Prepare experience data for the transaction
                exp_data = None
                if generate_experience and (success or experience_summary):
                    steps_from_context = [m["content"] for m in context if m["role"] != "system"]
                    best_reply = ""
                    for msg in context:
                        if msg.get("role") == "assistant":
                            c = msg.get("content", "")
                            if len(c) > len(best_reply):
                                best_reply = c
                    exp_summary = experience_summary or best_reply[:200] or "System-generated experience summary"
                    exp_type = features.get("task_type", "general")
                    exp_data = {
                        "steps": steps_from_context,
                        "summary": exp_summary,
                        "task_type": exp_type,
                    }

                # ── Pre-transaction preparation (audit P1-5) ──
                # All pure computation, the knowledge dedup read, and the LLM
                # entity extraction happen BEFORE the write transaction, so the
                # BEGIN IMMEDIATE lock is never held across network IO (the old
                # in-transaction LLM call blocked every other writer for the
                # LLM timeout and rolled back the whole batch on timeout).
                all_text = "".join(m.get("content", "") for m in context)
                chinese_chars = len(re.findall(r'[\u4e00-\u9fff]', all_text))
                token_est = int(chinese_chars * 1.5 + (len(all_text) - chinese_chars) / 4)
                research_domain = features.get("research_domain", "general")
                best_content = ""
                for msg in context:
                    if msg.get("role") == "assistant":
                        c = msg.get("content", "")
                        if len(c) > len(best_content):
                            best_content = c
                raw_knowledge_content = (best_content if best_content else
                                         (experience_summary or "Auto-extracted knowledge"))
                knowledge_content = raw_knowledge_content
                kb_chunks = []
                parent_id = ""
                if (extract_knowledge and raw_knowledge_content
                        and raw_knowledge_content != "Auto-extracted knowledge"):
                    # Parent ids are content-derived, so the tenant/project/
                    # profile scope must be part of the seed. Without it, the
                    # same content stored in project A would suppress the write
                    # for project B (or leak across profiles) during dedup.
                    parent_id = "k:" + str(int(hashlib.md5(
                        (f"{user_id}\x00{project or 'default'}\x00"
                         f"{profile or 'default'}\x00{raw_knowledge_content}"
                         ).encode("utf-8")).hexdigest(), 16)
                        % (2**63 - 1))
                    chunk_size = max(1, min(self._chunk_chars, self._max_content_chars))
                    chunks = chunk_text(raw_knowledge_content, max_len=chunk_size) or [raw_knowledge_content]
                    for ci, chunk in enumerate(chunks):
                        cid = parent_id if ci == 0 else f"{parent_id}:c{ci}"
                        kb_chunks.append({"id": cid, "content": chunk,
                                          "index": ci, "total": len(chunks)})
                kb_id = None
                kb_metadata = None
                existing_kb = None
                if kb_chunks:
                    # Legacy rows may predate scoped parent ids. Match exact
                    # full content within the same tenant scope before the
                    # parent-id check, then keep the normal chunk-path dedup.
                    existing_kb = self.db.search_knowledge_by_content(
                        raw_knowledge_content, user_id=user_id,
                        profile=profile, project=project)
                    # Legacy rows were stored truncated at the historical
                    # content caps (v1.2.21: 2000, v1.2.22: 4000). For raw
                    # content longer than that, neither the full-content hash
                    # nor the new scoped parent id matches the old row. Check
                    # the historical prefixes in the SAME scope so a re-store
                    # cannot leave a truncated duplicate behind.
                    if not existing_kb:
                        seen_prefix = set()
                        for plen in (self._max_content_chars, 4000, 2000):
                            if plen in seen_prefix or plen >= len(raw_knowledge_content):
                                continue
                            seen_prefix.add(plen)
                            existing_kb = self.db.search_knowledge_by_content(
                                raw_knowledge_content[:plen], user_id=user_id,
                                profile=profile, project=project)
                            if existing_kb:
                                break
                    if not existing_kb:
                        existing_kb = self.db.knowledge_parent_exists(
                            parent_id, user_id=user_id, profile=profile,
                            project=project)
                    # P3-2: Extract entities from content before persisting
                    kb_metadata = {"source": "task", "task_id": task_id, "user_id": user_id}
                    # v1.2.14 provenance: the full source envelope rides in the
                    # metadata JSON so the record can self-describe its origin.
                    kb_metadata["envelope"] = envelope
                    entities = self._extract_entities(best_content or experience_summary or "")
                    if entities:
                        kb_metadata["entities"] = entities
                    # W-1 fix: resolve epistemic mode from the real source instead of a hardcoded
                    # "assistant" (which collapsed every entry to fuzzy). Knowledge
                    # distilled by the assistant LLM → fuzzy; knowledge taken from a
                    # user-provided experience summary → user_provided.
                    if best_content:
                        kb_metadata["epistemic_mode"] = self._resolve_epistemic("assistant")
                        kb_metadata["epistemic_detail"] = "generated by LLM, unverified"
                    else:
                        kb_metadata["epistemic_mode"] = self._resolve_epistemic("user_direct")
                        kb_metadata["epistemic_detail"] = "derived from user-provided experience summary"
                    # Moltspeak nok~: newly-created knowledge lives in the current context (high fidelity)
                    kb_metadata["cognitive_pos"] = "nok"
                    # M-4 fix: key knowledge by CONTENT, not by task. Using
                    # stable_memory_key(user, task) made every task (and every
                    # turn of a session) mint a brand-new knowledge id, so the
                    # ON CONFLICT(id) dedup never fired and knowledge_memory grew
                    # unboundedly. Keying by a stable content hash (matching
                    # knowledge_agent.add_document's content-hash dedup) makes the
                    # same knowledge id collide on INSERT → UPDATE, restoring dedup.
                    # F5 (v1.2.15 audit): the hash carries the tenant — a bare
                    # content md5 let user B's identical insert UPDATE over
                    # user A's row (user_id=excluded.user_id). The \x00
                    # separator avoids user/content boundary ambiguity.
                    kb_id = None if existing_kb else kb_chunks[0]["id"]
                exp_id = None
                if exp_data:
                    # Deterministic id from summary hash — matches experience_agent._summary_index,
                    # so DB ON CONFLICT dedups consistently with in-memory (fixes reload duplication)
                    exp_hash = int(hashlib.md5(f"{user_id}:{exp_data['summary']}".encode()).hexdigest(), 16)
                    exp_id = f"exp:{user_id}:{exp_hash % (2**63-1)}"

                # P1-11 (v1.2.16 audit): mirror the NEW knowledge into the
                # in-memory agent BEFORE the DB write transaction. Previously
                # the mirror ran AFTER the transaction committed, so a failure
                # in any later step (symbolic states, evolution) left the DB
                # with the row but the in-memory knowledge store without it —
                # read-memory/write-DB divergence until a restart. Doing the
                # pure in-memory mirror first keeps memory and DB describing
                # the same reality: if the DB transaction then fails and rolls
                # back, the in-memory row simply reflects that the task
                # happened (and reload from DB pulls them together).
                if extract_knowledge and kb_chunks and kb_metadata and not existing_kb:
                    for chunk in kb_chunks:
                        chunk_meta = dict(kb_metadata)
                        chunk_meta.update({
                            "parent_id": parent_id,
                            "chunk_index": chunk["index"],
                            "chunk_total": chunk["total"],
                        })
                        self.knowledge_agent.add_document(chunk["content"], {
                            "source": "task", "task_id": task_id,
                            "user_id": user_id, "domain": research_domain,
                            "project": project, "session_id": session_id or "",
                            "session_title": session_title, "tags": task_tags,
                            "category": research_domain,
                            "profile": profile,
                            "parent_id": parent_id,
                            "chunk_index": chunk["index"],
                            "chunk_total": chunk["total"],
                            "origin_platform": origin_platform,
                            "origin_client": origin_client_norm,
                            "envelope": envelope,
                        }, entry_id=chunk["id"])
                    # P-*: v1.3.2 (Phase 0): incrementally add new grams to any
                    # built known-term cache instead of invalidating the whole
                    # per-user cache (which forced a full rebuild on next detect).
                    if kb_chunks:
                        for chunk in kb_chunks:
                            self.evolution_agent.note_content(user_id, research_domain, chunk["content"])

                with self.db.transaction():
                    # B-1 fix: persist the RAW nested preferences (the
                    # {"_default": {...}, "<platform>": {...}} shape maintained
                    # by user_agent.update), NOT the flattened result of
                    # user_agent.get(platform=...). get() expands _default+platform
                    # into a flat dict, and feeding that flat dict back into
                    # _merge_platform_prefs writes platform-specific prefs into the
                    # _default bucket on every store (silent cross-platform
                    # preference pollution / double-nesting over time).
                    _store_key = self.user_agent._key(user_id, profile)
                    _mem = self.user_agent.store.get(_store_key)
                    _prefs_raw = getattr(_mem, "preferences", {}) if _mem else {}
                    self.db.save_user(user_id,
                        preferences=_prefs_raw,
                        habits=user_data.get("habits", {}),
                        history=user_data.get("history", []),
                        platform=platform,
                        profile=profile)
                    self.db.save_task(user_id, task_id, title or "auto-task", task_status,
                                      steps=[{"step": "Initialize", "status": task_status}],
                                      metadata={"envelope": envelope, "task_id": task_id},
                                      project=project, session_id=session_id or "",
                                      session_title=session_title, tags=task_tags,
profile=profile, language=lang,
                                      origin_platform=origin_platform, origin_client=origin_client_norm)
                    self.db.save_context(
                        session_id=stable_memory_key(user_id, task_id),
                        user_id=user_id,
                        messages=context,
                        token_count=token_est,
                        platform=platform or "default",
                        project=project,
                        profile=profile,
                        origin_client=origin_client_norm)
                    if extract_knowledge and kb_chunks and kb_metadata and not existing_kb:
                        # v1.3.2 (Phase 0): build all rows and batch-upsert in one
                        # executemany (one owner SELECT, one lock acquisition).
                        kb_rows = []
                        for chunk in kb_chunks:
                            chunk_meta = dict(kb_metadata)
                            chunk_meta.update({
                                "parent_id": parent_id,
                                "chunk_index": chunk["index"],
                                "chunk_total": chunk["total"],
                            })
                            kb_rows.append({
                                "knowledge_id": chunk["id"],
                                "domain": research_domain,
                                "content": chunk["content"],
                                "metadata": chunk_meta,
                                "project": project,
                                "session_id": session_id or "",
                                "session_title": session_title,
                                "tags": task_tags,
                                "profile": profile,
                                "user_id": user_id,
                                "language": lang,
                                "origin_platform": origin_platform,
                                "origin_client": origin_client_norm,
                                "parent_id": parent_id,
                                "chunk_index": chunk["index"],
                                "chunk_total": chunk["total"],
                            })
                        if hasattr(self.db, "save_knowledge_batch"):
                            self.db.save_knowledge_batch(kb_rows)
                        else:
                            for row in kb_rows:
                                kw = {k: v for k, v in row.items() if k != "knowledge_id"}
                                self.db.save_knowledge(knowledge_id=row["knowledge_id"], **kw)
                    if exp_data:
                        self.db.save_experience(user_id, exp_data["task_type"], success,
                                     exp_data["steps"],
                                     exp_data["summary"],
                                     project=project,
                                     session_id=session_id or "",
                                     session_title=session_title, tags=task_tags,
profile=profile, language=lang, experience_id=exp_id,
                                     origin_platform=origin_platform, origin_client=origin_client_norm,
                                     metadata={"envelope": envelope})

                # P1-11 (v1.2.16 audit): the in-memory knowledge mirror moved
                # BEFORE the write transaction (see above) so memory and DB
                # describe the same reality even when the transaction fails.

                # P1-1: Initialize memory states for newly created records
                if self._persistence_enabled:
                    current_w = self.rl_optimizer.get_current_weights()
                    weight_reason = json.dumps({"weights": current_w})
                    task_pk = stable_memory_key(user_id, task_id)
                    self.db.save_memory_state("user", user_id, "active", reason=weight_reason, source="store")
                    self.db.save_memory_state("task", task_pk, "active", reason=weight_reason, source="store")
                    self.db.save_memory_state("context", task_pk, "active", reason=weight_reason, source="store")
                    if exp_data:
                        self.db.save_memory_state("experience", exp_id, "active", reason=weight_reason, source="store")
                    if extract_knowledge and kb_id and knowledge_content and knowledge_content != "Auto-extracted knowledge":
                        self.db.save_memory_state("knowledge", kb_id, "active", reason=weight_reason, source="store")

                # P2-1: Evolution detection — scan existing knowledge via Jaccard, classify relations
                # F3b (v1.2.15 audit): the turn index rides through so the
                # evolution row can be traced to the producing turn.
                if extract_knowledge and kb_id and knowledge_content and knowledge_content != "Auto-extracted knowledge":
                    self._detect_knowledge_evolution(knowledge_content, user_id, research_domain,
                                                     knowledge_id=kb_id,
                                                     origin_agent=platform or "default",
                                                     origin_session_id=session_id or "",
                                                     origin_turn=turn,
                                                     project=project, profile=profile)

            # Store experience to in-memory agent (both persistence and non-persistence paths)
            if self._persistence_enabled:
                if exp_data:
                    self.experience_agent.store_experience(
                        task_id=task_id, success=success, steps=exp_data["steps"],
                        summary=exp_data["summary"],
                        user_id=user_id, task_type=exp_data["task_type"],
                        project=project, session_id=session_id or "",
                        session_title=session_title, tags=task_tags,
                        profile=profile, entry_id=exp_id,
                        origin_platform=origin_platform, origin_client=origin_client_norm,
                        envelope=envelope,
                    )
            elif success or experience_summary:
                steps_from_context = [m["content"] for m in context if m["role"] != "system"]
                best_reply = ""
                for msg in context:
                    if msg.get("role") == "assistant":
                        c = msg.get("content", "")
                        if len(c) > len(best_reply):
                            best_reply = c
                exp_summary = experience_summary or best_reply[:200] or "System-generated experience summary"
                exp_type = features.get("task_type", "general")
                self.experience_agent.store_experience(
                    task_id=task_id, success=success, steps=steps_from_context,
                    summary=exp_summary,
                    user_id=user_id, task_type=exp_type,
                    project=project, session_id=session_id or "",
                    session_title=session_title, tags=task_tags,
                    profile=profile,
                    origin_platform=origin_platform, origin_client=origin_client_norm,
                    envelope=envelope,
                )

            # O-3/O-4: Correction triggers immediate reflection; use adaptive batch otherwise
            if correction:
                logger.info("Correction detected — triggering immediate reflection")
                self._set_pending(user_id, profile, platform=platform,
                                  project=project)
                with self._store_lock:
                    self._store_count.pop(user_id, None)
                if platform != "hermes":
                    # P1-8 (v1.2.16 audit): pass the DRAWN batch so _run does not
                    # re-draw and re-introduce the small-under-min_records drop
                    # that M2/P11 already fixed on the count path (1677 previously
                    # called without batch_size, restoring the second draw).
                    self._trigger_auto_reflection(
                        user_id, batch_size=self._get_adaptive_batch(user_id))
            else:
                self._store_handle_reflection_trigger(
                    user_id, platform, profile, project=project)
            self._update_memory_states(user_id)
            return True

        except Exception as e:
            logger.error("store() failed", exc_info=True)
            return False

    def query_memory(self, memory_type: str = "all",
                     user_id: str = "", profile: str = "default",
                     project: str = None, tags: List[str] = None,
                     tags_match_all: bool = False,
                     origin_platform: str = None, origin_client: str = None,
                     date_from: str = None, date_to: str = None,
                     limit: int = 20) -> List[Dict]:
        """Structured provenance query across memory tables (v1.2.14).

        Answers "which memories match these exact source predicates" — e.g.
        one day's memories from one client in one project — without relevance
        scoring. Supported predicates: project, tags (OR/AND, case-insensitive),
        origin_platform/origin_client, date_from/date_to (YYYY-MM-DD), and
        memory_type (knowledge/experience/task/context/research/transcript/
        reflection, comma-separated, or 'all').
        """
        if not self._persistence_enabled:
            return []
        return self.db.query_memory(
            memory_type=memory_type, user_id=user_id, profile=profile,
            project=project, tags=tags, tags_match_all=tags_match_all,
            origin_platform=origin_platform, origin_client=origin_client,
            date_from=date_from, date_to=date_to, limit=limit)

    def delete_memory(self, memory_type: str, memory_id: str) -> bool:
        """Delete one memory record AND drop it from the in-memory agents.

        P2-8 (v1.2.16 audit): the HTTP DELETE endpoint previously called
        db.delete_memory directly, so the DB row vanished while the in-memory
        store (the fast retrieval path) kept returning the deleted record
        until a restart. This method mirrors the deletion into whichever agent
        holds that id before/after the DB delete; the auxiliary tables are
        cascaded by db.delete_memory as before.

        In-memory keys: knowledge/experience store by id; context by
        session_id; task by the stable store key (which save_task also uses).
        Best-effort — a missing in-memory entry is not an error.
        """
        if memory_type == "knowledge":
            entry = self.knowledge_agent.store.get(memory_id)
            if entry is not None:
                self.knowledge_agent._remove_from_index(memory_id)
                _emeta = entry.metadata if isinstance(entry.metadata, dict) else {}
                ch = self.knowledge_agent._tenant_content_hash(
                    self.knowledge_agent._entry_uid(entry), entry.content,
                    project=_emeta.get("project", ""),
                    profile=_emeta.get("profile", ""))
                self.knowledge_agent._content_index.pop(ch, None)
                self.knowledge_agent.store.pop(memory_id, None)
        elif memory_type == "experience":
            entry = self.experience_agent.store.get(memory_id)
            if entry is not None:
                uid = getattr(entry, "user_id", "default")
                self.experience_agent._user_index.get(uid, set()).discard(memory_id)
                if entry.summary:
                    h = int(hashlib.md5(
                        f"{uid}:{entry.summary}".encode()).hexdigest(), 16) % (2**63 - 1)
                    if self.experience_agent._summary_index.get(h) == memory_id:
                        self.experience_agent._summary_index.pop(h, None)
                self.experience_agent.store.pop(memory_id, None)
        elif memory_type == "context":
            self.context_agent._sessions.pop(memory_id, None)
        elif memory_type == "task":
            self.task_agent.store.pop(memory_id, None)
        # DB delete + auxiliary cascade (also the source of truth for the
        # return value).
        if not self._persistence_enabled:
            return False
        return self.db.delete_memory(memory_type, memory_id)

    def _reset_memory_agents(self):
        """Drop every in-memory record/index so a DB reload is authoritative.

        Used after a bulk DB deletion (delete-user / TTL cleanup): the fast
        retrieval path is the in-memory stores, so deleting only the DB rows
        left erased memories retrievable until the next restart.
        """
        self.user_agent.store.clear()
        self.user_agent.cache.clear()
        self.task_agent.store.clear()
        self.experience_agent.store.clear()
        self.experience_agent._summary_index.clear()
        self.experience_agent._user_index.clear()
        self.experience_agent._type_index.clear()
        self.knowledge_agent.store.clear()
        self.knowledge_agent._content_index.clear()
        self.knowledge_agent._user_index.clear()
        self.research_agent.papers.clear()
        self.research_agent.notes.clear()
        self.context_agent.clear_all()
        self.evolution_agent.invalidate_cache()

    def _reload_memory_preserving_rl(self):
        """Reset + reload the in-memory agents, keeping the RL cursor stable.

        Caller must hold ``_reload_lock``. ``_load_from_db`` ends by loading
        RL weights for whichever user it finds first, which silently moved the
        optimizer's active-user cursor away from the caller's identity. Restore
        the previous cursor (and weights) when that user still exists.
        """
        prev_user = getattr(self.rl_optimizer, "_active_user_id", "default")
        try:
            prev_weights = self.rl_optimizer.get_current_weights()
        except Exception:
            prev_weights = None
        self._reset_memory_agents()
        self._load_from_db()
        if prev_user and prev_weights and any(
                u.user_id == prev_user for u in self.user_agent.store.values()):
            try:
                self.rl_optimizer.load_weights_for_user(
                    prev_weights, user_id=prev_user)
            except Exception:
                logger.debug("RL cursor restore after reload failed",
                             exc_info=True)

    def delete_user_memories(self, user_id: str,
                             profile: str = None) -> Dict[str, int]:
        """Delete a user's memory rows AND purge them from the in-memory agents."""
        if not self._persistence_enabled:
            return {}
        with self._reload_lock:
            counts = self.db.delete_user_memories(user_id, profile=profile)
            self._reload_memory_preserving_rl()
        logger.info("delete_user_memories: %s (profile=%s) -> %s",
                    user_id, profile, counts)
        return counts

    def cleanup_expired(self, ttl_config: Dict[str, int]) -> Dict[str, int]:
        """TTL-clean the DB AND sync the in-memory agents to the surviving rows."""
        if not self._persistence_enabled:
            return {}
        with self._reload_lock:
            counts = self.db.delete_expired(ttl_config)
            self._reload_memory_preserving_rl()
        logger.info("cleanup_expired -> %s", counts)
        return counts

    def get_recent_episodic(self, user_id: str, count: int = 8,
                            profile: str = None) -> List[Dict]:
        """Get recent N episodic records for ReflectiveAgent"""
        if self._persistence_enabled:
            return self.db.get_recent_episodic(user_id, count, profile=profile)
        return []

    def _store_handle_reflection_trigger(self, user_id: str, platform: str,
                                        profile: str = None, project: str = None):
        """Extracted from store(): handle reflection scheduling with adaptive batch."""
        if not self._persistence_enabled:
            return
        with self._store_lock:
            self._store_count[user_id] = self._store_count.get(user_id, 0) + 1
            batch_size = self._get_adaptive_batch(user_id)
            if self._store_count[user_id] >= batch_size:
                del self._store_count[user_id]
                if platform == "hermes":
                    # P0-1 (v1.2.16 audit): record the owner alongside the flag
                    # so the Hermes shutdown/atexit flush can target the right
                    # user+profile (previously only a bare bool was set and
                    # main.py:202 could not supply the required user_id).
                    # P2-2 (v1.2.17): record the platform too.
                    self._set_pending(user_id, profile, platform=platform,
                                  project=project)
                else:
                    # M2/P11: pass the DRAWN batch_size so _trigger_auto_reflection
                    # does not re-draw and possibly under-fetch below min_records.
                    self._trigger_auto_reflection(user_id, batch_size=batch_size)

    def _get_adaptive_batch(self, user_id: str) -> int:
        """Compute adaptive reflection batch size based on user activity.

        Low-frequency users (<10 sessions/week) → smaller batch (6) so they
        still trigger reflection. High-frequency users (50+) → larger batch
        (up to 20) to avoid excessive reflection calls.

        Formula: adaptive = clamp(7 * ln(sessions_last_7d + 1), 6, 20)
        """
        try:
            config_batch = self.reflective.config.get("batch_size", 8)
            # If config gives a single integer, use it directly (non-adaptive mode)
            if isinstance(config_batch, (int, float)) and not isinstance(config_batch, bool):
                return int(config_batch)
            if isinstance(config_batch, (list, tuple)):
                return int(random.uniform(config_batch[0], config_batch[1]))
        except Exception:
            pass
        # Adaptive calculation
        sessions = 0
        if self._persistence_enabled:
            try:
                sessions = self.db._get_recent_session_count(user_id, days=7)
            except (AttributeError, Exception):
                pass
        adaptive = int(max(6, min(20, 7 * math.log(max(sessions, 0) + 1))))
        return adaptive

    def add_research_paper(self, title: str, authors: List[str] = None, year: int = None,
                           journal: str = None, abstract: str = "", keywords: List[str] = None,
                           domain: str = "general", paper_type: str = "theory",
                           key_points: List[str] = None, importance_score: float = 0.5) -> str:
        """Add research paper to memory and persist"""
        import uuid
        paper_id = str(uuid.uuid4())[:12]
        paper = ResearchPaper(
            id=paper_id, title=title, authors=authors or [], year=year,
            journal=journal or "", abstract=abstract, keywords=keywords or [],
            domain=domain, paper_type=paper_type, key_points=key_points or [],
            importance_score=importance_score)
        self.research_agent.add_paper(paper)
        if self._persistence_enabled:
            self.db.save_research_paper(
                paper_id=paper_id, title=title, authors=authors, year=year,
                journal=journal, abstract=abstract, keywords=keywords,
                domain=domain, paper_type=paper_type, key_points=key_points,
                importance_score=importance_score)
        logger.info(f"[Research] Added paper: {title}")
        return paper_id

    def add_research_note(self, user_id: str, topic: str, content: str,
                          linked_papers: List[str] = None, tags: List[str] = None) -> str:
        """Add research note to memory and persist.

        Ingest path: content is chunked (code blocks protected) so a long note
        isn't one oversized entry. The existing 2000-char cap is kept; chunks
        beyond the first get `chunk:i` tags for traceability. Returns the first
        chunk's note_id to preserve the original return contract.
        """
        import uuid
        # Keep the configured knowledge cap, then chunk.
        content = (content or "")[:self._max_content_chars]
        chunks = chunk_text(content)
        if not chunks:
            chunks = [content or ""]

        first_note_id = str(uuid.uuid4())[:12]
        base_tags = tags or []
        for i, chunk in enumerate(chunks):
            note_id = first_note_id if i == 0 else str(uuid.uuid4())[:12]
            chunk_tags = base_tags + ([f"chunk:{i}"] if len(chunks) > 1 else [])
            note = ResearchNote(id=note_id, user_id=user_id, topic=topic,
                               content=chunk,
                               linked_papers=linked_papers or [],
                               tags=chunk_tags)
            self.research_agent.add_note(note)
            if self._persistence_enabled:
                self.db.save_research_note(note_id=note_id, user_id=user_id,
                                          topic=topic, content=chunk,
                                          linked_papers=linked_papers, tags=chunk_tags)
        logger.info(f"[Research] Added note: {topic} ({len(chunks)} chunk(s))")
        return first_note_id

    def _infer_user_preferences(self, context, user_id, platform=None, profile="default"):
        """Infer user preferences from conversation, adaptive to language.

        Supports 6 preference categories loaded from config:
        code_style, response_style, platform, language, depth, tone.
        """
        prefs = self.user_agent.get(user_id, profile=profile).get("preferences", {})
        infer_cfg = self.cfg.get_section("inference")
        min_occ = infer_cfg.get("min_occurrence", 2)

        # Infer only from what the USER wrote. Assistant prose ("I'll keep it
        # concise", "using TypeScript here") is not evidence about the user's
        # preferences and used to be mined on every store.
        all_content = " ".join(
            m.get("content", "") for m in context
            if (m.get("role") or "user") == "user")
        if not all_content.strip():
            return
        # L-3 fix: match case-insensitively (English keywords like "Concise" /
        # "Python" would otherwise be missed). Chinese keywords are unaffected.
        all_content_lower = all_content.lower()
        lang = detect_language(all_content)
        inf_kw = get_inference_keywords(lang)
        default_infer = infer_cfg.get("keywords", {})

        # Define all 6 preference types with keyword sources
        pref_defs = {
            "response_style": {
                "concise": inf_kw.get("concise_response",
                    default_infer.get("concise_response", ["brief", "concise", "简短", "简洁"])),
                "detailed": inf_kw.get("detailed_type",
                    default_infer.get("detailed_type", ["type hint", "detailed", "Optional[str]"])),
            },
            "code_style": {
                "detailed": inf_kw.get("detailed_type",
                    default_infer.get("detailed_type", ["type hint", "Optional[str]"])),
                "concise": inf_kw.get("concise_code",
                    default_infer.get("concise_code", ["concise", "no comments", "简洁", "不要注释"])),
                "functional": inf_kw.get("functional_code",
                    default_infer.get("functional_code", ["lambda", "map", "filter", "comprehension"])),
            },
            "platform": {
                "python": inf_kw.get("platform_python",
                    default_infer.get("platform_python", ["python", "pip", "pandas", "numpy"])),
                "node": inf_kw.get("platform_node",
                    default_infer.get("platform_node", ["node", "npm", "yarn", "javascript", "typescript"])),
                "docker": inf_kw.get("platform_docker",
                    default_infer.get("platform_docker", ["docker", "dockerfile", "container"])),
            },
            "language": {
                "zh": inf_kw.get("lang_zh",
                    default_infer.get("lang_zh", ["中文", "汉语"])),
                "en": inf_kw.get("lang_en",
                    default_infer.get("lang_en", ["english", "english please"])),
            },
            "depth": {
                "beginner": inf_kw.get("depth_beginner",
                    default_infer.get("depth_beginner", ["beginner", "new to", "入门", "新手"])),
                "advanced": inf_kw.get("depth_advanced",
                    default_infer.get("depth_advanced", ["advanced", "expert", "深入", "高级", "profiling"])),
            },
            "tone": {
                "formal": inf_kw.get("tone_formal",
                    default_infer.get("tone_formal", ["formal", "official", "严谨", "规范"])),
                "casual": inf_kw.get("tone_casual",
                    default_infer.get("tone_casual", ["casual", "friendly", "随意", "简单"])),
            },
        }

        new_prefs = {}
        for pref_name, options in pref_defs.items():
            for value, keywords in options.items():
                lkws = [k.lower() for k in keywords]
                if any(kw in all_content_lower for kw in lkws):
                    count = sum(all_content_lower.count(lkw) for lkw in lkws)
                    if count >= min_occ:
                        new_prefs[pref_name] = value
                        break

        if new_prefs:
            self.user_agent.update(user_id, "preferences", new_prefs, source="implicit", platform=platform, profile=profile)

    def _infer_habits(self, user_id, context, profile="default"):
        """Analyze conversation to build user habits."""
        all_content = " ".join(
            m.get("content", "") for m in context
            if (m.get("role") or "user") == "user")
        habits = {}
        # Detect session time patterns (local wall clock, not UTC: "early_morning"
        # must match the user's actual time of day).
        hour = datetime.now(timezone.utc).astimezone().hour
        if hour < 6:
            habits["active_time"] = "early_morning"
        elif hour < 12:
            habits["active_time"] = "morning"
        elif hour < 18:
            habits["active_time"] = "afternoon"
        else:
            habits["active_time"] = "evening"
        # Detect code language usage
        for kw, lang_name in [("python", "python"), ("javascript", "javascript"),
                              ("typescript", "typescript"), ("rust", "rust"),
                              ("golang", "go"), ("java", "java")]:
            if kw in all_content.lower():
                habits["frequent_language"] = lang_name
                break
        self.user_agent.update(user_id, "habits", habits, source="implicit", profile=profile)

    def _update_user_history(self, user_id, project, platform, profile="default"):
        """Record last project and platform in user history."""
        user = self.user_agent.get(user_id, profile=profile)
        history = user.get("history", [])
        entry = {"project": project, "platform": platform or "default",
                 "timestamp": datetime.now(timezone.utc).isoformat()}
        history.append(entry)
        max_history = self.cfg.get("user", "max_history_size", default=20)
        if len(history) > max_history:
            history = history[-max_history:]
        self.user_agent.replace_history(user_id, history, profile=profile)

    def _estimate_success_rate(self, window: int = 50, user_id: str = None) -> float:
        """Estimate recent success rate from RL history (per-user, P5-A).

        Maps avg_reward (range -1..+1) to 0..1 success rate.
        Returns 0.5 neutral when no history available.
        """
        history = self.rl_optimizer.get_history(user_id=user_id)[-window:]
        if not history:
            return 0.5
        return sum(0.5 + h["avg_reward"] / 2 for h in history) / len(history)

    def record_feedback(self, user_id: str, task_id: str, feedback: str,
                        retrieved_memories: List, profile: str = "default"):
        if feedback not in ["positive", "negative"]:
            raise ValueError("feedback must be 'positive' or 'negative'")
        # Defensive: convert Pydantic MemoryRecord objects to dicts
        # (in case caller passes retrieve_for_task return directly without JSON round-trip)
        _normalized_memories = [
            m.model_dump() if hasattr(m, 'model_dump') else m
            for m in (retrieved_memories or [])
        ]
        from .learning.rl_weight_optimizer import FeedbackRecord
        # H-1 fix: reload this user's own weights before updating. The shared
        # singleton optimizer may currently hold a different user's weights
        # (from their most-recent retrieve); without this, add_feedback would
        # update and persist the wrong user's weights.
        if self._persistence_enabled:
            user_weights = self.db.load_rl_weights(user_id, profile=profile)
            cw = self.rl_optimizer.load_weights_for_user(user_weights, user_id=user_id)
        else:
            cw = self.rl_optimizer.get_current_weights()
        feedback_record = FeedbackRecord(
            user_id=user_id, task_id=task_id,
            retrieved_memories=_normalized_memories, user_feedback=feedback,
            metadata={"weights_snapshot": cw, "feedback": feedback},
        )
        self.rl_optimizer.add_feedback(feedback_record)
        # Persist RL weights (now guaranteed to be this user's weights)
        if self._persistence_enabled:
            self.db.save_rl_weights(user_id, self.rl_optimizer.ema_weights, profile=profile)
        logger.info(f"User {user_id} gave {feedback} feedback on task {task_id}")
        # P-*: record binary hit + periodically verify learning significance
        hit = (feedback == "positive")
        if self._persistence_enabled:
            try:
                # Recuris absorption #3: record the task_type so hit_history
                # can be grouped by task type (previously always '' —
                # per-user only statistics).
                self.db.save_hit(user_id, hit=hit, task_type=(task_id or "")[:64])
            except Exception:
                logger.debug("save_hit failed", exc_info=True)
        self._feedback_since_verify[user_id] = self._feedback_since_verify.get(user_id, 0) + 1
        if self._feedback_since_verify[user_id] >= self._VERIFY_EVERY:
            self._maybe_verify_improvement(user_id)

    def _freeze_baseline(self, user_id: str, window: int = 20):
        """Freeze a pre-training baseline window of hit history for verify_improvement."""
        if not self._persistence_enabled:
            return
        try:
            rows = self.db.get_hit_history(user_id, limit=window)
            self._baseline_hits[user_id] = [bool(r["hit"]) for r in rows]
        except Exception:
            logger.debug("freeze_baseline failed", exc_info=True)

    def _maybe_verify_improvement(self, user_id: str):
        """Run RL significance verification; apply conservative failure handling."""
        if not self._persistence_enabled:
            return
        self._feedback_since_verify[user_id] = 0
        try:
            hits = self.db.get_hit_history(user_id, limit=50)
            hits_bool = [bool(r["hit"]) for r in hits]
            baseline_bool = self._baseline_hits.get(user_id) or []
            # v1.3.2 (Phase 0): observed count is WINDOW-scoped, matching the
            # 50-row hit_history window. Previously it counted all historical
            # rows with access_count>0, so a single old hit masked a window
            # with zero fresh observations (asymmetric scope).
            since = None
            until = None
            if hits:
                since = hits[-1].get("ts")
                until = hits[0].get("ts")
            conn = getattr(self.db, "_conn", None)
            if since and until and conn is not None:
                with self.db._lock:
                    observed = conn.execute(
                        "SELECT count(*) FROM knowledge_memory "
                        "WHERE user_id=? AND access_count > 0 "
                        "AND last_access_at >= ? AND last_access_at <= ?",
                        (user_id, since, until)).fetchone()[0]
            else:
                observed = 0
        except Exception as e:
            logger.debug("verify_improvement fetch failed: %s", e)
            return

        verdict = self.rl_optimizer.verify_improvement(
            hits_bool, baseline_bool, observed_count=observed)
        if verdict["status"] == "insufficient":
            # too few samples to judge — backfill baseline now for later
            self._freeze_baseline(user_id)
            return

        if verdict["status"] == "not_significant":
            fails = self._verify_fail_count.get(user_id, 0) + 1
            self._verify_fail_count[user_id] = fails
            logger.warning(f"[RL] learning not significant for {user_id}: {verdict}")
            # Conservative failure ladder: 1st → halve LR; >=2nd → warn only, so an
            # auto-rollback never silently clobbers a human-tuned policy.
            if fails == 1:
                self.rl_optimizer.learning_rate *= 0.5
                logger.warning("[RL] not significant — halved learning_rate")
            else:
                logger.warning("[RL] repeatedly not significant — recommend manual review")
        else:
            self._verify_fail_count[user_id] = 0
        # after verification, refresh baseline to current window
        self._freeze_baseline(user_id)

    def sync_to_code_project(self, project_root: str, user_id: str,
                             profile: str = "default"):
        from pathlib import Path
        # Path traversal protection: resolve + verify it's within allowed scope
        root_path = Path(project_root).resolve()

        # Whitelist: home, cwd, and any extra paths from config
        home = Path.home().resolve()
        cwd = Path.cwd().resolve()
        allowed_bases = [home, cwd]
        extra_paths = self.cfg.get("sync", "allowed_paths", default=[])
        if isinstance(extra_paths, list):
            for p in extra_paths:
                try:
                    allowed_bases.append(Path(p).resolve())
                except Exception:
                    continue
        allowed = False
        for base in allowed_bases:
            try:
                root_path.relative_to(base)
                allowed = True
                break
            except ValueError:
                continue
        if not allowed:
            raise ValueError(f"Path outside allowed scope: {root_path}")

        try:
            echomind_dir = root_path / ".echomind"
            echomind_dir.mkdir(exist_ok=True)
        except PermissionError as e:
            raise ValueError(f"Cannot create directory at {root_path / '.echomind'}: {e}")

        user_mem = self.user_agent.get(user_id, profile=profile)
        exp_mem = self.experience_agent.find_similar_tasks(
            task_context=f"Code style preferences: {user_mem.get('preferences', {}).get('code_style', 'standard')}",
            task_type="code_review", min_success_rate=0.6,
            user_id=user_id, profile=profile,
        )

        config = {
            "user_preferences": user_mem.get("preferences", {}),
            "user_habits": user_mem.get("habits", {}),
            "recent_code_experience": exp_mem[:3],
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }
        (echomind_dir / "context.json").write_text(
            json.dumps(config, indent=2, ensure_ascii=False), encoding="utf-8")

        summary = "=== EchoMind Memory Health ===\n\n"

        # P1-2: Briefing section — active topics, health stats
        try:
            stats = self.db.get_memory_stats()
            summary += "## Memory Health\n\n"
            summary += "| Type | Active | Stale | Archived | Growth 7d |\n"
            summary += "|------|--------|-------|----------|----------|\n"
            for mem_type in ("knowledge", "experience", "task", "context"):
                s = stats.get(mem_type, {})
                growth = stats.get(f"{mem_type}_7d_growth", 0)
                summary += f"| {mem_type} | {s.get('active',0)} | {s.get('stale',0)} | {s.get('archived',0)} | +{growth} |\n"
            summary += f"\nDecay: half_life={self._DECAY_HALF_LIFE}d, stale<0.3, archive<0.1\n"
            summary += "\n### Flags\n"
            flags = self._get_flags(user_id)
            if flags:
                for f in flags[:5]:
                    summary += f"- [{f['type']}] {f.get('memory_id','')}: {f.get('content','')[:100]}\n"
            else:
                summary += "No issues found.\n"
        except Exception:
            summary += "(Health report unavailable)\n"

        summary += "\n=== EchoMind Memory summary ===\n"
        style = user_mem.get("preferences", {}).get("code_style")
        if style == "concise":
            summary += "▸ Your code style preferences: concise, no comments, short functions\n"
        elif style == "detailed":
            summary += "▸ Your code style preferences: detailed comments, docs-first, modular\n"
        for exp in exp_mem[:2]:
            summary += f"\n▸ You have successfully fixed:{exp['summary']}\n"
        for rp in list(self.research_agent.papers.values())[:3]:
            summary += f"\n▸ Research papers:{rp.title}（{rp.domain}）\n"
        (echomind_dir / "README.md").write_text(summary, encoding="utf-8")

        # P0-3: Export human-readable profile.md — inspired by Raven's user.md format
        try:
            profile_lines = ["# EchoMind Memory Profile\n"]
            # User preferences section
            prefs = user_mem.get("preferences", {})
            if prefs:
                profile_lines.append("## Preferences\n")
                for k, v in sorted(prefs.items()):
                    if isinstance(v, (str, int, float, bool)):
                        profile_lines.append(f"- **{k}**: {v}\n")
                profile_lines.append("\n")
            # Knowledge summary
            # Governance/export reads must see the whole DB. The hot mirror is
            # bounded and would silently hide older knowledge.
            try:
                all_kb = self.db.load_knowledge_records(
                    user_id=user_id, profile=profile,
                    parents_only=True, limit=15)
                kb_total = self.db.count_knowledge_records(
                    user_id=user_id, profile=profile, parents_only=True)
                seen_ids = {kb.get("id") for kb in all_kb}
                for kb in self.knowledge_agent.search_all(
                        user_id=user_id, profile=profile):
                    if kb.get("id") not in seen_ids:
                        all_kb.append(kb)
                kb_total = max(kb_total, len(all_kb))
            except Exception:
                logger.debug("Profile export DB query failed; using memory only",
                             exc_info=True)
                all_kb = self.knowledge_agent.search_all(user_id=user_id, profile=profile)
                kb_total = len(all_kb)
            if all_kb:
                profile_lines.append(f"## Knowledge ({kb_total} entries)\n")
                for kb in all_kb[:15]:
                    profile_lines.append(f"- {kb.get('content', '')[:120]}\n")
                profile_lines.append("\n")
            # Experience summary
            if exp_mem:
                profile_lines.append(f"## Recent Experience ({len(exp_mem)} entries)\n")
                for exp in exp_mem[:5]:
                    status = "✅" if exp.get("success") else "❌"
                    profile_lines.append(f"- {status} {exp.get('summary', '')[:100]}\n")
                profile_lines.append("\n")
            # Research papers
            papers = list(self.research_agent.papers.values())
            if papers:
                profile_lines.append(f"## Research Papers ({len(papers)} entries)\n")
                for p in papers[:5]:
                    profile_lines.append(f"- **{p.title}** ({p.domain})\n")
                profile_lines.append("\n")
            # Hot domains
            hot = self._get_hot_domains(threshold=3)
            if hot:
                profile_lines.append("## Active Topics\n")
                for d in hot:
                    profile_lines.append(f"- {d}\n")
                profile_lines.append("\n")
            profile_lines.append(f"---\n*Generated: {datetime.now(timezone.utc).isoformat()}*\n")
            (echomind_dir / "profile.md").write_text(
                "".join(profile_lines), encoding="utf-8")
        except Exception:
            logger.warning("Failed to export profile.md")
        # Export full markdown memory archive (v1.2.9)
        try:
            memory_md = self.export_memory_to_markdown(user_id, profile)
            (echomind_dir / "memory.md").write_text(memory_md, encoding="utf-8")
        except Exception:
            logger.warning("Failed to export memory.md")
        logger.info(f"Synced EchoMind memories to {echomind_dir}")

    def get_context(self, session_id: str = "") -> List[Dict]:
        # P2.3: pass the session key through so callers can read a specific
        # session instead of silently creating/reading an unnamed one.
        return self.context_agent.get_context(session_id=session_id)

    def clear_context(self):
        self.context_agent.clear()

    # ── P2-1: Knowledge evolution ──────────────────────

    # ── Core-term novelty (absorbed from AEIS _novelty) ──

    @staticmethod
    def _add_core_grams(bag: set, text: str):
        """Extract 3-4 char CJK core n-grams. See core.lang_novelty.add_core_grams."""
        return _lang_novelty.add_core_grams(bag, text)

    def _core_term_novelty(self, text: str, known_corpus: set) -> float:
        """Novelty ratio of new core terms. See core.lang_novelty.core_term_novelty."""
        return _lang_novelty.core_term_novelty(text, known_corpus)

    def _known_core_terms(self, user_id: str, domain: str = "",
                         limit: int = None) -> set:
        """Build the known-core-terms set. See core.agents.evolution_agent."""
        return self.evolution_agent.known_core_terms(user_id, domain, limit)

    def _invalidate_core_term_cache(self, user_id: str = None):
        """Drop cached known-term sets. See core.agents.evolution_agent."""
        return self.evolution_agent.invalidate_cache(user_id)

    @staticmethod
    def _jaccard_similarity(text1: str, text2: str) -> float:
        """Jaccard similarity on tokens. See core.lang_novelty.jaccard_similarity."""
        return _lang_novelty.jaccard_similarity(text1, text2)

    def _classify_relation(self, sim: float) -> Optional[str]:
        """Classify relation type from Jaccard similarity alone. See core.lang_novelty.classify_relation."""
        return _lang_novelty.classify_relation(sim)

    def _llm_classify_relation(self, source_text: str, target_text: str, sim: float) -> Optional[str]:
        """LLM relation classification. See core.agents.evolution_agent."""
        return self.evolution_agent.llm_classify_relation(source_text, target_text, sim)

    # ── P0-1: Hot tag statistics — domain-level knowledge count for tag-driven reflection ──

    def _get_hot_domains(self, threshold: int = 3) -> List[str]:
        """Return knowledge domains whose entry count >= threshold.

        Used to trigger domain-specific lightweight reflection
        (inspired by Raven's hot_tags -> refresh_section pattern).
        """
        if not self._persistence_enabled or not self.knowledge_agent:
            return []
        if self.db and getattr(self.db, "_conn", None):
            try:
                return self.db.get_hot_knowledge_topics(threshold, limit=10)
            except Exception:
                logger.debug("Hot-domain DB aggregation failed; using memory only",
                             exc_info=True)
        counts: Dict[str, int] = {}
        for entry in list(self.knowledge_agent.store.values()):
            domain = entry.metadata.get("domain", "") or entry.metadata.get("category", "")
            if domain and domain != "general":
                counts[domain] = counts.get(domain, 0) + 1
            tags = entry.metadata.get("tags", [])
            if isinstance(tags, list):
                for tag in tags:
                  if isinstance(tag, str):
                    key = f"_tag:{tag}"
                    counts[key] = counts.get(key, 0) + 1
        hot = [d for d, c in counts.items() if c >= threshold]
        hot.sort(key=lambda d: counts.get(d, 0), reverse=True)
        return hot[:10]

    # ── P2-2: Flags ────────────────────────────────────

    def _get_flags(self, user_id: str) -> List[Dict]:
        """Scan for needs_verify and contradiction flags (stale handled by P1-1 state machine)."""
        flags = []
        if not self.db or not getattr(self.db, '_conn', None):
            return flags  # DB not connected
        # Governance must see the whole corpus, not the bounded hot mirror.
        # load_knowledge_parents returns one canonical row per parent document.
        try:
            all_kb = self.db.load_knowledge_parents(user_id=user_id, limit=50)
        except Exception:
            logger.debug("Flags DB query failed; using memory only", exc_info=True)
            all_kb = self.knowledge_agent.search_all(user_id=user_id)[:50]
        # needs_verify: single-source knowledge without evolution links
        for kb in all_kb[:50]:
            # H-3 fix: use store API instead of reaching into private _conn
            evo_count = self.db.count_evolution_for(kb["id"])
            if evo_count == 0:
                age = self._freshness(kb)
                if age > 0.3:  # still fresh but unverified
                    flags.append({"type": "needs_verify", "memory_type": "knowledge",
                                  "memory_id": kb["id"], "content": kb["content"][:120]})
        # contradiction: pairwise Jaccard scan
        scan = all_kb[:30]
        for i in range(len(scan)):
            for j in range(i + 1, min(i + 10, len(scan))):
                a = scan[i]
                b = scan[j]
                sim = self._jaccard_similarity(a.get("content", ""), b.get("content", ""))
                if sim > 0.7 and self._detect_contradiction(a.get("content", ""), b.get("content", "")):
                    flags.append({"type": "contradiction", "memory_type": "knowledge",
                                  "memory_id": f"{a['id']} vs {b['id']}",
                                  "content": f"{a.get('content', '')[:50]} ... {b.get('content', '')[:50]}"})
        return flags

    _CONTRADICT_POS = ["use", "choose", "select", "recommend", "best", "optimal", "采用", "使用", "推荐"]
    _CONTRADICT_NEG = ["avoid", "not", "never", "wrong", "deprecated", "不要", "不应", "避免"]

    def _detect_contradiction(self, text_a: str, text_b: str) -> bool:
        """Heuristic polarity check: one text suggests using X, other suggests avoiding X."""
        a_l, b_l = text_a.lower(), text_b.lower()
        a_pos = any(w in a_l for w in self._CONTRADICT_POS)
        b_pos = any(w in b_l for w in self._CONTRADICT_POS)
        a_neg = any(w in a_l for w in self._CONTRADICT_NEG)
        b_neg = any(w in b_l for w in self._CONTRADICT_NEG)
        return (a_pos and b_neg) or (a_neg and b_pos)

    def _detect_knowledge_evolution(self, content: str, user_id: str, domain: str = "general",
                                    knowledge_id: str = "",
                                    origin_agent: str = "", origin_session_id: str = "",
                                    origin_turn: int = 0,
                                    project: str = None, profile: str = None):
        """Scan existing knowledge via Jaccard, classify relations, write evolution records.

        See core.agents.evolution_agent.KnowledgeEvolutionAgent.detect.
        """
        return self.evolution_agent.detect(
            content, user_id, domain, knowledge_id=knowledge_id,
            origin_agent=origin_agent, origin_session_id=origin_session_id,
            origin_turn=origin_turn, project=project, profile=profile)

    # ── P3-2: Entity extraction ────────────────────────

    def _extract_entities(self, content: str) -> List[Dict]:
        """Extract entities using LLM if available, keyword fallback otherwise.
        See core.agents.entity_agent.EntityAgent."""
        return self.entity_agent.extract(content)

    def _llm_extract_entities(self, llm, content: str) -> List[Dict]:
        """LLM entity extraction. See core.agents.entity_agent.EntityAgent."""
        return self.entity_agent._llm_extract(llm, content)

    def _keyword_extract_entities(self, content: str) -> List[Dict]:
        """Keyword entity fallback. See core.agents.entity_agent.EntityAgent."""
        return self.entity_agent._keyword_extract(content)

    # ── Autoreflection score (P4-2 in autoreflection absorption) ──

    def compute_autoreflection_score(self) -> tuple:
        """Return (score_0_to_4, diagnostics_block) based on the 4 criteria from
        Lewis (2026): situated awareness, architectural congruence,
        analysis-from-architecture, incorporation-and-expansion.

        This is a heuristic self-assessment — zero LLM cost — so the agent or
        the developer can see how far the system has progressed from
        'telemetry' to true 'autoreflection'.
        """
        score = 0
        lines: list[str] = []

        # 1. Situated awareness: does the system know it runs inside an agentic harness?
        ref_config = self.reflective.config if hasattr(self, 'reflective') else {}
        if ref_config and self._persistence_enabled:
            score += 1
            lines.append("  ✅ C1: situated awareness — persistence active, reflection configured")
        else:
            lines.append("  ❌ C1: situated awareness — persistence or reflection missing")

        # 2. Architectural congruence: does it have enough data to describe its own state?
        try:
            stats = self.db.get_memory_stats()
            # get_memory_stats() mixes per-type dicts with scalar growth keys
            # (knowledge_7d_growth, ...); iterating all values and calling .get
            # on an int raised AttributeError, silently disabling C2 forever.
            total_active = sum(s.get("active", 0) for s in stats.values()
                               if isinstance(s, dict))
            if total_active > 0:
                score += 1
                lines.append(f"  ✅ C2: architectural congruence — {total_active} active memory records")
            else:
                lines.append("  ❌ C2: architectural congruence — no active records")
        except Exception:
            lines.append("  ❌ C2: architectural congruence — DB unavailable")

        # 3. Analysis-from-architecture: do we have evidence that the system
        #    reasoned about its own state?  (proxied by: any reflection output)
        try:
            # H-3/W-3 fix: use the store API instead of reaching into private _conn
            ref_count = self.db.count_reflections()
            if ref_count > 0:
                score += 1
                lines.append(f"  ✅ C3: analysis-from-architecture — {ref_count} reflections recorded")
            else:
                lines.append("  ❌ C3: analysis-from-architecture — no reflection output")
        except Exception:
            lines.append("  ❌ C3: analysis-from-architecture — DB unavailable")

        # 4. Incorporation-and-expansion: have we incorporated external feedback?
        try:
            # (W-5) removed unused `cw` dead variable
            rl_updated = len(getattr(self.rl_optimizer, 'history', [])) > 0
            if rl_updated:
                score += 1
                lines.append(f"  ✅ C4: incorporation-and-expansion — RL weights active")
            else:
                lines.append("  ❌ C4: incorporation-and-expansion — no RL feedback loop")
        except Exception:
            lines.append("  ❌ C4: incorporation-and-expansion — RL unavailable")

        # Render a one-line summary
        if score <= 1:
            desc = "(telemetry only — not yet autoreflective)"
        elif score <= 2:
            desc = "(weak autoreflection — describe but not reason)"
        elif score <= 3:
            desc = "(approaching autoreflection — reasoning present, incorporation incomplete)"
        else:
            desc = "(autoreflective — all 4 criteria met)"

        summary = f"Autoreflection score: {score}/4 {desc}\n" + "\n".join(lines)
        return score, summary

    # ── Markdown Rendering (v1.2.9) ─────────────────────────────
    # Data extraction lives here; pure rendering lives in core/markdown_renderer.py.
    # _query_* methods extract structured data from the agent; export calls the renderer.

    def _query_archive_data(self, user_id: str, profile: str = "default"):
        """Build a MemoryArchive from the agent's current state."""
        from .markdown_renderer import MemoryArchive, KnowledgeRow, ExperienceRow, TaskRow
        from ._reflective_version import get_echomind_version

        # autoreflection
        try:
            score, summary = self.compute_autoreflection_score()
        except Exception:
            score, summary = 0, ""

        # user — V8-1: scope profile to avoid reading the default profile's
        # preferences/habits/history when an explicit profile was requested.
        u = self.user_agent.get(user_id, profile=profile)
        prefs = u.get("preferences", {}) if isinstance(u, dict) else {}
        habits = u.get("habits", {}) if isinstance(u, dict) else {}
        history = u.get("history", []) if isinstance(u, dict) else []

        # knowledge → KnowledgeRow list — V8-1: pass profile so the export
        # stays within the requested profile (was exporting every profile).
        from .provenance import envelope_from_record, format_origin_line
        knowledge: list = []
        # Full-export path: read every row/chunk from the DB (up to _load_limit)
        # so content outside the bounded hot mirror is still archived.
        try:
            items = self.db.load_knowledge_records(
                user_id=user_id, profile=profile, limit=self._load_limit)
            seen_ids = {item.get("id") for item in items}
            for mem in self.knowledge_agent.search_all(
                    user_id=user_id, profile=profile):
                if mem.get("id") not in seen_ids:
                    items.append(mem)
        except Exception:
            logger.debug("Archive export DB query failed; using memory only",
                         exc_info=True)
            items = self.knowledge_agent.search_all(user_id=user_id, profile=profile)
        for item in items:
            mode = item.get("metadata", {}).get("epistemic_mode", "")
            cog = item.get("metadata", {}).get("cognitive_pos", "")
            trust = item.get("metadata", {}).get("trust_score", 0.5)
            domain = (item.get("domain") or
                      item.get("metadata", {}).get("category", "general"))
            # V8-5: guard against non-numeric trust_score in raw metadata —
            # float("high") would crash the whole export. Fall back to 0.5.
            try:
                trust_f = float(trust) if trust else 0.5
            except (TypeError, ValueError):
                trust_f = 0.5
            # v1.2.14 provenance: rendered source prefix per row.
            env = envelope_from_record(item.get("metadata"))
            origin = format_origin_line(env, item.get("created_at", ""))
            knowledge.append(KnowledgeRow(
                content=item.get("content", "") or "",
                trust_score=trust_f,
                epistemic_mode=mode or "",
                cognitive_pos=cog or "",
                domain=domain or "general",
                origin_line=origin,
            ))

        # experience → ExperienceRow list
        # V8-2 fix: an empty task_context previously made find_similar_tasks
        # return [] (tokenize("") → [] → any() = False), so the experience
        # section was always empty. Let find_similar_tasks treat an empty
        # context as "enumerate all matching candidates". V8-1: pass profile.
        experience: list = []
        for e in self.experience_agent.find_similar_tasks(
            task_context="", task_type="", user_id=user_id, profile=profile,
            min_success_rate=0.0, limit=50,
        ):
            experience.append(ExperienceRow(
                summary=e.get("summary", "") or "",
                frequency=e.get("frequency", 1),
                success=bool(e.get("success")),
                origin_line=format_origin_line(
                    envelope_from_record(e.get("metadata")), e.get("created_at", "")),
            ))

        # tasks → TaskRow list — V8-1: filter by profile as well (the task
        # store carries a profile per entry; only export the requested one).
        tasks: list = [
            TaskRow(title=t.title, status=t.status,
                    origin_line=format_origin_line(
                        envelope_from_record(t.metadata)))
            for t in list(self.task_agent.store.values())
            if t.user_id == user_id and t.profile == profile
        ]

        # research — V8-1: scope papers to the requested user/profile
        # P2-3 fix (v1.2.14 review): each paper row carries a rendered source
        # line so the Origin column in the archive is populated.
        from types import SimpleNamespace
        papers: list = []
        for p in list(self.research_agent.papers.values()):
            if p.user_id == user_id and p.profile == profile:
                origin = format_origin_line(
                    envelope_from_record(p.metadata),
                    p.created_at.isoformat() if p.created_at else "")
                papers.append(SimpleNamespace(
                    **{**p.model_dump(), "origin_line": origin}))

        # stats — K2 fix: build header counts from the SAME profile-scoped data
        # that renders below. The previous get_memory_stats() reported GLOBAL
        # counts across every profile while the sections below are scoped to
        # this profile, making the header self-contradict for non-default
        # profiles. The archive presents current entries only, so lifecycle
        # state is collapsed to active (the health report uses get_memory_stats).
        stats = {
            "knowledge": {"active": len(knowledge), "stale": 0, "archived": 0},
            "experience": {"active": len(experience), "stale": 0, "archived": 0},
            "task": {"active": len(tasks), "stale": 0, "archived": 0},
            "paper": {"active": len(papers), "stale": 0, "archived": 0},
            "user": {"active": 1, "stale": 0, "archived": 0},
            "context": {"active": len(self.context_agent._sessions),
                        "stale": 0, "archived": 0},
        }

        # reflection — V8-3: filter by user_id so we never leak another
        # user's latest reflection into this archive. Reflections have no
        # profile column, so user_id is the only isolation dimension here.
        ref_conf = 0.0
        ref_insights = ""
        ref_knowledge = ""
        try:
            # V8-9: use the public store API (get_latest_reflection) instead of
            # reaching into the private _conn. It also scopes by user_id (V8-3).
            if self.is_persistence_enabled():
                row = self.db.get_latest_reflection(user_id)
                if row:
                    ref_conf = float(row.get("confidence") or 0.0)
                    ref_insights = row.get("key_insights") or ""
                    ref_knowledge = row.get("new_knowledge") or ""
        except Exception:
            pass

        return MemoryArchive(
            version=get_echomind_version(),
            generated_at=datetime.now(timezone.utc).isoformat(),
            autoreflection_score=score,
            autoreflection_summary=summary,
            stats=stats,
            user_prefs=prefs,
            user_habits=habits,
            user_history=history,
            knowledge=knowledge,
            experience=experience,
            tasks=tasks,
            papers=papers,
            reflection_confidence=ref_conf,
            reflection_insights=ref_insights,
            reflection_knowledge=ref_knowledge,
        )

    def export_memory_to_markdown(self, user_id: str, profile: str = "default") -> str:
        data = self._query_archive_data(user_id, profile)
        from .markdown_renderer import render_full_archive
        return render_full_archive(data)
