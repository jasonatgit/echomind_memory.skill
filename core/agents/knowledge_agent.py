# EchoMind — Knowledge Memory Agent
# Fix: user_id filter uses entry.user_id, keyword match on all tokens, add inverted index

import logging
import re
import hashlib
from typing import Dict, List, Set

from ..scoring import parse_db_ts
from ..models.knowledge import KnowledgeEntry
from ..provenance import tags_match

logger = logging.getLogger("MemoryAgent")


class KnowledgeMemoryAgent:
    MAX_ITEMS = 5000

    def __init__(self, max_items: int = None):
        if max_items is not None:
            self.max_items = int(max_items)
        self.store: Dict[str, KnowledgeEntry] = {}
        self._content_index: Dict[int, str] = {}
        # Inverted index: {user_id → set(entry_ids)}
        self._user_index: Dict[str, Set[str]] = {}

    def _evict_oldest(self):
        limit = getattr(self, "max_items", self.MAX_ITEMS)
        if len(self.store) <= limit:
            return
        excess = len(self.store) - int(limit * 0.9)
        logger.warning(
            "knowledge eviction: store=%d > max_items=%d; evicting %d oldest",
            len(self.store), limit, excess)

        def _age(entry: KnowledgeEntry) -> float:
            meta = entry.metadata if isinstance(entry.metadata, dict) else {}
            timestamp = (entry.last_access_at or meta.get("last_access_at")
                         or meta.get("last_updated") or entry.created_at)
            parsed = parse_db_ts(timestamp)
            return parsed.timestamp() if parsed else float("-inf")

        oldest = sorted(self.store, key=lambda eid: _age(self.store[eid]))[:excess]
        for entry_id in oldest:
            self._remove_from_index(entry_id)
            entry = self.store.get(entry_id)
            if entry:
                # _content_index uses the tenant-scoped content hash (int) as
                # key, not entry_id (F5, v1.2.15).
                meta = entry.metadata if isinstance(entry.metadata, dict) else {}
                ch = self._tenant_content_hash(
                    self._entry_uid(entry), entry.content,
                    project=meta.get("project", ""), profile=meta.get("profile", ""))
                self._content_index.pop(ch, None)
            del self.store[entry_id]

    def _entry_uid(self, entry: KnowledgeEntry) -> str:
        return entry.user_id if entry.user_id else entry.metadata.get("user_id", "default")

    def _tenant_content_hash(self, user_id: str, content: str,
                             project: str = "", profile: str = "") -> int:
        """Content hash scoped by user + project + profile.

        Identical content in two projects/profiles is two independent documents;
        including the scope prevents the in-memory mirror from suppressing the
        second write after the DB path was made scope-aware (v1.3).
        """
        seed = (f"{user_id or 'default'}\x00{project or ''}\x00"
                f"{profile or ''}\x00{content}")
        return int(hashlib.md5(seed.encode()).hexdigest(), 16) % (2**63 - 1)

    @staticmethod
    def _entry_scope(entry: KnowledgeEntry) -> tuple[str, str]:
        meta = entry.metadata if isinstance(entry.metadata, dict) else {}
        return (str(meta.get("project", "") or ""),
                str(meta.get("profile", "") or ""))

    def _add_to_index(self, entry: KnowledgeEntry):
        uid = self._entry_uid(entry)
        self._user_index.setdefault(uid, set()).add(entry.id)

    def _remove_from_index(self, entry_id: str):
        for uid, ids in list(self._user_index.items()):
            ids.discard(entry_id)
            if not ids:
                del self._user_index[uid]

    def search(self, query: str, domain: str = None, user_id: str = None,
               project: str = None, session_id: str = None,
               tags: List[str] = None, top_k: int = 5,
               profile: str = None, tags_match_all: bool = False) -> List[Dict]:
        results = []
        # Use inverted index to quickly locate candidates. A real user's pool is
        # the UNION of their own entries and globally-shared ("default") ones —
        # the per-entry filter below explicitly admits `default`, so the index
        # pre-selection must not silently drop it (it previously did whenever
        # the user had any own entries).
        if user_id and (user_id in self._user_index or "default" in self._user_index):
            candidate_ids = (set(self._user_index.get(user_id, set()))
                             | set(self._user_index.get("default", set())))
            candidates = [self.store[eid] for eid in candidate_ids if eid in self.store]
        else:
            candidates = list(self.store.values())

        # Adaptive tokenizer driven by language profile config
        from ..lang_utils import detect_language, tokenize, get_stopwords
        lang = detect_language(query)
        stop_words = get_stopwords(lang)
        q_words = [w.lower() for w in tokenize(query, lang)
                   if w.lower() not in stop_words]
        if not q_words:
            q_words = [w for w in query.lower().split() if len(w) > 1][:3]

        for entry in candidates:
            # Filter conditions: only show entries owned by user or globally shared
            if user_id and entry.user_id not in (user_id, "default"):
                continue
            if project and entry.metadata.get("project") not in (project, None, ""):
                continue
            if profile and entry.metadata.get("profile") not in (profile, None, ""):
                continue
            # v1.2.21: session_id is intentionally NOT a filter. Knowledge is
            # long-term: a recall in a NEW session must still see entries that
            # were stored in earlier sessions (each store stamps its own
            # session id). The parameter stays for API compatibility and is
            # ignored here; context/task isolation is handled elsewhere.
            # v1.2.14: tags_match is case-insensitive (casefold) and supports
            # OR (default) / AND (tags_match_all) semantics; empty query tags
            # mean no filtering.
            if not tags_match(entry.metadata.get("tags"), tags, tags_match_all):
                continue

            # M3/P12: the previous hard domain filter dropped cross-domain but
            # relevant knowledge before it could be scored. retrieve_for_task()
            # calls this with the (often "general") research_domain, so any
            # domain-mismatched knowledge was silently excluded despite the
            # "always retrieve knowledge" intent. The scoring layer already
            # applies a soft domain_boost for same-domain items, so here we
            # fold domain match into relevance instead of dropping the entry.
            entry_domain = entry.metadata.get("category") or entry.metadata.get("domain") or ""
            domain_match = bool(domain) and domain != "general" and entry_domain == domain

            # Keyword match scoring
            meta_text = " ".join(
                str(v) for v in entry.metadata.values() if isinstance(v, str)
            )
            searchable = (entry.content + " " + meta_text).lower()

            if not q_words or not searchable:
                continue

            matched = sum(1 for w in q_words if w in searchable)
            if matched == 0:
                # Try exact substring match
                if query.lower() not in searchable:
                    continue
                relevance = 0.5
            else:
                relevance = min(0.5 + 0.1 * matched, 0.95)
                if query.lower() in entry.content.lower():
                    relevance = max(relevance, 0.85)
            if domain_match:
                relevance = min(relevance + 0.1, 0.98)

            results.append({"id": entry.id, "content": entry.content,
                            "metadata": entry.metadata, "relevance": relevance,
                            "created_at": entry.created_at.isoformat() if entry.created_at else "",
                            "last_access_at": entry.last_access_at or entry.metadata.get("last_access_at", ""),
                            "last_updated": entry.metadata.get("last_updated", ""),
                            "epistemic_mode": entry.metadata.get("epistemic_mode", ""),
                            "epistemic_detail": entry.metadata.get("epistemic_detail", ""),
                            "cognitive_pos": entry.metadata.get("cognitive_pos", "")})

        results.sort(key=lambda x: x.get("relevance", 0), reverse=True)
        return results[:top_k]

    def search_all(self, domain: str = None, project: str = None,
                   user_id: str = None, profile: str = None) -> List[Dict]:
        """Return all matching entries (no query matching), for use in compact_knowledge etc."""
        results = []
        # Materialize the values snapshot: a concurrent store()/add_document()
        # must never raise "dictionary changed size during iteration".
        for entry in list(self.store.values()):
            if user_id and entry.user_id not in (user_id, "default"):
                continue
            if project and entry.metadata.get("project") not in (project, None, ""):
                continue
            if profile and entry.metadata.get("profile") not in (profile, None, ""):
                continue
            if domain and entry.metadata.get("category") != domain:
                continue
            results.append({
                "id": entry.id, "content": entry.content,
                "metadata": entry.metadata,
                "domain": entry.metadata.get("category", "general"),
            })
        return results

    def find_procedures(self, domain: str = None, project: str = None,
                        user_id: str = None, limit: int = 5) -> List[Dict]:
        """Find procedural knowledge (how-to) entries."""
        results = []
        for entry in self.store.values():
            if user_id and entry.user_id not in (user_id, "default"):
                continue
            if project and entry.metadata.get("project") not in (project, None, ""):
                continue
            if domain and entry.metadata.get("category") != domain:
                continue
            etype = entry.metadata.get("entry_type", "fact")
            if etype != "procedure":
                continue
            results.append({
                "id": entry.id,
                "domain": entry.metadata.get("category", "general"),
                "content": entry.content,
                "prerequisites": entry.metadata.get("prerequisites", []),
                "output_template": entry.metadata.get("output_template", ""),
                "project": entry.metadata.get("project", "default"),
                "trust_score": entry.metadata.get("trust_score", 0.5),
            })
        return results[:limit]

    def add_document(self, content: str, metadata: Dict, entry_id: str = None) -> str:
        # F5 (v1.2.15 audit): dedup key is tenant-scoped — same content from
        # two users must NOT collapse into one entry.
        uid = metadata.get("user_id", "default")
        project = metadata.get("project", "")
        profile = metadata.get("profile", "")
        content_hash = self._tenant_content_hash(uid, content, project=project, profile=profile)
        if content_hash in self._content_index:
            existing_id = self._content_index[content_hash]
            existing_entry = self.store.get(existing_id)
            if existing_entry:
                existing_entry.metadata["access_count"] = (
                    existing_entry.metadata.get("access_count", 0) + 1
                )
                existing_entry.metadata["last_updated"] = metadata.get(
                    "last_updated", existing_entry.metadata.get("last_updated", "")
                )
                return existing_id
        # v1.3.2 (Phase 0): the tenant-scoped content hash already includes
        # user_id + project + profile + content. The legacy full-store scan
        # below was O(N) per write (O(N^2) for chunked ingestion); keep a
        # guarded fallback only when the hash index has no entry at all so
        # externally-injected store entries (tests/legacy) still dedup.
        if not self._content_index and self.store:
            for existing_id, existing_entry in list(self.store.items()):
                e_project, e_profile = self._entry_scope(existing_entry)
                if (existing_entry.content == content
                        and self._entry_uid(existing_entry) == uid
                        and e_project == project and e_profile == profile):
                    existing_entry.metadata["access_count"] = (
                        existing_entry.metadata.get("access_count", 0) + 1
                    )
                    existing_entry.metadata["last_updated"] = metadata.get(
                        "last_updated", existing_entry.metadata.get("last_updated", "")
                    )
                    self._content_index[content_hash] = existing_id
                    return existing_id
        entry = KnowledgeEntry(
            content=content, metadata=metadata,
            user_id=metadata.get("user_id", "default"))
        if entry_id:
            entry.id = entry_id
        self.store[entry.id] = entry
        self._content_index[content_hash] = entry.id
        self._add_to_index(entry)
        self._evict_oldest()
        return entry.id
