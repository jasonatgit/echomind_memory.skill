# EchoMind — Experience Memory Agent
# Fix: add inverted index for faster search

import logging
import hashlib
from typing import Dict, List, Optional, Set

from ..scoring import parse_db_ts
from ..models.experience import ExperienceEntry
from ..provenance import tags_match

logger = logging.getLogger("MemoryAgent")


class ExperienceMemoryAgent:
    MAX_ITEMS = 5000  # default; overridable per instance (v1.2.22)

    def __init__(self, max_items: int = None):
        if max_items is not None:
            self.max_items = int(max_items)
        self.store: Dict[str, ExperienceEntry] = {}
        self._summary_index: Dict[int, str] = {}
        # Inverted index
        self._user_index: Dict[str, Set[str]] = {}
        self._type_index: Dict[str, Set[str]] = {}

    def _evict_oldest(self):
        """LRU eviction: remove oldest 10% when over max_items."""
        limit = getattr(self, "max_items", self.MAX_ITEMS)
        if len(self.store) <= limit:
            return
        excess = len(self.store) - int(limit * 0.9)
        logger.warning(
            "%s eviction: store=%d > max_items=%d; evicting %d oldest",
            self.__class__.__name__, len(self.store), limit, excess)

        def _age(entry: ExperienceEntry) -> float:
            meta = entry.metadata if isinstance(entry.metadata, dict) else {}
            timestamp = (getattr(entry, "last_access_at", None)
                         or meta.get("last_access_at")
                         or meta.get("last_updated") or entry.created_at)
            parsed = parse_db_ts(timestamp)
            return parsed.timestamp() if parsed else float("-inf")

        evicted_keys = sorted(
            self.store, key=lambda entry_id: _age(self.store[entry_id]))[:excess]
        for k in evicted_keys:
            entry = self.store.get(k)
            if entry:
                # Remove from index
                self._user_index.get(entry.user_id, set()).discard(k)
                self._type_index.get(entry.task_type, set()).discard(k)
                # v1.2.20: also drop the summary-index entry. It used to keep
                # pointing at the evicted id (only the linear-scan fallback
                # masked it), so a re-store of the same summary took the stale
                # branch and returned an id no longer in the store.
                self._summary_index.pop(
                    int(hashlib.md5(
                        f"{entry.user_id}:{entry.summary}".encode()
                    ).hexdigest(), 16) % (2**63 - 1), None)
            del self.store[k]


    def _index_entry(self, entry: ExperienceEntry):
        self._user_index.setdefault(entry.user_id, set()).add(entry.id)
        self._type_index.setdefault(entry.task_type, set()).add(entry.id)

    def store_experience(self, user_id: str, task_id: str, task_type: str,
                        success: bool, steps: List[str], summary: str,
                        project: str = "default", session_id: str = "",
                        session_title: str = "", tags: List[str] = None,
                        profile: str = "default", entry_id: str = None,
                        origin_platform: str = None, origin_client: str = None,
                        envelope: Dict = None) -> str:
        summary_hash = int(hashlib.md5(f"{user_id}:{summary}".encode()).hexdigest(), 16) % (2**63 - 1)
        if summary_hash in self._summary_index:
            existing_id = self._summary_index[summary_hash]
            existing_entry = self.store.get(existing_id)
            if existing_entry and existing_entry.user_id == user_id and existing_entry.summary == summary:
                existing_entry.frequency += 1
                return existing_id
        # Fallback: linear scan for hash collisions
        for eid, entry in self.store.items():
            if entry.user_id == user_id and entry.summary == summary:
                self._summary_index[summary_hash] = eid
                entry.frequency += 1
                return eid
        entry = ExperienceEntry(
            user_id=user_id, task_id=task_id, task_type=task_type,
            success=success, steps_sequence=steps, summary=summary,
            project=project, session_id=session_id,
            session_title=session_title, tags=tags or [],
            profile=profile,
            # v1.2.14 provenance: keep the in-memory row consistent with the
            # DB origin_* columns; the full source envelope rides alongside so
            # exports and origin-filtered retrieval can self-describe.
            metadata={
                "origin_platform": origin_platform or "",
                "origin_client": origin_client or "",
                **({"envelope": envelope} if isinstance(envelope, dict) else {}),
            },
        )
        if entry_id:
            entry.id = entry_id
        self.store[entry.id] = entry
        self._summary_index[summary_hash] = entry.id
        self._index_entry(entry)
        self._evict_oldest()
        return entry.id

    def find_similar_tasks(self, task_context: str, task_type: str, user_id: Optional[str] = None,
                           project: str = None, session_id: str = None,
                           tags: List[str] = None,
                           min_success_rate: float = 0.7, limit: int = 3,
                           profile: str = None, tags_match_all: bool = False) -> List[Dict]:
        # Use inverted index to quickly locate candidates.
        # When user_id is given, ALWAYS restrict to that user's entries (even
        # if they have none yet -> empty set), otherwise the "no index match"
        # fallback to all entries leaks another user's experiences into this
        # user's candidate pool (memory.md export / memory.md profile privacy).
        candidate_ids = set(self.store.keys())
        if user_id:
            candidate_ids &= self._user_index.get(user_id, set())
        if task_type and task_type in self._type_index:
            candidate_ids &= self._type_index[task_type]

        similar = []
        for eid in candidate_ids:
            entry = self.store.get(eid)
            if not entry:
                continue
            if project and entry.project != project:
                continue
            if profile and entry.profile != profile:
                continue
            if session_id and entry.session_id != session_id:
                continue
            # v1.2.14: tags_match — case-insensitive, OR (default) / AND
            # (tags_match_all); empty query tags mean no filtering.
            if not tags_match(entry.tags, tags, tags_match_all):
                continue
            # Filter by min_success_rate: skip failed entries when threshold > 0.5
            if min_success_rate > 0.5 and not entry.success:
                continue
            from ..lang_utils import tokenize as adaptive_tokenize, detect_language
            # V8-2 fix: an empty task_context previously tokenized to [] so the
            # match was always False and find_similar_tasks() returned [] no
            # matter what was stored — the "enumerate all" use case (memory.md
            # export) silently produced nothing. Treat empty context as "match
            # all candidates" so callers can enumerate the user's experiences.
            q_tokens = adaptive_tokenize(task_context) if task_context else []
            lang = detect_language(task_context) if task_context else "en"
            n_take = 10 if lang == "zh" else 5
            match_ratio = 0.5  # default: no query (enumerate-all) → neutral relevance
            if not q_tokens:
                # V8-2 fix (preserved): an empty context means "enumerate all
                # candidates" (memory.md export path).
                matched = True
            else:
                # M4/P13: the zh tokenizer emits OVERLAPPING 2-3 char n-grams, so
                # a single bigram substring match (e.g. a common 2-char word)
                # matches nearly every summary → recall≈all, precision≈0. Require
                # 2 distinct n-grams to hit for zh; keep the looser "any word"
                # semantics for English/single-token queries. We count distinct
                # matching tokens (not occurrences) to avoid over-weighting one
                # repeated bigram.
                probe_tokens = [k for k in q_tokens[:n_take] if k]
                entry_lower = entry.summary.lower()
                matches = {k for k in probe_tokens if k in entry_lower}
                matched = len(matches) >= 2 if (lang == "zh" and len(probe_tokens) > 1) else bool(matches)
                # Audit (MED-9/R7): relevance should measure how much of the query
                # matched, NOT be a disguised frequency function. It previously
                # was min(0.9, 0.3+0.1*freq) — purely frequency-driven — so (a)
                # frequency was double-counted in _compute_importance (once via
                # relevance * weights["relevance"], once via freq_n *
                # weights["frequency"]), degrading the meaning of the relevance
                # weight, and (b) sorting by relevance was equivalent to sorting
                # by raw frequency, so the "higher-frequency task isn't starved"
                # comment described intent the code never implemented. Token
                # coverage (matched query tokens / query tokens) is the real
                # query-match signal; frequency stays counted only once (via
                # freq_n in _compute_importance).
                if probe_tokens:
                    match_ratio = len(matches) / len(probe_tokens)
            if matched:
                similar.append({
                    "id": entry.id, "summary": entry.summary,
                    "steps": entry.steps_sequence, "success": entry.success,
                    "frequency": entry.frequency,
                    "relevance": min(0.9, match_ratio),
                    # M-R4 fix: expose a domain/category so _diversify_top_k's
                    # _item_domain() can classify experiences and apply
                    # domain-level diversity. ExperienceEntry has no dedicated
                    # domain field; its task_type best describes the category.
                    "domain": entry.task_type or "",
                    "metadata": {
                        "domain": entry.task_type or "",
                        "trust_score": 0.5 if not entry.success else min(0.95, 0.7 + 0.05 * entry.frequency),
                        "tags": entry.tags if isinstance(entry.tags, list) else [],
                        # M-1 fix: propagate outcome so _compute_importance can
                        # apply the failed/completed multipliers (previously
                        # never wired, so _SCORE_FAILED/_COMPLETED were dead).
                        "task_status": "completed" if entry.success else "failed",
                        # v1.2.14 provenance: origin filters read these.
                        "origin_platform": entry.metadata.get("origin_platform", "")
                            if isinstance(entry.metadata, dict) else "",
                        "origin_client": entry.metadata.get("origin_client", "")
                            if isinstance(entry.metadata, dict) else "",
                        # v1.2.14 provenance: the full envelope for rendering.
                        "envelope": entry.metadata.get("envelope")
                            if isinstance(entry.metadata, dict) else None,
                    },
                    "created_at": entry.created_at.isoformat() if entry.created_at else "",
                    "last_access_at": entry.last_access_at.isoformat() if hasattr(entry, 'last_access_at') and entry.last_access_at else "",
                })
        # P4 + audit (MED-9/R7): rank by the genuine query-match relevance
        # (token coverage), so a "related but lower-frequency" task outranks an
        # unrelated hot task. Previously relevance was min(0.9, 0.3+0.1*freq) —
        # a pure frequency function — making this sort equivalent to raw
        # frequency and the anti-starvation intent unimplemented. It is now
        # match-based; frequency is counted separately (freq_n) downstream.
        similar.sort(key=lambda x: x["relevance"], reverse=True)
        return similar[:limit]
