# echomind_memory.skill/core/llm_client.py
#
# Unified LLM client — supports OpenAI-compatible API endpoints.
# Replaces hardcoded localhost:9119 dependency with configurable endpoint.
# Also provides semantic scoring for memory retrieval (LLM-based, no embedding model).

import os
import threading
import re
import time
import random
import email.utils
import logging
from typing import List, Optional, Dict, Any

logger = logging.getLogger("LLMClient")


class LLMClient:
    """OpenAI-compatible LLM client for reflection and semantic search.

    Backward compatible with old llm.host/llm.port config:
      endpoint is auto-constructed as http://{host}:{port}/v1 when
      host and port are present but endpoint is not.
    """

    def __init__(self, config: dict):
        def _cfg_num(key, default, cast, floor=None, minimum=None):
            raw = config.get(key)
            if raw is None:
                return default
            try:
                val = cast(raw)
            except (TypeError, ValueError):
                return default
            if minimum is not None and val < minimum:
                val = minimum
            if floor is not None and val < floor:
                val = floor
            return val

        self._provider = config.get("provider", "openai_compatible")
        self._endpoint = self._resolve_endpoint(config)
        self._api_key = self._resolve_api_key(config)
        self._model = config.get("model", "local")
        self._temperature = config.get("temperature", 0.3)
        self._max_tokens = config.get("max_tokens", 1500)
        self._timeout = config.get("timeout", 60)
        self._semantic_model = config.get("semantic_model", "") or self._model
        self._semantic_temperature = config.get("semantic_temperature", 0)
        self._semantic_max_tokens = config.get("semantic_max_tokens", 4)
        # v1.3.2 (Phase 0): retry policy + circuit breaker. Explicit zeros are
        # honored (e.g. retry_max_sleep=0 / circuit_cooldown_s=0) instead of
        # being replaced by defaults via truthiness.
        self._retry_attempts = _cfg_num("retry_attempts", 3, int, minimum=1)
        self._retry_base_sleep = _cfg_num("retry_base_sleep", 0.5, float, minimum=0.0)
        self._retry_max_sleep = _cfg_num("retry_max_sleep", 30.0, float, minimum=0.0)
        self._circuit_fail_threshold = _cfg_num(
            "circuit_fail_threshold", 5, int, minimum=1)
        self._circuit_cooldown_s = _cfg_num(
            "circuit_cooldown_s", 30.0, float, minimum=0.0)
        self._consecutive_failures = 0
        self._circuit_open_until = 0.0

        self._available = self._provider != "none"
        if self._available:
            logger.info("LLM client: %s @ %s (model=%s)",
                        self._provider, self._endpoint, self._model)
        else:
            logger.info("LLM client: disabled (provider=none)")

    # ── internal helpers ──────────────────────────────────────────

    @staticmethod
    def _resolve_endpoint(config: dict) -> str:
        endpoint = config.get("endpoint") or ""
        if endpoint:
            # v1.2.20: expand a whole-value ${VAR} reference (the Hermes sync
            # path writes model.base_url verbatim; an unexpanded reference
            # produced "MissingSchema" and 3 wasted retries on every call).
            raw = str(endpoint).strip()
            try:
                from .config_manager import expand_env_value
                expanded = expand_env_value(raw, "")
            except Exception:
                expanded = raw
            # Keep the literal reference when the variable is unset: chat()
            # then fails fast with the actual value in the log, instead of
            # silently falling back to localhost and hitting the wrong service.
            endpoint = expanded or raw
        if endpoint:
            return endpoint.rstrip("/")
        host = config.get("host") or "localhost"
        port = config.get("port") or 9119
        return f"http://{host}:{port}/v1"

    @staticmethod
    def _resolve_api_key(config: dict) -> str:
        key = config.get("api_key", "")
        # v1.2.20: a YAML `api_key:` (null) used to raise TypeError inside
        # re.match; _get_llm_client swallowed it and disabled the LLM forever.
        if not isinstance(key, str):
            return ""
        key = key.strip()
        from .config_manager import expand_env_value, is_env_reference
        if is_env_reference(key):
            value = expand_env_value(key, "")
            if not value:
                logger.warning("LLM api_key references %s but it is empty", key)
            return str(value or "")
        return key

    @staticmethod
    def _parse_retry_after(value: Optional[str]) -> Optional[float]:
        """Parse an HTTP Retry-After header into seconds (int, float, or HTTP-date).

        Returns None when absent/unparseable. Negative values clamp to 0.
        """
        if not value:
            return None
        raw = str(value).strip()
        if not raw:
            return None
        try:
            secs = float(raw)
            return max(0.0, secs)
        except (TypeError, ValueError):
            pass
        try:
            dt = email.utils.parsedate_to_datetime(raw)
            if dt is None:
                return None
            import datetime as _dt
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=_dt.timezone.utc)
            now = _dt.datetime.now(_dt.timezone.utc)
            return max(0.0, (dt - now).total_seconds())
        except Exception:
            return None

    def _record_transient_failure(self):
        self._consecutive_failures += 1
        if self._consecutive_failures >= self._circuit_fail_threshold:
            self._circuit_open_until = time.monotonic() + self._circuit_cooldown_s
            logger.warning(
                "LLM circuit opened after %d consecutive failures (cooldown %.1fs)",
                self._consecutive_failures, self._circuit_cooldown_s,
            )

    def reset_runtime_state(self):
        """Clear circuit-breaker state (tests / config reload)."""
        self._consecutive_failures = 0
        self._circuit_open_until = 0.0

    @staticmethod
    def _parse_score(text: str) -> float:
        """Extract a 0-10 score from LLM response. Returns 0.0 on parse failure.

        Uses digit boundaries so an unrelated number (a year like "2024") is not
        mistaken for a score, and takes the FIRST standalone number ("8/10" →
        0.8) rather than a later one."""
        # v1.2.20: accept out-of-range decimals like "10.5" (clamped to 10 →
        # 1.0). The old `10(?:\.0+)?` alternative refused them, so the whole
        # score parsed as 0.0 — the worst possible value for a top answer.
        tokens = re.findall(
            r'(?<![\d.])(10(?:\.\d+)?|[0-9](?:\.\d+)?)(?![\d.])', text)
        if tokens:
            return min(max(float(tokens[0]), 0.0), 10.0) / 10.0
        return 0.0

    @property
    def available(self) -> bool:
        return self._available

    # ── public API ─────────────────────────────────────────────────

    def chat(self, prompt: str, **overrides) -> str:
        """Send a chat completion request. Returns response text or empty string.

        Overrides: model, temperature, max_tokens, timeout.
        Retries with exponential backoff (0.5s, 1s) on transient failures.
        """
        if not self._available:
            return ""
        # v1.2.20: fail fast on a non-http(s) endpoint (e.g. an unexpanded
        # ${VAR}) instead of retrying a guaranteed MissingSchema three times.
        if not re.match(r'^https?://', self._endpoint or ""):
            logger.warning("LLM endpoint is not an http(s) URL (%r); skipping call",
                           self._endpoint)
            return ""
        import requests
        headers = {"Content-Type": "application/json"}
        if self._api_key:
            headers["Authorization"] = f"Bearer {self._api_key}"

        # v1.3.2 (Phase 0): circuit breaker — fail fast while open. Once the
        # cooldown has elapsed, reset to half-open (clear failure counter) so a
        # single probe can succeed or reopen the circuit cleanly.
        now = time.monotonic()
        if self._circuit_open_until > 0:
            if now < self._circuit_open_until:
                logger.warning("LLM circuit open; failing fast (%.1fs remaining)",
                               self._circuit_open_until - now)
                return ""
            self._consecutive_failures = 0
            self._circuit_open_until = 0.0

        body = {
            "model": overrides.get("model", self._model),
            "messages": [{"role": "user", "content": prompt}],
            "temperature": overrides.get("temperature", self._temperature),
            "max_tokens": overrides.get("max_tokens", self._max_tokens),
        }

        permanent_4xx = {400, 401, 403, 404, 405, 409, 422}
        last_exc = None
        for attempt in range(self._retry_attempts):
            try:
                resp = requests.post(
                    f"{self._endpoint}/chat/completions",
                    json=body,
                    headers=headers,
                    timeout=overrides.get("timeout", self._timeout),
                )
                status = getattr(resp, "status_code", 200)
                # Permanent 4xx: retrying cannot help — stop immediately.
                if status in permanent_4xx:
                    logger.warning("LLM permanent HTTP %s; no retry", status)
                    self._record_transient_failure()
                    return ""
                if status == 429 or 500 <= status <= 599:
                    wait = self._parse_retry_after(
                        (getattr(resp, "headers", {}) or {}).get("Retry-After"))
                    if wait is None:
                        wait = min(self._retry_max_sleep,
                                   self._retry_base_sleep * (2 ** attempt))
                    wait = min(wait, self._retry_max_sleep)
                    self._record_transient_failure()
                    last_exc = f"HTTP {status}"
                    if attempt < self._retry_attempts - 1:
                        jitter = random.uniform(0, min(0.25, wait * 0.1))
                        time.sleep(wait + jitter)
                        logger.debug("LLM retry %d after HTTP %s (sleep %.2fs)",
                                     attempt + 1, status, wait + jitter)
                        continue
                    logger.warning("LLM chat failed after %d attempts: HTTP %s",
                                   attempt + 1, status)
                    return ""
                resp.raise_for_status()
                data = resp.json()
                self._consecutive_failures = 0
                try:
                    content = data["choices"][0]["message"]["content"]
                    if content is None or content.strip() == "":
                        reason = data.get("choices", [{}])[0].get("finish_reason", "?")
                        logger.warning("LLM returned empty content (finish_reason=%s)", reason)
                        return ""
                    return content
                except (KeyError, IndexError, TypeError):
                    logger.warning("LLM returned unexpected response format: %s", str(data)[:200])
                    return ""
            except requests.HTTPError as e:
                status = getattr(getattr(e, "response", None), "status_code", 0)
                if status in permanent_4xx:
                    logger.warning("LLM permanent HTTP %s; no retry", status)
                    self._record_transient_failure()
                    return ""
                last_exc = e
                self._record_transient_failure()
                if attempt < self._retry_attempts - 1:
                    wait = min(self._retry_max_sleep,
                               self._retry_base_sleep * (2 ** attempt))
                    time.sleep(wait + random.uniform(0, min(0.25, wait * 0.1)))
            except (requests.Timeout, requests.ConnectionError) as e:
                last_exc = e
                self._record_transient_failure()
                if attempt < self._retry_attempts - 1:
                    wait = min(self._retry_max_sleep,
                               self._retry_base_sleep * (2 ** attempt))
                    time.sleep(wait + random.uniform(0, min(0.25, wait * 0.1)))
                    logger.debug("LLM retry %d after: %s", attempt + 1, e)
            except Exception as e:
                # Non-network errors (JSON decode, etc.) are not retryable.
                logger.warning("LLM chat unexpected error: %s", e)
                return ""
        logger.warning("LLM chat failed after %d attempts: %s",
                       self._retry_attempts, last_exc)
        return ""

    def score(self, query: str, memory_text: str, lang: str = "en") -> float:
        """Semantic relevance score 0.0–1.0 between query and a memory item.

        Uses the LLM itself for semantic understanding — no embedding model needed.
        Falls back to 0.0 when LLM is unavailable.
        """
        if not self._available:
            return 0.0
        from .lang_utils import get_prompt
        prompt = get_prompt("score", lang, query=query, memory_text=memory_text[:500])
        if not prompt:
            return 0.0
        try:
            raw = self.chat(
                prompt,
                model=self._semantic_model,
                temperature=self._semantic_temperature,
                max_tokens=self._semantic_max_tokens,
            )
            return self._parse_score(raw)
        except Exception as e:
            logger.debug("Semantic score failed: %s", e)
            return 0.0

    def batch_score(self, query: str, items: List[Dict[str, Any]],
                    text_key: str = "content", lang: str = "en") -> List[float]:
        """Score multiple memory items against a query.

        Scores items in batches of 5 to avoid LLM output misalignment.
        Falls back to individual calls if batch format fails.
        Returns list of floats (0.0–1.0) in the same order as items.
        """
        if not self._available or not items:
            return [0.0] * len(items)

        batch_size = 5
        all_scores = []
        for start in range(0, len(items), batch_size):
            batch = items[start:start + batch_size]
            all_scores.extend(self._batch_score_inner(query, batch, text_key, lang))
        return all_scores

    def _batch_score_inner(self, query: str, items: List[Dict[str, Any]],
                           text_key: str = "content", lang: str = "en") -> List[float]:
        """Score a single batch of items (max 5)."""
        def _get_text(item, idx):
            if isinstance(item, dict):
                return str(item.get(text_key, ""))[:200]
            return str(item)[:200]
        items_text = "\n\n".join(
            f"[{i}] {_get_text(item, i)}"
            for i, item in enumerate(items)
        )
        from .lang_utils import get_prompt
        prompt = get_prompt("batch_score", lang, n=len(items),
                            query=query, items_text=items_text)
        if not prompt:
            return [0.0] * len(items)
        def _per_item():
            return [self.score(query, _get_text(item, i), lang)
                    for i, item in enumerate(items)]

        try:
            raw = self.chat(
                prompt,
                model=self._semantic_model,
                temperature=self._semantic_temperature,
                max_tokens=len(items) * 3 + 5,
            )
            # Prefer explicit labels. Models often echo the prompt's ``[0]``
            # prefixes; treating those as scores produced [0.0, 0.2, 0.1] for
            # a reply like "[0] 7 [1] 3 [2] 9".
            pairs = re.findall(
                r"\[(\d+)\]\s*[:=]?\s*([0-9]+(?:\.[0-9]+)?)", raw)
            if pairs:
                labeled = [None] * len(items)
                for idx_text, score_text in pairs:
                    idx = int(idx_text)
                    if 0 <= idx < len(items) and labeled[idx] is None:
                        labeled[idx] = min(max(float(score_text), 0.0), 10.0) / 10.0
                if all(score is not None for score in labeled):
                    return [float(score) for score in labeled]
                logger.warning(
                    "Batch semantic score label mismatch: expected=%d got=%d",
                    len(items), sum(score is not None for score in labeled))
                return _per_item()

            tokens = re.findall(
                r"(?<![\d.])(10(?:\.\d+)?|[0-9](?:\.\d+)?)(?![\d.])", raw)
            if len(tokens) >= len(items):
                return [min(max(float(token), 0.0), 10.0) / 10.0
                        for token in tokens[:len(items)]]

            logger.warning(
                "Batch semantic score count mismatch: expected=%d got=%d",
                len(items), len(tokens))
            return _per_item()
        except Exception as e:
            logger.debug("Batch semantic score failed, falling back: %s", e)
            return _per_item()


# ── module-level singleton ──────────────────────────────────────

_client_singleton: Optional[LLMClient] = None


_llm_client_lock = threading.Lock()

def new_llm_client(config: Optional[dict] = None) -> Optional[LLMClient]:
    """Build a NEW, non-singleton LLM client.

    Never mutates the process-wide singleton. Use this when several agents /
    profiles share one process (e.g. the Hermes gateway multiplexes profiles):
    each agent must own its client so one profile's endpoint/api_key can never
    leak into another's requests. Returns None when the LLM is disabled.
    """
    if config is None:
        from .config_manager import get_config_manager
        config = get_config_manager().get_section("llm")
    client = LLMClient(config)
    return client if client.available else None


def get_llm_client(config: Optional[dict] = None) -> Optional[LLMClient]:
    """Module-level singleton factory (legacy single-process path).

    With no ``config`` the shared, process-wide client is returned (created on
    first use). When ``config`` IS provided this returns a fresh, isolated
    client and deliberately does NOT replace the singleton — passing a config
    used to overwrite the shared client, which under a multi-profile gateway
    let one profile's LLM endpoint/api_key bleed into another's traffic.
    """
    global _client_singleton
    if config is not None:
        return new_llm_client(config)
    with _llm_client_lock:
        if _client_singleton is None:
            from .config_manager import get_config_manager
            _client_singleton = LLMClient(get_config_manager().get_section("llm"))
        result = _client_singleton
        return result if result and result.available else None


def reload_llm_client():
    """Force reinitialize LLM client singleton (call after config reload)."""
    global _client_singleton
    with _llm_client_lock:
        if _client_singleton is not None:
            _client_singleton = None