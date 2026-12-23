#!/usr/bin/env python3
"""Deterministic Phase 0 retrieval-level evaluation (no LLM, no production DB)."""

import json
import tempfile
import time
from pathlib import Path

from core.memory_agent import MainMemoryAgent


CASES = [
    {"id": "s1", "token": "amber falcon", "derived_has_token": True},
    {"id": "s2", "token": "cobalt river", "derived_has_token": False},
    {"id": "s3", "token": "silver maple", "derived_has_token": True},
    {"id": "s4", "token": "copper harbor", "derived_has_token": False},
    {"id": "s5", "token": "velvet canyon", "derived_has_token": True},
    {"id": "s6", "token": "granite meadow", "derived_has_token": False},
    {"id": "s7", "token": "indigo summit", "derived_has_token": True},
    {"id": "s8", "token": "saffron harbor", "derived_has_token": False},
]


def _context_text(items):
    parts = []
    for item in items or []:
        if isinstance(item, dict):
            parts.append(str(item.get("content", "")))
        else:
            parts.append(str(getattr(item, "content", item)))
    return "\n".join(parts)


def run():
    with tempfile.TemporaryDirectory(prefix="echomind-phase0-eval-") as tmp:
        agent = MainMemoryAgent(db_path=str(Path(tmp) / "eval.db"))
        agent.enable_persistence()
        agent._retrieval_engine = "fts"
        try:
            for case in CASES:
                token = case["token"]
                messages = [
                    {"role": "user", "content": f"Record the decision token {token}."},
                    {"role": "assistant", "content": f"Confirmed: the release token is {token}."},
                ]
                agent.db.save_transcript(
                    case["id"], "eval_user", messages,
                    project="eval_p1", profile="default")
                summary = (f"Release decision token: {token}."
                           if case["derived_has_token"] else
                           "Release decision recorded for the project.")
                agent.db.save_knowledge(
                    f"k-{case['id']}", "general", summary,
                    user_id="eval_user", project="eval_p1", profile="default",
                    session_id=case["id"], tags=["eval"])

            agent.retrieve_for_task(
                "warmup", "eval_user", project="eval_p1",
                profile="default", max_results=1)
            agent.search_sessions(
                "warmup", "eval_user", project="eval_p1",
                profile="default", limit=1)

            results = []
            for case in CASES:
                token = case["token"]
                t0 = time.perf_counter()
                derived = agent.retrieve_for_task(
                    token, "eval_user", project="eval_p1",
                    profile="default", max_results=5)
                derived_latency = (time.perf_counter() - t0) * 1000.0
                derived_items = derived.get("raw_memory_sources", {}).get("knowledge", [])
                derived_text = _context_text(derived_items)
                derived_success = token in derived_text

                t0 = time.perf_counter()
                hits = agent.search_sessions(
                    token, "eval_user", project="eval_p1",
                    profile="default", limit=5)
                top_id = hits[0]["session_id"] if hits else ""
                read = agent.read_session(
                    top_id, "eval_user", project="eval_p1",
                    profile="default", offset=0, limit=20)
                raw_latency = (time.perf_counter() - t0) * 1000.0
                raw_text = _context_text((read or {}).get("messages", []))
                raw_success = bool(top_id == case["id"] and token in raw_text)

                hybrid_success = bool(derived_success or raw_success)
                results.append({
                    "id": case["id"],
                    "derived_success": derived_success,
                    "raw_success": raw_success,
                    "hybrid_success": hybrid_success,
                    "raw_top_session": top_id,
                    "derived_chars": len(derived_text),
                    "raw_chars": len(raw_text),
                    "derived_latency_ms": round(derived_latency, 3),
                    "raw_latency_ms": round(raw_latency, 3),
                })

            n = len(results)
            scope = {
                "wrong_user_list": len(agent.list_sessions(
                    "other_user", project="eval_p1", profile="default")),
                "wrong_project_list": len(agent.list_sessions(
                    "eval_user", project="eval_p2", profile="default")),
                "wrong_user_search": len(agent.search_sessions(
                    "amber falcon", "other_user", project="eval_p1",
                    profile="default")),
                "wrong_project_search": len(agent.search_sessions(
                    "amber falcon", "eval_user", project="eval_p2",
                    profile="default")),
            }
            out = {
                "cases": n,
                "derived_success_rate": sum(r["derived_success"] for r in results) / n,
                "raw_success_rate": sum(r["raw_success"] for r in results) / n,
                "hybrid_success_rate": sum(r["hybrid_success"] for r in results) / n,
                "raw_top1_session_accuracy": sum(
                    r["raw_top_session"] == r["id"] for r in results) / n,
                "avg_derived_chars": sum(r["derived_chars"] for r in results) / n,
                "avg_raw_chars": sum(r["raw_chars"] for r in results) / n,
                "avg_derived_latency_ms": round(
                    sum(r["derived_latency_ms"] for r in results) / n, 3),
                "avg_raw_latency_ms": round(
                    sum(r["raw_latency_ms"] for r in results) / n, 3),
                "scope_isolation_leaks": sum(scope.values()),
                "scope": scope,
                "detail": results,
            }
            print(json.dumps(out, ensure_ascii=False, indent=2))
        finally:
            try:
                agent.disable_persistence()
            except Exception:
                pass
            try:
                agent.db.close()
            except Exception:
                pass


if __name__ == "__main__":
    run()
