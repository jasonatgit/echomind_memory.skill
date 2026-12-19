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

# Ordered: most specific patterns first.
_PATTERNS = [
    # PEM private key blocks
    (re.compile(
        r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?"
        r"-----END [A-Z0-9 ]*PRIVATE KEY-----"),
     REDACTED),
    # Authorization header / bearer tokens
    (re.compile(r"(?i)\b(Authorization\s*[:=]\s*)(Bearer\s+)?([A-Za-z0-9._\-]{8,})"),
     r"\1\2" + REDACTED),
    (re.compile(r"(?i)\bBearer\s+([A-Za-z0-9._\-]{8,})"),
     "Bearer " + REDACTED),
    # Common API key prefixes
    (re.compile(r"\b(sk-[A-Za-z0-9_\-]{8,})\b"), REDACTED),
    (re.compile(r"\b(gh[pousr]_[A-Za-z0-9]{16,})\b"), REDACTED),
    (re.compile(r"\b(github_pat_[A-Za-z0-9_]{20,})\b"), REDACTED),
    (re.compile(r"\b(xox[baprs]-[A-Za-z0-9\-]{10,})\b"), REDACTED),
    (re.compile(r"\b(AKIA[0-9A-Z]{16})\b"), REDACTED),
    # JWT (three dot-separated base64url segments)
    (re.compile(r"\beyJ[A-Za-z0-9_\-]{6,}\.[A-Za-z0-9_\-]{6,}\.[A-Za-z0-9_\-]{6,}\b"),
     REDACTED),
    # URL userinfo credentials: scheme://user:pass@host
    (re.compile(r"(?i)(\b[a-z][a-z0-9+.\-]*://[^/\s:@]+):([^/\s@]{2,})(@)"),
     r"\1:" + REDACTED + r"\3"),
    # key=value / key: value assignments for secret-like names
    (re.compile(
        r"(?i)\b([A-Za-z0-9_]*(?:api[_\-]?key|secret|token|password|passwd|"
        r"access[_\-]?key|private[_\-]?key)[A-Za-z0-9_]*\s*[:=]\s*)"
        r"(['\"]?)([^\s'\"`,;]{4,})\2"),
     r"\1\2" + REDACTED + r"\2"),
]


def redact_secrets(text: str) -> str:
    """Return *text* with recognized secret values replaced by [REDACTED]."""
    if not isinstance(text, str) or not text:
        return text
    out = text
    for pattern, repl in _PATTERNS:
        try:
            out = pattern.sub(repl, out)
        except Exception:
            continue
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
