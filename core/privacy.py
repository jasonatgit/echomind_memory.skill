"""Secret redaction helpers for hook-captured transcripts (v1.3.2 / Phase 0).

Hook transcripts can contain credentials pasted into a prompt, echoed in a
tool output, or embedded in a command line. Captured transcripts are persisted
locally (session_transcripts) and may later flow into summarization/retrieval,
so secrets are scrubbed at capture time by default.

Design:
  * stdlib only, no external dependencies;
  * replace only the secret VALUE, keep surrounding structure/keys so the
    transcript remains useful for search and reflection;
  * conservative patterns — normal prose/code identifiers are not rewritten;
  * non-string inputs pass through unchanged (never raise).
"""

from __future__ import annotations

import re
from typing import Any, Dict, List

REDACTED = "[REDACTED]"

# Non-secret identifiers that contain "token"/"secret" as a substring are
# common in code/config dumps (LLM max_tokens, tokenizer names, counters...).
_NON_SECRET_KEY_SUFFIXES = (
    "max_tokens", "max_token", "input_tokens", "output_tokens",
    "prompt_tokens", "completion_tokens", "total_tokens", "token_count",
    "tokens_count", "tokenizer", "token_limit", "token_budget",
    "tokenizer_name", "tokenizer_path", "secret_scan", "secret_name",
)

_AUTH_RE = re.compile(
    r"(?i)\b(Authorization\s*[:=]\s*)(Bearer\s+|Basic\s+)?([A-Za-z0-9._\-+/=]{8,})")
_BEARER_RE = re.compile(r"(?i)\bBearer\s+([A-Za-z0-9._\-]{8,})")
_SK_RE = re.compile(r"\b(sk-[A-Za-z0-9_\-]{8,})\b")
_GH_RE = re.compile(r"\b(gh[pousr]_[A-Za-z0-9]{16,})\b")
_GH_PAT_RE = re.compile(r"\b(github_pat_[A-Za-z0-9_]{20,})\b")
_XOX_RE = re.compile(r"\b(xox[baprs]-[A-Za-z0-9\-]{10,})\b")
_AWS_RE = re.compile(r"\b(AKIA[0-9A-Z]{16})\b")
_JWT_RE = re.compile(
    r"\beyJ[A-Za-z0-9_\-]{6,}\.[A-Za-z0-9_\-]{6,}\.[A-Za-z0-9_\-]{6,}\b")
_URL_CRED_RE = re.compile(
    r"(?i)(\b[a-z][a-z0-9+.\-]*://[^/\s:@]+):([^/\s@]{2,})(@)")
_PEM_RE = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?"
    r"-----END [A-Z0-9 ]*PRIVATE KEY-----")
# JSON-object key/value pairs: "api_key": "value" or \"password\": \"value\"
_JSON_SECRET_RE = re.compile(
    r'(?i)((?:\\*)"(?:[A-Za-z0-9_\-]*(?:api[_\-]?key|secret|token|password|passwd|'
    r'access[_\-]?key|private[_\-]?key)[A-Za-z0-9_\-]*)\\*":\s*\\*)'
    r'(["\'])(.*?)(\\*)\2')
# key=value / key: value assignments for secret-like names
_KV_SECRET_RE = re.compile(
    r"(?i)\b([A-Za-z0-9_]*(?:api[_\-]?key|secret|token|password|passwd|"
    r"access[_\-]?key|private[_\-]?key)[A-Za-z0-9_]*\s*[:=]\s*)"
    r"(['\"]?)([^\s'\"`,;]{4,})\2")
# Quoted value possibly preceded by any number of backslashes (escaped JSON /
# nested JSON string): password=\"secret\" / \"password\": \"secret\".
_QUOTED_KV_RE = re.compile(
    r"(?i)\b([A-Za-z0-9_]*(?:api[_\-]?key|secret|token|password|passwd|"
    r"access[_\-]?key|private[_\-]?key)[A-Za-z0-9_]*\s*[:=]\s*)"
    r"(\\*)(['\"])([^\n]*?)\2\3")

_SIMPLE_PATTERNS = (
    (_PEM_RE, REDACTED),
    (_AUTH_RE, r"\1\2" + REDACTED),
    (_BEARER_RE, "Bearer " + REDACTED),
    (_SK_RE, REDACTED),
    (_GH_RE, REDACTED),
    (_GH_PAT_RE, REDACTED),
    (_XOX_RE, REDACTED),
    (_AWS_RE, REDACTED),
    (_JWT_RE, REDACTED),
    (_URL_CRED_RE, r"\1:" + REDACTED + r"\3"),
)


def _is_non_secret_key(key: str) -> bool:
    k = str(key or "").lower()
    return any(k.endswith(sfx) for sfx in _NON_SECRET_KEY_SUFFIXES)


def redact_secrets(text: str) -> str:
    """Return *text* with recognized secret values replaced by [REDACTED]."""
    if not isinstance(text, str) or not text:
        return text
    out = text
    for pattern, repl in _SIMPLE_PATTERNS:
        try:
            out = pattern.sub(repl, out)
        except Exception:
            continue
    try:
        def _json_sub(m: re.Match) -> str:
            prefix = m.group(1)
            key_part = prefix.strip().lstrip("\\")
            if '"' in key_part:
                key = key_part.split('"')[1].rstrip("\\")
            else:
                key = key_part.split(":")[0].strip().strip('"\\')
            if _is_non_secret_key(key):
                return m.group(0)
            quote, esc = m.group(2), m.group(4)
            return f"{prefix}{quote}{REDACTED}{esc}{quote}"
        out = _JSON_SECRET_RE.sub(_json_sub, out)
    except Exception:
        pass
    try:
        def _kv_sub(m: re.Match) -> str:
            key = m.group(1).split("=")[0].split(":")[0].strip().rstrip("='\"")
            if _is_non_secret_key(key):
                return m.group(0)
            return m.expand(r"\1\2" + REDACTED + r"\2")
        out = _KV_SECRET_RE.sub(_kv_sub, out)
    except Exception:
        pass
    try:
        def _quoted_kv_sub(m: re.Match) -> str:
            key = m.group(1).split("=")[0].split(":")[0].strip().rstrip("='\"\\")
            if _is_non_secret_key(key):
                return m.group(0)
            esc, quote, val = m.group(2), m.group(3), m.group(4)
            if len(val) < 4:
                return m.group(0)
            return f"{m.group(1)}{esc}{quote}{REDACTED}{esc}{quote}"
        out = _QUOTED_KV_RE.sub(_quoted_kv_sub, out)
    except Exception:
        pass
    return out


def _redact_value(value: Any) -> Any:
    if isinstance(value, str):
        return redact_secrets(value)
    if isinstance(value, list):
        return [_redact_value(v) for v in value]
    if isinstance(value, dict):
        return {k: _redact_value(v) for k, v in value.items()}
    return value


def redact_messages(messages: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Apply secret redaction to string fields of message dicts (shallow copy)."""
    if not isinstance(messages, list):
        return messages
    out: List[Dict[str, Any]] = []
    for msg in messages:
        if not isinstance(msg, dict):
            out.append(msg)
            continue
        new_msg = dict(msg)
        for field in ("content", "text", "tool_input", "input", "output",
                      "result", "arguments"):
            if field in new_msg and isinstance(new_msg[field], (str, dict, list)):
                new_msg[field] = _redact_value(new_msg[field])
        out.append(new_msg)
    return out
