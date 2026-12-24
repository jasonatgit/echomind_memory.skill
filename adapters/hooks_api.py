"""Client-side memory hooks (Claude Code, OpenCode) — server-side handlers.

Both clients run thin adapters that POST hook events here; this module owns the
actual work so the logic (identity mapping, recall formatting, idempotent
storage, caps, fail-open) lives in ONE place and is unit-testable without the
clients installed.

Design rules:
  * **Fail-open and bounded** — a memory hook never raises to the client. The
    HTTP routes answer with an empty hook response on any exception, and the
    client scripts cap their own waits (recall 2–3 s, store 10 s), so a broken
    or slow service costs at most that bound, never a failed turn.
  * **Idempotent** — Stop, SessionEnd and compaction may all report the same
    completed turn; a recent-window fingerprint (or the client's last-message-id
    turn key) plus ``context_exists()`` prevents duplicate rows without a schema
    change. A store that fails releases its dedupe marker so the turn can retry.
  * **Bounded** — injected context is capped (Claude Code's hard cap is 10k).
  * **Factual** — the block is written as stored facts, never as commands, to
    avoid tripping the client's prompt-injection defenses.
"""

import hashlib
import json
import logging
import os
import threading
from collections import OrderedDict
from typing import Any, Dict, List, Optional

from core.config_manager import get_config_manager
from core.context_block import format_memory_block, records_to_items
from core.injection_gate import decide_injection, log_injection_gate
from core.privacy import redact_messages, redact_secrets
from core.provenance import resolve_project_reference
from core.storage.sqlite_store import stable_memory_key

logger = logging.getLogger("EchoMind.Hooks")

MAX_CONTEXT_CHARS = 8000
MAX_TRANSCRIPT_MESSAGES = 30
MAX_MESSAGE_CHARS = 4000
TRANSCRIPT_TAIL_BYTES = 512 * 1024

_SEEN_MAX = 4096
_seen: "OrderedDict[str, bool]" = OrderedDict()
_seen_lock = threading.Lock()


# ── identity / config mapping ──────────────────────────────────────────────

def _default_user() -> str:
    try:
        return str(get_config_manager().get_top_level("default_user", "default")
                   or "default")
    except Exception:
        return "default"


def _default_project() -> str:
    try:
        return str(get_config_manager().get_top_level("default_project", "default")
                   or "default")
    except Exception:
        return "default"


def _hook_cfg(key: str, default: Any, agent=None) -> Any:
    try:
        manager = getattr(agent, "cfg", None) if agent is not None else None
        manager = manager or get_config_manager()
        value = manager.get("hooks", key, default=default)
        return default if value is None else value
    except Exception:
        return default


def _max_context_chars() -> int:
    try:
        return max(256, min(10000, int(_hook_cfg("max_context_chars", MAX_CONTEXT_CHARS))))
    except (TypeError, ValueError):
        return MAX_CONTEXT_CHARS


def _resolve_user(payload: Dict[str, Any]) -> str:
    explicit = str(payload.get("user_id") or "").strip()
    return (explicit or os.environ.get("ECHOMIND_HOOK_USER", "").strip()
            or _default_user())[:128]


def _resolve_profile(payload: Dict[str, Any]) -> str:
    return str(payload.get("profile")
               or os.environ.get("ECHOMIND_HOOK_PROFILE", "")
               or "default")[:64]


def _project_aliases() -> Dict[str, str]:
    try:
        return get_config_manager().get_project_aliases()
    except Exception:
        return {}


def _resolve_project(payload: Dict[str, Any]) -> str:
    aliases = _project_aliases()
    explicit = str(payload.get("project") or "").strip()
    if explicit:
        return resolve_project_reference(explicit, aliases=aliases)
    configured = str(_hook_cfg("project", "") or "").strip()
    if configured:
        return resolve_project_reference(configured, aliases=aliases)
    env_project = os.environ.get("ECHOMIND_HOOK_PROJECT", "").strip()
    if env_project:
        return resolve_project_reference(env_project, aliases=aliases)
    cwd = str(payload.get("cwd") or payload.get("directory") or "").strip()
    if cwd:
        resolved = resolve_project_reference(cwd, aliases=aliases)
        if resolved:
            return resolved
    return resolve_project_reference(_default_project(), aliases=aliases, default="default")


def _session_id(payload: Dict[str, Any], fallback: str) -> str:
    return str(payload.get("session_id") or "").strip()[:160] or fallback


# ── idempotency ────────────────────────────────────────────────────────────

def _seen_new(key: str) -> bool:
    """True the first time *key* is seen (bounded in-process LRU)."""
    with _seen_lock:
        if key in _seen:
            return False
        _seen[key] = True
        while len(_seen) > _SEEN_MAX:
            _seen.popitem(last=False)
        return True


def _seen_discard(key: str) -> None:
    """Release a reservation when the store did not actually happen."""
    with _seen_lock:
        _seen.pop(key, None)


def _fingerprint(messages: List[Dict[str, str]]) -> str:
    """Fingerprint of the completed turn.

    Hash a window of recent messages, not just the last assistant reply: two
    different turns can legitimately end with the same text ("Done.") and the
    old single-message fingerprint silently dropped the second one.
    """
    window = [m for m in messages[-8:] if isinstance(m, dict)]
    if not window:
        return ""
    h = hashlib.sha256()
    for msg in window:
        h.update((msg.get("role") or "").encode("utf-8", "replace"))
        h.update(b"\x00")
        h.update((msg.get("content") or "").encode("utf-8", "replace"))
        h.update(b"\x01")
    return h.hexdigest()[:16]


# ── transcript / message normalization ─────────────────────────────────────

def _safe_bool(value: Any, default: bool = False) -> bool:
    """Parse booleans without the ``bool("false") is True`` trap."""
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "on")
    return default


def _content_to_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        chunks = []
        for block in content:
            if isinstance(block, dict) and block.get("type") in ("text", "input_text"):
                text = block.get("text")
                if isinstance(text, str) and text.strip():
                    chunks.append(text)
        return "\n".join(chunks)
    return ""


def read_claude_transcript(path: Optional[str],
                           limit: int = MAX_TRANSCRIPT_MESSAGES) -> List[Dict[str, str]]:
    """Read the tail of a Claude Code JSONL transcript and keep user/assistant text.

    Tool results, system rows and tool-use blocks are dropped: they are large,
    frequently secret-bearing, and not durable user/assistant knowledge.
    """
    if not path or not os.path.isfile(path):
        return []
    try:
        with open(path, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            start = max(0, size - TRANSCRIPT_TAIL_BYTES)
            fh.seek(start)
            raw = fh.read().decode("utf-8", "replace")
        lines = raw.splitlines()
        if start > 0 and lines:
            lines = lines[1:]  # first line may be partial
        messages: List[Dict[str, str]] = []
        for line in lines:
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except (json.JSONDecodeError, ValueError):
                continue
            if not isinstance(obj, dict):
                continue
            # Subagent rows live in the same transcript file; they must not be
            # promoted into the main session's memory.
            if obj.get("isSidechain") is True:
                continue
            msg = obj.get("message") if isinstance(obj.get("message"), dict) else {}
            role = (msg.get("role") or obj.get("role")
                    or (obj.get("type") if obj.get("type") in ("user", "assistant") else ""))
            if role not in ("user", "assistant"):
                continue
            text = _content_to_text(msg.get("content") if msg else obj.get("content"))
            text = text.strip()
            if not text:
                continue
            messages.append({"role": role, "content": text[:MAX_MESSAGE_CHARS]})
        return messages[-limit:]
    except Exception as exc:  # pragma: no cover - filesystem edge cases
        logger.debug("read_claude_transcript failed: %s", exc)
        return []


def _summarize_tool_input(tool_input: Any) -> str:
    """Bounded, redacted one-line summary of a tool_use input block."""
    if isinstance(tool_input, str):
        text = tool_input
    else:
        try:
            text = json.dumps(tool_input, ensure_ascii=False)
        except Exception:
            text = str(tool_input)
    text = redact_secrets(text)
    text = " ".join(text.split())
    return text[:1000]


def read_claude_transcript_full(path: Optional[str],
                                limit: int = 200) -> List[Dict[str, str]]:
    """Read a Claude Code JSONL transcript including tool blocks (v1.3.2).

    Unlike read_claude_transcript (which keeps only user/assistant text for
    the per-turn pair), this keeps redacted tool_use / tool_result summaries
    so the captured session transcript reflects what the agent actually did.
    Sidechain (subagent) rows are skipped; output is bounded by *limit*.
    """
    if not path or not os.path.isfile(path):
        return []
    try:
        with open(path, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            start = max(0, size - TRANSCRIPT_TAIL_BYTES)
            fh.seek(start)
            raw = fh.read().decode("utf-8", "replace")
        lines = raw.splitlines()
        if start > 0 and lines:
            lines = lines[1:]
        messages: List[Dict[str, str]] = []
        for line in lines:
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except (json.JSONDecodeError, ValueError):
                continue
            if not isinstance(obj, dict) or obj.get("isSidechain") is True:
                continue
            msg = obj.get("message") if isinstance(obj.get("message"), dict) else {}
            role = (msg.get("role") or obj.get("role")
                    or (obj.get("type") if obj.get("type") in ("user", "assistant") else ""))
            content = msg.get("content") if msg else obj.get("content")
            if isinstance(content, list):
                for block in content:
                    if not isinstance(block, dict):
                        continue
                    btype = block.get("type")
                    if btype in ("text", "input_text"):
                        text = str(block.get("text") or "").strip()
                        text = redact_secrets(text).strip()
                        if text:
                            messages.append({"role": role or "user",
                                             "content": text[:MAX_MESSAGE_CHARS]})
                    elif btype == "tool_use":
                        name = str(block.get("name") or "tool")
                        summary = _summarize_tool_input(block.get("input"))
                        messages.append({
                            "role": "tool_call",
                            "content": f"[tool:{name}] {summary}"[:MAX_MESSAGE_CHARS],
                        })
                    elif btype == "tool_result":
                        res = block.get("content")
                        text = _content_to_text(res) if not isinstance(res, str) else res
                        text = redact_secrets(str(text or "")).strip()
                        if text:
                            messages.append({"role": "tool_result",
                                             "content": text[:MAX_MESSAGE_CHARS]})
            else:
                text = _content_to_text(content)
                text = redact_secrets(str(text or "")).strip()
                if text:
                    messages.append({"role": role or "user",
                                     "content": text[:MAX_MESSAGE_CHARS]})
        return messages[-limit:]
    except Exception as exc:
        logger.debug("read_claude_transcript_full failed: %s", exc)
        return []


def normalize_messages(raw: Any) -> List[Dict[str, str]]:
    """Normalize OpenCode/Claude message payloads to ``{role, content}`` dicts."""
    messages: List[Dict[str, str]] = []
    for item in raw or []:
        if not isinstance(item, dict):
            continue
        info = item.get("info") if isinstance(item.get("info"), dict) else {}
        role = item.get("role") or info.get("role")
        content = item.get("content")
        if content is None:
            parts = item.get("parts")
            if isinstance(parts, list):
                content = "\n".join(
                    p.get("text", "") for p in parts
                    if isinstance(p, dict) and p.get("type") == "text")
        if role not in ("user", "assistant"):
            continue
        if not isinstance(content, str) or not content.strip():
            continue
        messages.append({"role": role, "content": content.strip()[:MAX_MESSAGE_CHARS]})
    return messages[-MAX_TRANSCRIPT_MESSAGES:]


def _last_turn_pair(messages: List[Dict[str, str]]) -> List[Dict[str, str]]:
    """Trailing user+assistant pair of a transcript window (the completed turn).

    Claude Stop fires after EVERY turn and the transcript tail contains many
    earlier turns; storing the whole window would duplicate overlapping content
    into a new context row each turn. The pair is enough: earlier turns were
    already stored at their own Stop.
    """
    if not messages:
        return []
    last_a = None
    for i in range(len(messages) - 1, -1, -1):
        if messages[i].get("role") == "assistant":
            last_a = i
            break
    if last_a is None:
        return messages[-1:]
    last_u = None
    for i in range(last_a - 1, -1, -1):
        if messages[i].get("role") == "user":
            last_u = i
            break
    if last_u is None:
        return [messages[last_a]]
    return [messages[last_u], messages[last_a]]


# ── recall / briefing ──────────────────────────────────────────────────────

def _injection_gate_cfg(agent=None) -> dict:
    try:
        agent_cfg = getattr(agent, "cfg", None) if agent is not None else None
        manager = agent_cfg if agent_cfg is not None else get_config_manager()
        gate = manager.get_section("retrieval").get("injection_gate", {})
        return gate if isinstance(gate, dict) else {}
    except Exception:
        return {}


def _recall_block(agent, query: str, user_id: str, profile: str,
                  project: str, session_id: str, client: str) -> (str, int):
    # No query → no recall. Session start uses the dedicated briefing action;
    # an empty query would otherwise return a noisy "preferences: {}" record.
    if not str(query or "").strip():
        return "", 0
    try:
        result = agent.retrieve_for_task(
            task_context=query or "",
            user_id=user_id,
            # Empty platform: hook recalls are transport-agnostic. Ranking must
            # not apply the cross-origin soft penalty (origin_platform of rows
            # stored by ANY transport would otherwise be down-weighted 0.5).
            platform="",
            project=project,
            session_id=session_id,
            profile=profile,
            max_results=6,
        )
        try:
            try:
                gate_cfg = _injection_gate_cfg(agent)
            except TypeError:
                # Backward-compatible fallback for monkeypatched zero-arg stubs.
                gate_cfg = _injection_gate_cfg()
            decision = decide_injection(result, config=gate_cfg)
            log_injection_gate(decision, client=client)
            if decision.action == "skip":
                return "", 0
            records = decision.inject_records
        except Exception:
            logger.warning("injection gate failed; falling back to legacy recall",
                           exc_info=True)
            records = result.get("retrieved_memories", [])
        items = records_to_items(records)
        return format_memory_block(items, max_chars=_max_context_chars()), len(items)
    except Exception as exc:
        logger.warning("hook recall failed (%s): %s", client, exc)
        return "", 0


def _briefing_block(agent, user_id: str, profile: str, project: str) -> (str, int):
    try:
        items = agent.memory_briefing(user_id, profile=profile, project=project)
        return format_memory_block(items, max_chars=_max_context_chars()), len(items)
    except Exception as exc:
        logger.warning("hook briefing failed: %s", exc)
        return "", 0


# ── storage ────────────────────────────────────────────────────────────────

def _transcript_key(user_id: str, client: str, session_id: str) -> str:
    """Stable, tenant/client-scoped key for session_transcripts rows."""
    return stable_memory_key(user_id, f"{client}:{session_id}")


def _capture_transcript(agent, *, client: str, user_id: str, profile: str,
                        project: str, session_id: str,
                        messages: List[Dict[str, Any]]) -> int:
    """Persist a redacted full-transcript delta into session_transcripts.

    v1.3.2 (Phase 0): context_memory continues to carry the short per-turn
    pair for recall; the complete (redacted) transcript accumulates here so
    tool actions / diffs / full context survive and can be searched by FTS.
    Fail-open: any failure is logged and never blocks the hook response.
    """
    if not _safe_bool(_hook_cfg("capture_transcript", True, agent), True):
        return 0
    if not messages:
        return 0
    try:
        db = getattr(agent, "db", None)
        if db is None or not getattr(db, "_conn", None):
            return 0
        max_msgs = int(_hook_cfg("transcript_max_messages", 200, agent) or 200)
        do_redact = _safe_bool(_hook_cfg("redact_secrets", True, agent), True)
        cleaned: List[Dict[str, str]] = []
        for item in messages:
            if not isinstance(item, dict):
                continue
            role = str(item.get("role") or "").strip().lower()
            content = item.get("content")
            if content is None:
                content = ""
            if isinstance(content, (dict, list)):
                content = json.dumps(content, ensure_ascii=False)
            content = str(content)
            if not content.strip():
                continue
            if do_redact:
                content = redact_secrets(content)
            cleaned.append({"role": role or "user",
                            "content": content[:MAX_MESSAGE_CHARS]})
        if not cleaned:
            return 0
        tkey = _transcript_key(user_id, client, session_id)
        existing = []
        try:
            row = db._conn.execute(
                "SELECT messages FROM session_transcripts WHERE session_id=?",
                (tkey,)).fetchone()
            if row and row["messages"]:
                parsed = json.loads(row["messages"])
                if isinstance(parsed, list):
                    existing = parsed
        except Exception:
            existing = []
        # Merge by exact content sequence: if the incoming cleaned list equals
        # the stored list or extends it (common on Stop re-fire), append only
        # the delta instead of collapsing repeated short turns.
        existing_norm = [
            {"role": str(m.get("role", "")), "content": str(m.get("content", ""))}
            for m in existing if isinstance(m, dict)
        ]
        if existing_norm and cleaned[:len(existing_norm)] == existing_norm:
            merged = existing_norm + cleaned[len(existing_norm):]
        elif cleaned == existing_norm:
            merged = existing_norm
        else:
            # Incoming is a different/overlapping window: keep existing, then
            # append messages not already at the tail of existing (bounded
            # overlap scan), preserving legitimate repeated short messages.
            merged = list(existing_norm)
            max_overlap = min(len(merged), len(cleaned))
            for n in range(max_overlap, 0, -1):
                if merged[-n:] == cleaned[:n]:
                    merged.extend(cleaned[n:])
                    break
            else:
                merged.extend(cleaned)
        merged = merged[-max_msgs:]
        if existing_norm and merged == existing_norm:
            # Re-delivered identical transcript (Stop re-fire / idle): avoid
            # rewriting the row and re-indexing both FTS copies.
            return len(cleaned)
        db.save_transcript(
            tkey, user_id, merged, project=project, profile=profile,
            origin_platform=client, origin_client=client)
        return len(cleaned)
    except Exception as exc:
        logger.warning("hook transcript capture failed (%s): %s", client, exc)
        return 0


def _store_messages(agent, *, client: str, user_id: str, profile: str,
                    project: str, session_id: str,
                    messages: List[Dict[str, str]],
                    turn_key: Optional[str] = None,
                    extract_knowledge: bool = False) -> Dict[str, Any]:
    messages = normalize_messages(messages)
    if not messages:
        return {"status": "empty"}

    fingerprint = _fingerprint(messages)
    if not fingerprint:
        return {"status": "empty"}
    task_id = turn_key or f"{client}:{session_id}:{fingerprint}"
    ctx_key = stable_memory_key(user_id, task_id)

    # Persistent dedup (survives a process restart): the per-turn context row
    # is written by store() under this stable key.
    try:
        if agent.db.context_exists(ctx_key):
            return {"status": "duplicate"}
    except Exception:
        logger.debug("context_exists check failed", exc_info=True)

    seen_key = f"{client}:{user_id}:{ctx_key}"
    if not _seen_new(seen_key):
        return {"status": "duplicate"}

    try:
        do_redact = _safe_bool(_hook_cfg("redact_secrets", True, agent), True)
        store_messages = redact_messages(messages) if do_redact else messages
        ok = agent.store(
            user_id=user_id,
            task_id=task_id,
            context=store_messages,
            task_status="in_progress",
            success=False,
            # A hook-captured turn is not a curated experience, and the
            # assistant's own phrasing must not be mined as user preferences.
            generate_experience=False,
            infer_preferences=False,
            # Provenance: the origin_* columns carry the producing client
            # (claude-code/opencode); the transport columns stay accurate too.
            platform=client,
            origin_client=client,
            project=project,
            session_id=session_id,
            profile=profile,
            extract_knowledge=extract_knowledge,
        )
        if not ok:
            _seen_discard(seen_key)
            return {"status": "error"}
        return {"status": "stored"}
    except Exception as exc:
        # Release the reservation so SessionEnd/PreCompact (or an in-process
        # retry) can store the turn after a transient DB failure.
        _seen_discard(seen_key)
        logger.warning("hook store failed (%s): %s", client, exc)
        return {"status": "error"}


# ── Claude Code ────────────────────────────────────────────────────────────

def _claude_context(event: str, text: str) -> Dict[str, Any]:
    if not text:
        return {}
    return {"hookSpecificOutput": {
        "hookEventName": event,
        "additionalContext": text,
    }}


def handle_claude_hook(agent, payload: Dict[str, Any]) -> Dict[str, Any]:
    """Handle one Claude Code hook event; always returns hook-shaped JSON."""
    if not isinstance(payload, dict):
        return {}
    event = str(payload.get("hook_event_name") or "").strip()
    user_id = _resolve_user(payload)
    profile = _resolve_profile(payload)
    project = _resolve_project(payload)
    session_id = _session_id(payload, "claude-session")

    if event == "SessionStart":
        text, _n = _briefing_block(agent, user_id, profile, project)
        return _claude_context(event, text)

    if event == "UserPromptSubmit":
        text, _n = _recall_block(
            agent, str(payload.get("prompt") or ""), user_id, profile,
            project, session_id, "claude-code")
        return _claude_context(event, text)

    if event in ("Stop", "SessionEnd", "PreCompact", "SubagentStop"):
        # SubagentStop provides the subagent's own transcript; falling back to
        # the main one would just re-store the parent conversation.
        transcript = payload.get("transcript_path")
        if event == "SubagentStop":
            transcript = payload.get("agent_transcript_path") or transcript
        # Store only the completed turn (trailing user+assistant pair): the
        # full window overlaps every previously stored turn and would bloat
        # context_memory.
        messages = _last_turn_pair(read_claude_transcript(transcript))
        _store_messages(
            agent, client="claude-code", user_id=user_id, profile=profile,
            project=project, session_id=session_id, messages=messages,
            extract_knowledge=False)
        # v1.3.2 (Phase 0): capture the redacted full transcript increment
        # (including tool_use/tool_result summaries).
        try:
            full_msgs = read_claude_transcript_full(transcript, limit=200)
            if full_msgs:
                _capture_transcript(
                    agent, client="claude-code", user_id=user_id,
                    profile=profile, project=project, session_id=session_id,
                    messages=full_msgs)
        except Exception:
            logger.debug("claude transcript capture skipped", exc_info=True)
        return {}

    return {}


# ── OpenCode ───────────────────────────────────────────────────────────────

def handle_opencode_hook(agent, payload: Dict[str, Any]) -> Dict[str, Any]:
    """Handle one OpenCode plugin action (recall / briefing / store)."""
    if not isinstance(payload, dict):
        return {"context": "", "count": 0}
    action = str(payload.get("action") or "recall").strip().lower()
    user_id = _resolve_user(payload)
    profile = _resolve_profile(payload)
    project = _resolve_project(payload)
    session_id = _session_id(payload, "opencode-session")

    if action == "briefing":
        text, count = _briefing_block(agent, user_id, profile, project)
        return {"context": text, "count": count}

    if action == "recall":
        text, count = _recall_block(
            agent, str(payload.get("query") or ""), user_id, profile,
            project, session_id, "opencode")
        return {"context": text, "count": count}

    if action == "store":
        turn = str(payload.get("turn") or "").strip()[:128]
        turn_key = f"opencode:{session_id}:{turn}" if turn else None
        raw_messages = payload.get("messages") or []
        result = _store_messages(
            agent, client="opencode", user_id=user_id, profile=profile,
            project=project, session_id=session_id,
            messages=raw_messages,
            turn_key=turn_key,
            extract_knowledge=_safe_bool(payload.get("extract_knowledge", False)))
        # v1.3.2 (Phase 0): capture the redacted transcript increment too.
        try:
            if raw_messages:
                _capture_transcript(
                    agent, client="opencode", user_id=user_id,
                    profile=profile, project=project, session_id=session_id,
                    messages=normalize_messages(raw_messages))
        except Exception:
            logger.debug("opencode transcript capture skipped", exc_info=True)
        return result

    return {"context": "", "count": 0, "error": f"unknown action: {action}"}
