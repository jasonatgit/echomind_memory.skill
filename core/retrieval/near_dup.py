"""Near-duplicate candidate suppression v0 (v1.3.2 / Phase 0).

Problem (observed on Core9): BM25/FTS candidate generation ranks paraphrased
near-duplicates above the gold entry (near-dup misrank 0.5984 -> 0.8197 after
FTS landed). Candidate-level near-duplicate clustering collapses a paraphrase
cluster to one representative BEFORE the scoring/diversity stage, while never
touching genuinely distinct entries or distinct tenant scopes.

Design constraints:
  * stdlib only (reuses core.lang_novelty.jaccard_similarity);
  * deterministic: input order preserved by first occurrence; representative
    is chosen by an explicit, explainable priority (chunk-0 root, query term
    coverage, trust/importance, content length);
  * scope-safe: candidates with different (user_id, project, profile) are
    never collapsed together;
  * bounded: per-scope bucket comparisons are capped so a huge candidate list
    cannot degrade to O(N^2);
  * non-destructive: dropped ids are recorded on the representative as
    ``near_dup_ids`` for audit/tests; content is never rewritten.
"""

from __future__ import annotations

import hashlib
import re
from typing import Any, Dict, Iterable, List, Set

from ..lang_novelty import jaccard_similarity

_DEFAULT_SIMILARITY = 0.90
_STOP = {
    "the", "a", "an", "and", "or", "of", "to", "in", "on", "for", "with",
    "is", "are", "was", "were", "be", "been", "what", "which", "who", "when",
    "where", "why", "how", "this", "that", "these", "those", "it", "its",
}


def _tokens(text: str) -> List[str]:
    raw = str(text or "").lower()
    toks = [t for t in re.findall(r"[a-z0-9_]+|[\u4e00-\u9fff]", raw)
            if t not in _STOP or len(t) > 1]
    return toks


def simhash64(text: str) -> int:
    """64-bit SimHash over word/CJK-character shingles (deterministic)."""
    toks = _tokens(text)
    if not toks:
        return 0
    # 2-shingles when possible for stronger paraphrase locality.
    feats: Iterable[str]
    if len(toks) >= 2:
        feats = [f"{toks[i]} {toks[i + 1]}" for i in range(len(toks) - 1)]
    else:
        feats = toks
    vec = [0] * 64
    for feat in feats:
        h = int(hashlib.md5(feat.encode("utf-8")).hexdigest(), 16)
        for bit in range(64):
            if (h >> bit) & 1:
                vec[bit] += 1
            else:
                vec[bit] -= 1
    out = 0
    for bit in range(64):
        if vec[bit] >= 0:
            out |= (1 << bit)
    return out


def hamming_distance(a: int, b: int) -> int:
    return int(a ^ b).bit_count()


def _content_of(candidate: Any) -> str:
    if isinstance(candidate, dict):
        return str(candidate.get("content") or candidate.get("summary") or "")
    return str(candidate or "")


def _meta_of(candidate: Any) -> Dict[str, Any]:
    if not isinstance(candidate, dict):
        return {}
    meta = candidate.get("metadata")
    return meta if isinstance(meta, dict) else {}


def _id_of(candidate: Any) -> str:
    if not isinstance(candidate, dict):
        return ""
    meta = _meta_of(candidate)
    return str(candidate.get("id") or meta.get("id") or candidate.get("parent_id")
               or meta.get("parent_id") or "")


def _scope_of(candidate: Any) -> tuple[str, str, str]:
    if not isinstance(candidate, dict):
        return ("", "", "")
    meta = _meta_of(candidate)
    uid = str(candidate.get("user_id") or meta.get("user_id") or "")
    project = str(candidate.get("project") or meta.get("project") or "")
    profile = str(candidate.get("profile") or meta.get("profile") or "")
    return (uid, project, profile)


def _query_terms(query: str) -> Set[str]:
    q = str(query or "").lower()
    terms = {t for t in re.findall(r"[a-z0-9]{2,}", q) if t not in _STOP}
    for run in re.findall(r"[\u4e00-\u9fff]+", q):
        if len(run) >= 2:
            terms.update(run[i:i + 2] for i in range(len(run) - 1))
    return terms


def _query_coverage(content: str, qterms: Set[str]) -> float:
    if not qterms:
        return 0.0
    text = content.lower()
    hits = sum(1 for t in qterms if t in text)
    return hits / max(1, len(qterms))


def _representative_key(candidate: Any, qterms: Set[str]) -> tuple:
    meta = _meta_of(candidate)
    content = _content_of(candidate)
    chunk_index = meta.get("chunk_index")
    if chunk_index is None and isinstance(candidate, dict):
        chunk_index = candidate.get("chunk_index")
    try:
        chunk_rank = int(chunk_index) if chunk_index is not None else 0
    except (TypeError, ValueError):
        chunk_rank = 0
    # Prefer chunk-0/parent root first.
    parent_rank = 1 if chunk_rank == 0 else 0
    cov = _query_coverage(content, qterms)
    try:
        trust = float(meta.get("trust_score", candidate.get("trust_score", 0.0) if isinstance(candidate, dict) else 0.0) or 0.0)
    except (TypeError, ValueError):
        trust = 0.0
    return (parent_rank, round(cov, 4), round(trust, 4), len(content))


def collapse_near_duplicates(candidates: List[Any], *, query: str = "",
                             similarity_threshold: float = _DEFAULT_SIMILARITY,
                             max_buckets: int = 80) -> List[Any]:
    """Collapse near-duplicate candidates within each scope.

    Candidates within the same (user_id, project, profile) whose SimHash is
    close OR whose Jaccard similarity >= threshold are clustered. One
    representative per cluster survives; dropped ids are recorded in the
    representative's metadata under ``near_dup_ids`` (when the candidate is
    a dict). The output preserves the position of each cluster's earliest
    member.

    A threshold >= 1.0 (or empty input) disables collapsing entirely.
    """
    if not candidates:
        return []
    if similarity_threshold is None or float(similarity_threshold) >= 1.0:
        return list(candidates)
    thr = max(0.0, min(1.0, float(similarity_threshold)))
    # Hamming cutoff maps similarity ~ 1 - hamming/64.
    max_ham = min(12, max(1, int(round(64 * (1.0 - thr)))))
    qterms = _query_terms(query)

    # Group by scope preserving input order.
    scope_order: List[tuple] = []
    scopes: Dict[tuple, List[int]] = {}
    for idx, cand in enumerate(candidates):
        sc = _scope_of(cand)
        if sc not in scopes:
            scopes[sc] = []
            scope_order.append(sc)
        scopes[sc].append(idx)

    result: List[Any] = list(candidates)
    dropped: Set[int] = set()

    for sc in scope_order:
        idxs = scopes[sc]
        # Precompute simhash + normalized text per index.
        items = []
        for i in idxs:
            content = _content_of(candidates[i])
            text = content[:500]
            items.append((i, text, simhash64(content)))
        # Cluster via union-find over at most max_buckets leaders.
        parent = {i: i for i in idxs}

        def find(x):
            while parent[x] != x:
                parent[x] = parent[parent[x]]
                x = parent[x]
            return x

        def union(a, b):
            ra, rb = find(a), find(b)
            if ra != rb:
                parent[rb] = ra

        leaders: List[tuple] = []  # (idx, text, sh)
        for i, text, sh in items:
            matched = False
            for (li, ltext, lsh) in leaders:
                if not text or not ltext:
                    continue
                ham = hamming_distance(sh, lsh)
                close = ham <= max_ham
                if not close:
                    # Jaccard fallback catches short paraphrases SimHash misses.
                    if len(text) >= 20 and len(ltext) >= 20:
                        close = jaccard_similarity(text, ltext) >= thr
                if close:
                    union(li, i)
                    matched = True
                    break
            if not matched:
                leaders.append((i, text, sh))
                if len(leaders) >= max_buckets:
                    # Remaining candidates form their own singleton groups.
                    break

        # Group members; choose representative by explicit priority.
        groups: Dict[int, List[int]] = {}
        for i in idxs:
            groups.setdefault(find(i), []).append(i)
        for root, members in groups.items():
            if len(members) <= 1:
                continue
            rep = max(members, key=lambda j: _representative_key(candidates[j], qterms))
            dropped_ids = [_id_of(candidates[j]) for j in members if j != rep and _id_of(candidates[j])]
            for j in members:
                if j != rep:
                    dropped.add(j)
            if isinstance(candidates[rep], dict) and dropped_ids:
                meta = candidates[rep].get("metadata")
                if not isinstance(meta, dict):
                    meta = {}
                    candidates[rep]["metadata"] = meta
                existing = meta.get("near_dup_ids") or []
                if not isinstance(existing, list):
                    existing = []
                meta["near_dup_ids"] = existing + [x for x in dropped_ids if x not in existing]

    return [cand for idx, cand in enumerate(result) if idx not in dropped]
