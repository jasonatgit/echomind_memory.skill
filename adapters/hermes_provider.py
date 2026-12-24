# EchoMind Memory — Hermes MemoryProvider Adapter
# Hermes Agent v0.17.0 MemoryProvider interface
#
# Install: copy to ~/.hermes/plugins/echomind-memory/
# Activate: hermes config set memory.provider echomind

import json
import logging
import sys
import os
import random
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional
import requests  # Hermes bundled, zero new dependencies

# No ABC inheritance — Hermes discovers methods at runtime via getattr() / inspect.
# Compatible with Hermes v0.13.0+ without version-specific code.

# Ensure core module is importable
_skill_dir = os.path.dirname(os.path.abspath(__file__))
_pkg_dir = os.path.dirname(_skill_dir)
if _pkg_dir not in sys.path:
    sys.path.insert(0, _pkg_dir)

from core.memory_agent import MainMemoryAgent
from core.config_manager import get_config_manager
from core.injection_gate import decide_injection, log_injection_gate
from core.provenance import resolve_project_reference

# Hermes v0.23.1 memory-provider contract. Subclassing is optional for the
# default in-process loader (it accepts a plain register(ctx)/class), but it is
# required for `plugins.isolation: host` (the parent proxies the object as a
# MemoryProvider subclass) and gives us the optional hooks' defaults. Guard the
# import so EchoMind still loads when run outside Hermes (tests, standalone).
try:  # pragma: no cover - depends on the host environment
    from agent.memory_provider import (  # type: ignore
        MemoryProvider as _MemoryProviderBase,
        RecallStatus as _RecallStatus,
        spawn_context_thread as _spawn_context_thread,
    )
except Exception:  # pragma: no cover
    _MemoryProviderBase = object  # type: ignore
    _RecallStatus = None  # type: ignore
    _spawn_context_thread = None  # type: ignore

logger = logging.getLogger("EchomindProvider")


def _project_aliases() -> dict:
    try:
        return get_config_manager().get_project_aliases()
    except Exception:
        return {}

PLATFORM = "hermes"

def _default_user_id(cfg=None) -> str:
    """Configured default identity for entrypoints without an explicit
    user_id (v1.2.14 usage-path fix); falls back to "cli" when unset.

    v1.2.20: accepts the provider's per-instance ConfigManager so a
    multi-profile gateway resolves each profile's own default_user instead of
    the process-wide singleton (which another profile may have overwritten).
    """
    try:
        if cfg is None:
            from core.config_manager import get_config_manager
            cfg = get_config_manager()
        return cfg.get_top_level("default_user", "cli") or "cli"
    except Exception:
        return "cli"


class EchomindMemoryProvider(_MemoryProviderBase):
    """EchoMind Memory Provider — Hermes Agent loop deep integration

    Subclasses ``agent.memory_provider.MemoryProvider`` when available (Hermes
    v0.23.1); falls back to ``object`` so the module imports standalone.
    Hermes discovers methods at runtime, so the class is duck-typed either way.

    Hermes v0.23.1 MemoryProvider protocol:
      name() -> str
      is_available() -> bool
      initialize(session_id, **kwargs)
      system_prompt_block() -> str
      prefetch(query, *, session_id) -> str
      queue_prefetch(query, *, session_id)
      sync_turn(user_content, assistant_content, *, session_id, messages)
      get_tool_schemas() -> list[dict]
      handle_tool_call(tool_name, args, **kwargs) -> str
      shutdown()
      on_turn_start(turn_number, message, **kwargs)
      on_session_end(messages)
      on_session_switch(new_session_id, *, parent_session_id, reset, rewound, **kwargs)
      on_pre_compress(messages) -> str
      on_delegation(task, result, *, child_session_id, **kwargs)
      on_memory_write(action, target, content, metadata)
      get_config_schema() -> list[dict]
      save_config(values, hermes_home)
      backup_paths() -> list[str]
      get_config_schema() -> list[dict]
      save_config(values, hermes_home)

    Automatic invocation sequence (managed by Hermes run_agent.py):
    - before each turn: prefetch(query, session_id) → retrieve memory, inject system prompt
    - after each turn: sync_turn(user, assistant, session_id) → store current-turn conversation
    - after each turn: queue_prefetch(query, session_id) → queue for next-turn retrieval
    - session switch: on_session_switch(new_sid, ...) → Update session state
    - before compression: on_pre_compress(messages) → extract memories about to be compressed
    - session end: shutdown() → Persist + cleanup

    also exposes memory_search/memory_retrieve tools, LLM can call explicitly.
    """

    name = "echomind"
    # Best-effort (v1) pre-compress handoff; EchoMind stores the messages itself
    # in on_pre_compress, so the v2 fail-closed checkpoint is not declared.
    pre_compress_checkpoint_api_version = 1

    def __init__(self):
        self._agent: Optional[MainMemoryAgent] = None
        self._session_id: str = ""
        self._user_id: str = ""
        self._profile: str = "default"
        self._turn_count: int = 0
        self._context_buffer: List[Dict] = []
        self._skip_writes: bool = False  # non-primary context Skip write
        self._project_id: str = "default"
        self._session_title: str = ""
        self._detected_lang: str = "en"  # auto-detected from user content
        self._agent_identity: str = ""   # Hermes v0.17.0: profile name
        self._agent_workspace: str = ""  # Hermes v0.17.0: workspace name
        # v0.23.1 multiplexing: per-instance config (isolated runtime overrides)
        # and identity/recall bookkeeping. None of this is module/class state.
        self._cfg = None
        self._last_recall_count = 0
        self._turn_author: Optional[Dict[str, Any]] = None
        self._identity_extra: Dict[str, Any] = {}

    # ═══════════════════════════════════════════════════
    # Lifecycle
    # ═══════════════════════════════════════════════════

    def is_available(self) -> bool:
        """Check if available（no network required, local SQLite）"""
        return True

    def _derive_profile(self, hermes_home: str) -> str:
        """Extract profile name from hermes_home path, cross-platform compatible.

        Strategy (by priority):
        1. pathlib.Path.parts matches "profiles" segment (Linux/WSL/macOS)
        2. String match "/profiles/" (Unix path string)
        3. String match "\\profiles\\" or "\\profiles/" (Windows path string)
        4. Fallback "default"

        Supports:
        - Linux: /home/user/.hermes/profiles/weixin/plugins/echomind → weixin
        - Windows: C:\\Users\\user\\.hermes\\profiles\\weixin\\plugins\\echomind → weixin
        - WSL: /mnt/c/Users/user/.hermes/profiles/weixin/plugins/echomind → weixin
        - Default/no profile: → default
        """
        if not hermes_home:
            return "default"

        # Strategy 1: pathlib path parts match (Unix/WSL path)
        try:
            hermes_path = Path(hermes_home).resolve()
            parts = hermes_path.parts
            for i, part in enumerate(parts):
                if part == "profiles" and i + 1 < len(parts):
                    return parts[i + 1]
        except (IndexError, AttributeError, ValueError):
            pass

        # Strategy 2: Unix-style /profiles/ string match
        if "/profiles/" in hermes_home:
            return hermes_home.split("/profiles/")[-1].split("/")[0]

        # Strategy 3: Windows-style \\profiles\\ string match
        for sep in ("\\profiles\\", "\\profiles/"):
            if sep in hermes_home:
                return hermes_home.split(sep)[-1].split("\\")[0].split("/")[0]

        return "default"

    def initialize(self, session_id: str, **kwargs):
        """Hermes called on startup, connects SQLite + Load history on startup

        kwargs may contain: hermes_home, platform, agent_context, user_id etc.
        agent_context used to distinguish primary/subagent/cron/flush scenarios.

        Hermes v1.1.6+: auto-derive profile from hermes_home path.
        """
        # Non-primary context (subagent/cron/flush) — do not write to user memory
        agent_ctx = kwargs.get("agent_context", "primary")
        if agent_ctx != "primary":
            logger.info(
                "EchoMind: skipping initialize for non-primary context=%s session=%s",
                agent_ctx,
                session_id,
            )
            self._skip_writes = True
            self._session_id = session_id
            return

        self._skip_writes = False
        self._session_id = session_id

        # v1.2.20: initialize() may run again on the same provider instance
        # (host restart / session re-init). Close the previous agent first or
        # its SQLite connection and WAL handles leak for the process lifetime.
        if getattr(self, "_agent", None) is not None:
            try:
                self._agent.shutdown()
            except Exception:
                logger.debug("Previous EchoMind agent shutdown failed",
                             exc_info=True)
            self._agent = None

        # Per-instance ConfigManager, created BEFORE identity resolution so the
        # default user comes from THIS profile's config rather than the
        # process-wide singleton. Runtime overrides (LLM endpoint/api_key
        # synced from Hermes) also stay profile-local here.
        try:
            from core.config_manager import ConfigManager
            self._cfg = ConfigManager()
        except Exception:
            self._cfg = None

        # v1.2.14 usage-path fix: never fall back to session_id. Hermes may
        # omit user_id, and scoping to the per-session id created a new
        # memory identity for every session (10 fragmented identities were
        # found in the live DB). Fall back to the configured default user;
        # the source client is still recorded via provenance (origin_client).
        self._user_id = (str(kwargs.get("user_id") or "").strip()
                         or _default_user_id(self._cfg))
        # R3 fix: Hermes passes the active profile (分身) name via
        # agent_identity (agent_init.py:1312 get_active_profile_name()).
        # Prefer it as the memory-scoping profile so each Hermes persona is
        # isolated; _derive_profile(hermes_home) only serves as a fallback for
        # hosts that do not thread agent_identity (e.g. older Hermes versions,
        # where the default profile lives directly under ~/.hermes with no
        # "profiles" path segment and _derive_profile would return "default").
        agent_identity = kwargs.get("agent_identity", "")
        derived_profile = self._derive_profile(kwargs.get("hermes_home", ""))
        self._profile = agent_identity or derived_profile or "default"
        self._agent_identity = agent_identity
        self._agent_workspace = kwargs.get("agent_workspace", "default")
        # R3 fix: prefer an explicit project kwarg (real project path) when the
        # host supplies one; only fall back to agent_workspace (host may hardcode
        # "hermes") or "default". This lets Hermes share memory with DSH/Zcode by
        # project instead of writing everything under a fixed "hermes" project.
        explicit_project = kwargs.get("project", "")
        aliases = _project_aliases()
        if explicit_project and explicit_project != "default":
            self._project_id = resolve_project_reference(
                explicit_project, aliases=aliases, default="default")
        elif self._agent_workspace and self._agent_workspace != "default" and self._agent_workspace != "hermes":
            self._project_id = resolve_project_reference(
                self._agent_workspace, aliases=aliases, default="default")
        else:
            self._project_id = resolve_project_reference(
                "default", aliases=aliases, default="default")
        # v0.23.1 gateway identities: keep them as provenance only (never use
        # them to rebind the profile/tenant). Absent keys are simply omitted.
        self._identity_extra = {
            k: kwargs.get(k) for k in (
                "user_id_alt", "user_name", "chat_id", "chat_name",
                "chat_type", "thread_id", "gateway_session_key",
            ) if kwargs.get(k)
        }
        self._turn_count = 0
        self._context_buffer = []
        self._last_recall_count = 0
        self._turn_author = None

        self._agent = MainMemoryAgent(
            config_manager=self._cfg,
            thread_spawner=_spawn_context_thread,
        )
        self._agent.enable_persistence()
        if self._cfg is not None:
            try:
                self._cfg.on_reload(self._agent.refresh_config)
            except Exception:
                pass

        # Auto-sync LLM config from Hermes config.yaml
        # Inject as runtime overrides so user's explicit config takes priority
        self._sync_hermes_llm_config(**kwargs)

        logger.info(
            f"EchoMind Memory initialized: session={session_id}, "
            f"user={self._user_id}, profile={self._profile}, "
            f"project={self._project_id}, platform={PLATFORM}"
        )

    def shutdown(self):
        """Hermes called on exit"""
        if self._agent:
            # P0-1/P1-13 (v1.2.16 audit), P2-7 (v1.2.17 review): delegate to the
            # unified shutdown — flush pending reflection to its recorded
            # user+profile, join the in-flight thread bounded by the LLM retry
            # budget, then disable persistence. If no owner was recorded yet
            # (legacy path), record one as a best-effort attribution — but do
            # NOT mark a reflection as pending: doing so made every Hermes exit
            # fire an unrequested LLM reflection and burn the daily quota.
            if not self._agent._pending_reflection:
                self._agent._set_pending_owner(
                    self._user_id, getattr(self, "_profile", "default"),
                    platform=PLATFORM, project=self._project_id)
            try:
                self._agent.shutdown()
            except Exception:
                logging.getLogger("MemoryAgent").exception(
                    "EchoMind Memory shutdown failed")
                try:
                    self._agent.disable_persistence()
                except Exception:
                    pass
        logger.info("EchoMind Memory shutdown")

    def _sync_hermes_llm_config(self, **kwargs):
        """Read Hermes config.yaml and inject LLM settings as runtime overrides.

        Only syncs when EchoMind's own LLM endpoint is not explicitly configured
        (empty or set to the __HERMES_SYNCED__ marker).
        User's explicit config always takes priority.
        """
        try:
            from core.config_manager import get_config_manager
            # Prefer this provider instance's own ConfigManager so the synced
            # endpoint/api_key never leaks to another profile in the same process.
            cfg = self._cfg or get_config_manager()

            # Skip sync if user has explicitly configured an endpoint
            current_endpoint = cfg.get("llm", "endpoint", default="")
            if current_endpoint and current_endpoint != "__HERMES_SYNCED__":
                logger.debug("LLM auto-sync skipped: user-configured endpoint exists")
                return

            hermes_home = kwargs.get("hermes_home", "")
            if not hermes_home:
                import os
                hermes_home = os.environ.get("HERMES_HOME", os.path.expanduser("~/.hermes"))
            config_path = Path(hermes_home) / "config.yaml"
            if not config_path.exists():
                logger.debug("LLM auto-sync skipped: %s not found", config_path)
                return

            import yaml
            with open(config_path, encoding="utf-8") as f:
                hermes_conf = yaml.safe_load(f) or {}

            # v1.2.20: translate the ACTUAL Hermes v0.23.1 schema
            # (model.default / model.base_url / model.provider + providers.*)
            # and expand ${ENV} references. The old code read only
            # model.endpoint/base_url and model/default_model, so the canonical
            # `model.default` was never picked up and a ${VAR} base_url was
            # written verbatim — every LLM call then failed with MissingSchema
            # (3 retries × backoff) and reflection silently degraded.
            from core.hermes_llm_sync import parse_hermes_llm_config
            parsed = parse_hermes_llm_config(hermes_conf)
            if parsed is None:
                raw_model = hermes_conf.get("model")
                logger.warning(
                    "LLM auto-sync skipped: Hermes model config missing or "
                    "provider %r is not OpenAI-compatible",
                    raw_model.get("provider")
                    if isinstance(raw_model, dict) else None)
                return
            overrides, hermes_provider = parsed

            for k, v in overrides.items():
                cfg.set_runtime(k, v)

            # Rebuild THIS agent's client from the updated instance config.
            agent = self._agent
            if agent is not None:
                agent._llm_client = None
                agent._llm_client_built = False
            logger.info("LLM config synced from Hermes: provider=%s", hermes_provider)
        except Exception as e:
            # P3.3: LLM config is a key path — a failed sync means the Hermes
            # endpoint silently doesn't apply; make it observable.
            logger.warning("LLM config auto-sync failed: %s", e)

    # ═══════════════════════════════════════════════════
    # Core methods called automatically (agent_loop driven, 100% reliable)
    # ═══════════════════════════════════════════════════

    def system_prompt_block(self) -> str:
        """injected into system prompt static text of"""
        from core.lang_utils import get_prompt

        base = get_prompt("hermes_sysprompt", self._detected_lang)
        # Append real-time memory system diagnostics (autoreflection upgrade: telemetry→reasoning)
        try:
            if self._agent and self._agent._persistence_enabled:
                stats = self._agent.db.get_memory_stats()
                cw = self._agent.rl_optimizer.get_current_weights()
                diag = "\n\n## Your Memory System (EchoMind v" + \
                    self._agent.reflective.get_engine_status().get("engine", "?") + ")\n"
                diag += "You have a persistent memory with 6 types across SQLite tables.\n"
                diag += "- Knowledge: {active}/{stale}/{archived} | Experience: {exp_active}\n".format(
                    active=stats.get("knowledge", {}).get("active", 0),
                    stale=stats.get("knowledge", {}).get("stale", 0),
                    archived=stats.get("knowledge", {}).get("archived", 0),
                    exp_active=stats.get("experience", {}).get("active", 0),
                )
                diag += "- RL weights: rel={:.2f} rec={:.2f} freq={:.2f}\n".format(
                    cw.get("relevance", 0.5), cw.get("recency", 0.5), cw.get("frequency", 0.5),
                )
                diag += "- Knowledge evolution: " + (
                    "active" if stats.get("knowledge", {}).get("active", 0) > 0 else "inactive") + "\n"
                base += diag
        except Exception:
            pass  # diagnostics are best-effort; never break the agent loop
        return base

    def _injection_gate_cfg(self) -> dict:
        try:
            cfg = getattr(self._agent, "cfg", None)
            gate = cfg.get_section("retrieval").get("injection_gate", {}) if cfg else {}
            return gate if isinstance(gate, dict) else {}
        except Exception:
            return {}

    def prefetch(self, query: str, session_id: str) -> str:
        """Automatically called before each conversation turn — Retrieve relevant memories and inject into context

        Returns:
            Formatted memory text, injected into the current conversation's messages
        """
        if self._skip_writes or not self._agent:
            return ""
        if not str(query or "").strip():
            self._last_recall_count = 0
            return ""

        try:
            result = self._agent.retrieve_for_task(
                task_context=query,
                user_id=self._user_id,
                task_id=session_id,
                platform=PLATFORM,
                project=self._project_id,
                session_id=self._session_id,
                profile=self._profile,
            )
            decision = None
            try:
                decision = decide_injection(result, config=self._injection_gate_cfg())
                log_injection_gate(decision, client="hermes")
                if decision.action == "skip":
                    self._last_recall_count = 0
                    return ""
                records = decision.inject_records
            except Exception:
                logger.warning("injection gate failed; falling back to legacy prefetch",
                               exc_info=True)
                records = result.get("retrieved_memories", [])
            rendered = min(len(records or []), 5)
            self._last_recall_count = rendered
            formatted_result = {**result, "retrieved_memories": records}
            if decision is not None and decision.mode == "enforce" and decision.would_skip:
                # Partial gate: do not expose the original evidence block
                # (it can reference dropped records / claim abstention while
                # user records are still injected).
                formatted_result["evidence"] = {}
            return self._format_prefetch_context(formatted_result)
        except Exception as e:
            logger.error(f"prefetch error: {e}")
            return ""

    def queue_prefetch(self, query: str, session_id: str = "") -> None:
        """Queue background prefetch -- Hermes v0.13.0+ new interface.

        echomind prefetch is synchronous (local SQLite), no queue needed,
        but must exist for compatibility with MemoryProvider ABC.
        """
        pass

    # ── Correction signal detection ──

    _CORRECTION_KEYWORDS_ZH = ["不对", "错了", "不是这样", "更正", "改一下"]
    _CORRECTION_KEYWORDS_ZH_WEAK = ["应该是", "不对的"]
    _CORRECTION_KEYWORDS_EN = ["mistake", "incorrect", "not correct"]
    _CORRECTION_KEYWORDS_EN_WEAK = ["wrong", "actually", "instead", "should be"]
    _NEGATION_CONTEXT = ["not", "no", "n't", "不要", "不能", "不是"]

    def _detect_correction(self, user_content: str) -> bool:
        """Detect if user is correcting the agent's response.

        Two-tier detection:
        - Strong keywords always trigger (e.g. "mistake", "不对")
        - Weak keywords only trigger with context (sentence-start or negation nearby)
        """
        if not user_content:
            return False
        lower = user_content.lower()
        # Tier 1: strong keywords (always trigger)
        for kw in self._CORRECTION_KEYWORDS_ZH:
            if kw in user_content:
                return True
        for kw in self._CORRECTION_KEYWORDS_EN:
            if kw in lower:
                return True
        # Tier 2: weak keywords (require contextual evidence)
        for kw in self._CORRECTION_KEYWORDS_ZH_WEAK:
            if kw in user_content:
                # Check if near a negation word
                idx = user_content.find(kw)
                window = user_content[max(0, idx - 20):idx + len(kw) + 20]
                if any(neg in window for neg in self._NEGATION_CONTEXT):
                    return True
        for kw in self._CORRECTION_KEYWORDS_EN_WEAK:
            if kw in lower:
                idx = lower.find(kw)
                # Trigger if at sentence start (first 50 chars) or near negation
                if idx < 50:
                    return True
                window = lower[max(0, idx - 30):idx + len(kw) + 30]
                if any(neg in window for neg in self._NEGATION_CONTEXT):
                    return True
        return False

    def _redact_secrets_enabled(self) -> bool:
        try:
            cfg = getattr(self, "_cfg", None) or getattr(self._agent, "cfg", None)
            if cfg is None:
                from core.config_manager import get_config_manager
                cfg = get_config_manager()
            return bool(cfg.get("hooks", "redact_secrets", True))
        except Exception:
            return True

    def sync_turn(self, user_content: str, assistant_content: str, *,
                  session_id: str = "", messages: Optional[List[Dict]] = None,
                  turn_author: Optional[Dict[str, Any]] = None):
        """Automatically called after each conversation turn — store current turn to SQLite"""
        if self._skip_writes or not self._agent:
            return

        self._turn_count += 1
        if session_id:
            self._session_id = session_id

        # Detect language from user content for bilingual prompts
        if user_content:
            from core.lang_utils import detect_language

            self._detected_lang = detect_language(user_content)

        # Build context message list (use local var, don't shadow function parameter)
        ctx_messages = []
        if self._context_buffer:
            ctx_messages.extend(self._context_buffer)
            self._context_buffer = []
        ctx_messages.extend(
            [
                {"role": "user", "content": user_content},
                {"role": "assistant", "content": assistant_content},
            ]
        )
        if self._redact_secrets_enabled():
            try:
                from core.privacy import redact_messages
                ctx_messages = redact_messages(ctx_messages)
            except Exception:
                pass

        # O-3: Detect user correction signals for immediate reflection
        correction = self._detect_correction(user_content)

        try:
            ok = self._agent.store(
                user_id=self._user_id,
                task_id=f"{session_id}:turn{self._turn_count}",
                context=ctx_messages,
                task_status="completed",
                success=True,
                platform=PLATFORM,
                origin_client=PLATFORM,
                project=self._project_id,
                session_id=session_id,
                profile=self._profile,
                correction=correction,
                # Routine turns must not mint a knowledge entry from every
                # assistant reply; task/context/experience are still stored.
                extract_knowledge=False,
                author=turn_author or self._turn_author,
                identity_extra=self._identity_extra,
            )
            if ok:
                logger.debug(f"sync_turn: turn {self._turn_count} stored")
            else:
                logger.warning(f"sync_turn: turn {self._turn_count} store failed")
        except Exception as e:
            logger.error(f"sync_turn error: {e}")
            # cache to retry on next turn; guard against messages=None
            self._context_buffer = (messages or [])[-20:]  # keep recent 20 messages

    # ═══════════════════════════════════════════════════
    # LLM Tool definitions（Explicit invocation, supplementing auto-access）
    # ═══════════════════════════════════════════════════

    def get_tool_schemas(self) -> List[Dict]:
        """exposed to LLM tool definitions for"""
        from core.lang_utils import get_tool_descriptions

        td = get_tool_descriptions(self._detected_lang)
        return [
            {
                "name": "memory_search",
                "description": td.get(
                    "memory_search", "Search long-term memory for relevant content."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "query": {
                            "type": "string",
                            "description": "Search keywords or questions, e.g. 'Python web crawler'、'last week's architecture discussion'",
                        }
                    },
                    "required": ["query"],
                },
            },
            {
                "name": "memory_retrieve",
                "description": td.get(
                    "memory_retrieve", "Get the current user's complete memory profile."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "detail_level": {
                            "type": "string",
                            "enum": ["brief", "full"],
                            "default": "brief",
                            "description": "Detail level: brief=summary  full=full memory",
                        }
                    },
                },
            },
        ]

    def handle_tool_call(self, tool_name: str, args: Dict[str, Any], **kwargs) -> str:
        """Handle LLM Tools called explicitly.

        Hermes ABC Requires returning JSON string.
        """
        if not self._agent:
            return json.dumps({"error": "EchoMind Not initialized"}, ensure_ascii=False)

        try:
            if tool_name == "memory_search":
                result = self._search(args.get("query", ""))
                return json.dumps({"result": result}, ensure_ascii=False)
            elif tool_name == "memory_retrieve":
                result = self._retrieve(args.get("detail_level", "brief"))
                return json.dumps({"result": result}, ensure_ascii=False)
            else:
                return json.dumps(
                    {"error": f"Unknown tool: {tool_name}"}, ensure_ascii=False
                )
        except Exception as e:
            logger.error(f"handle_tool_call error: {e}")
            return json.dumps(
                {"error": f"Memory operation failed: {str(e)}"}, ensure_ascii=False
            )

    # ═══════════════════════════════════════════════════
    # Optional hooks（Hermes v0.13.0+ standard）
    # ═══════════════════════════════════════════════════

    def on_turn_start(self, turn_number: int, message: str, **kwargs):
        """Hook at the start of each turn（Can be used for preloading）"""
        self._turn_count = turn_number
        # v0.23.1: author trio names who wrote THIS turn (shared sessions carry
        # several participants). Keep it for provenance; never rebind identity.
        aid = kwargs.get("author_id")
        aname = kwargs.get("author_name")
        if aid or aname:
            self._turn_author = {
                "id": aid, "name": aname,
                "is_bot": bool(kwargs.get("author_is_bot")),
            }
        else:
            self._turn_author = None

    def on_session_end(self, messages: List[Dict]):
        """Hook at the end of a session.

        Store session summary to long-term memory.
        """
        if self._skip_writes or not self._agent or not messages:
            return
        try:
            # Save full transcript for session search
            if self._agent and getattr(self._agent, "_persistence_enabled", False):
                try:
                    # v1.3.2 (Phase 0): redact secrets before persisting the
                    # raw transcript (default on; configurable via hooks.redact_secrets).
                    _redact = self._redact_secrets_enabled()
                    _msgs = messages
                    if _redact:
                        from core.privacy import redact_messages
                        _msgs = redact_messages(messages)
                    self._agent.db.save_transcript(
                        self._session_id,
                        self._user_id,
                        _msgs,
                        project=self._project_id,
                        profile=self._profile,
                    )
                except Exception as ex:
                    logger.error(f"transcript save error: {ex}")
            # Filter to standard role/content messages only
            clean_messages = [
                {"role": m["role"], "content": m["content"]}
                for m in messages[-10:]
                if isinstance(m, dict) and "role" in m and "content" in m
            ]
            if self._redact_secrets_enabled() and clean_messages:
                from core.privacy import redact_messages
                clean_messages = redact_messages(clean_messages)
            if not clean_messages:
                return
            ok = self._agent.store(
                user_id=self._user_id,
                task_id=f"{self._session_id}:summary",
                context=clean_messages,
                task_status="session_end",
                success=True,
                platform=PLATFORM,
                origin_client=PLATFORM,
                project=self._project_id,
                session_id=self._session_id,
                profile=self._profile,
                correction=any(self._detect_correction(m.get("content", "")) for m in clean_messages if m.get("role") == "user"),
                author=self._turn_author,
                identity_extra=self._identity_extra,
            )
            if ok:
                logger.info("on_session_end: session summary stored")
            else:
                logger.warning("on_session_end: store failed")
        except Exception as e:
            logger.error(f"on_session_end error: {e}")

        # v1.1.0: Check if reflection should be triggered
        self._trigger_reflection_if_needed()

    def on_session_switch(
        self,
        new_session_id: str,
        parent_session_id: str = "",
        reset: bool = False,
        rewound: bool = False,  # Hermes v0.16.0+: True when /undo N truncates history
        **kwargs,
    ):
        """Called on session switch（Hermes v0.13.0+ New）。

        /resume, /branch, /reset, context Triggered by operations like compression.
        Update internal session_id state, ensuring subsequent writes use the correct session.

        Hermes v0.16.0+: rewound=True when /undo N truncates conversation history
        without changing session_id. Provider should invalidate caches.
        """
        try:
            # Flush pending reflection before switching context
            self._trigger_reflection_if_needed()

            if reset:
                # /new, /reset: Clear buffer
                self._context_buffer = []
                self._turn_count = 0
                # P2.8: a pending reflection scheduled for the OLD session must
                # not fire into the NEW session's context — clear it with the
                # rest of the per-session state.
                if self._agent:
                    self._agent.clear_pending_reflection()

            if rewound:
                # /undo N: Clear context cache and retry buffer
                self._context_buffer = []
                if self._agent:
                    self._agent.clear_context()
                logger.info(
                    "on_session_switch: rewound=True — context cache cleared for %s",
                    new_session_id,
                )

            self._session_id = new_session_id
            logger.info(
                "on_session_switch: new=%s parent=%s reset=%s rewound=%s",
                new_session_id,
                parent_session_id,
                reset,
                rewound,
            )
        except Exception as e:
            logger.error(f"on_session_switch failed: {e}")

    def on_pre_compress(self, messages: List[Dict[str, Any]]) -> str:
        """Called before context compression（Hermes v0.13.0+ New）。

        Extract retainable memories from messages before they are discarded.
        Return empty string to indicate no additional compression hints（Memory auto-stored）。
        """
        if self._skip_writes or not self._agent or not messages:
            return ""
        try:
            ctx = messages[-20:]
            if self._redact_secrets_enabled():
                from core.privacy import redact_messages
                ctx = redact_messages(ctx)
            # Store messages about to be compressed into long-term memory
            ok = self._agent.store(
                user_id=self._user_id,
                task_id=f"{self._session_id}:compress",
                context=ctx,
                task_status="compressed",
                project=self._project_id,
                session_id=self._session_id,
                success=True,
                platform=PLATFORM,
                origin_client=PLATFORM,
                profile=self._profile,
            )
            if ok:
                logger.debug(
                    "on_pre_compress: %d messages preserved", min(20, len(messages))
                )
            else:
                logger.warning("on_pre_compress: store failed")
        except Exception as e:
            logger.error(f"on_pre_compress error: {e}")
        return ""

    def on_delegation(
        self, task: str, result: str, child_session_id: str = "", **kwargs
    ):
        """Sub-agent completed callback (Hermes v0.13.0+).

        Store child agent task and result as experience.
        """
        if self._skip_writes or not self._agent:
            return
        try:
            delegation_ctx = [
                {"role": "user", "content": f"[Delegation Task]\n{task}"},
                {
                    "role": "assistant",
                    "content": f"[Delegation Result]\n{result[:2000]}",
                },
            ]
            if self._redact_secrets_enabled():
                from core.privacy import redact_messages
                delegation_ctx = redact_messages(delegation_ctx)
            ok = self._agent.store(
                user_id=self._user_id,
                task_id=f"{self._session_id}:delegation:{child_session_id}",
                context=delegation_ctx,
                task_status="delegated",
                success=True,
                platform=PLATFORM,
                origin_client=PLATFORM,
                project=self._project_id,
                session_id=self._session_id,
                profile=self._profile,
            )
            logger.debug("on_delegation: child=%s stored (ok=%s)", child_session_id, ok)
        except Exception as e:
            logger.error(f"on_delegation error: {e}")

    def _trigger_reflection_if_needed(self):
        """If store count reached threshold, trigger auto-reflection."""
        if not self._agent:
            return
        pending = getattr(self._agent, "_pending_reflection", False)
        if not pending:
            return
        self._agent.clear_pending_reflection()
        # C-M1/P14: keep the reflection scoped to this session's profile and
        # attributed to the actual platform rather than the hardcoded "http".
        self._agent._trigger_auto_reflection(
            self._user_id, profile=self._profile, platform=PLATFORM)

    def on_memory_write(
        self, action: str, target: str, content: str, metadata: Optional[Dict] = None
    ):
        """Mirror Hermes built-in memory write operations.

        Also parses natural language content to extract preferences and habits.
        """
        if self._skip_writes or not self._agent:
            return
        mirror = [
            {"role": "system", "content": f"[Memory {action}] target={target}"},
            {"role": "assistant", "content": content},
        ]
        try:
            if self._redact_secrets_enabled():
                from core.privacy import redact_messages
                mirror = redact_messages(mirror)
            ok = self._agent.store(
                user_id=self._user_id,
                task_id=f"{self._session_id}:memory:{action}",
                context=mirror,
                task_status="memory_mirror",
                success=True,
                platform=PLATFORM,
                origin_client=PLATFORM,
                project=self._project_id,
                session_id=self._session_id,
                profile=self._profile,
            )
            # Parse memory content for preferences and habits
            self._parse_memory_write(content, target)
            logger.info(
                "EchoMind: mirrored memory %s target=%s content_len=%d (ok=%s)",
                action,
                target,
                len(content),
                ok,
            )
        except Exception as e:
            logger.error(
                "EchoMind: on_memory_write failed action=%s target=%s: %s",
                action,
                target,
                e,
            )

    def _parse_memory_write(self, content: str, target: str):
        """Parse natural language memory content for preferences and habits."""
        if not self._agent or not content:
            return
        # 'key=value' syntax: "language=python" → preference
        if "=" in content:
            parts = content.split("=", 1)
            key = parts[0].strip().lower()
            val = parts[1].strip()
            self._agent.user_agent.update(
                self._user_id, "preferences",
                {key: val}, source="memory_tool", profile=self._profile,
            )
            logger.debug("Parsed preference from memory write: %s=%s", key, val)
        # Natural language patterns
        lower = content.lower()
        patterns = [
            (["like ", "prefer ", "喜欢", "偏好"], "preference"),
            (["always ", "usually ", "总是", "通常"], "habit"),
        ]
        for triggers, field in patterns:
            if any(t in lower for t in triggers):
                self._agent.user_agent.update(
                    self._user_id, field,
                    {"note": content[:200]}, source="memory_tool", profile=self._profile,
                )
                break

    # ═══════════════════════════════════════════════════
    # Hermes v0.17.0: Config schema, backup, and save
    # ═══════════════════════════════════════════════════

    def get_config_schema(self) -> List[Dict[str, Any]]:
        """Return config fields for 'hermes memory setup' wizard."""
        return [
            {
                "key": "db_path",
                "type": "text",
                "description": "SQLite database path for EchoMind memory storage",
                "default": "~/.echomind/memory.db",
                "required": False,
                "secret": False,
            },
            {
                "key": "api_key",
                "type": "text",
                "description": "API key for EchoMind HTTP API authentication",
                "required": False,
                "secret": True,
                "env_var": "ECHOMIND_API_KEY",
            },
        ]

    def save_config(self, values: Dict[str, Any], hermes_home: str) -> None:
        """Write config to the file EchoMind's server ACTUALLY loads.

        C-M2/P15: previously this wrote flat keys (`api_key`, `db_path`) to
        {hermes_home}/echomind/echomind_config.yaml, but ConfigManager only
        searches ./echomind_config.yaml, ~/.echomind/echomind_config.yaml and
        $ECHOMIND_CONFIG — so the wizard's saved API key was dead config and
        HTTP auth never got enabled. Now we write server.api_key into the real
        search path (same resolution as config_manager._resolve_config_path),
        merging into the existing file instead of clobbering it.
        """
        import os
        # Mirror config_manager._resolve_config_path() so we hit the same file
        # the server actually reads.
        cfg_path = os.environ.get("ECHOMIND_CONFIG")
        if cfg_path:
            config_file = Path(os.path.expanduser(cfg_path))
        else:
            config_file = Path(os.path.expanduser("~/.echomind/echomind_config.yaml"))
        try:
            import yaml
            existing = {}
            if config_file.exists():
                with open(config_file, encoding="utf-8") as f:
                    existing = yaml.safe_load(f) or {}
            server = dict(existing.get("server") or {})
            if not isinstance(server, dict):
                server = {}
            # Wizard returns flat keys: map api_key -> server.api_key
            if "api_key" in values:
                server["api_key"] = values["api_key"]
            existing["server"] = server
            # db_path lives under the db section, which is what
            # Core MainMemoryAgent actually reads (`db.path`). v1.2.20: a
            # legacy/scalar `db:` value made setdefault() return a str/None and
            # the subsequent item assignment raised — the outer handler then
            # dropped the WHOLE save, including the api_key just written above.
            if values.get("db_path"):
                db_section = existing.get("db")
                if not isinstance(db_section, dict):
                    db_section = {}
                db_section["path"] = values["db_path"]
                existing["db"] = db_section
            # The file carries server.api_key in clear text: create the
            # directory owner-only and write the file with 0600.
            config_file.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            fd = os.open(config_file, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                yaml.dump(existing, f, default_flow_style=False)
            try:
                os.chmod(config_file, 0o600)
            except OSError:
                pass
            logger.info("EchoMind config saved to %s", config_file)
        except ImportError:
            logger.warning("PyYAML not available, cannot save config")
        except Exception as e:
            logger.error("Failed to save EchoMind config: %s", e)

    def backup_paths(self) -> List[str]:
        """Return paths for 'hermes backup' to include EchoMind data."""
        import os
        db_path = "~/.echomind/memory.db"
        try:
            # v1.2.20: honour a customised db.path (hardcoding the legacy
            # location silently omitted the real database from backups).
            cfg = self._cfg
            if cfg is None:
                from core.config_manager import get_config_manager
                cfg = get_config_manager()
            configured = cfg.get("db", "path", default="")
            if configured:
                db_path = str(configured)
        except Exception:
            pass
        return [os.path.expanduser(db_path)]

    # ═══════════════════════════════════════════════════
    # Internal method
    # ═══════════════════════════════════════════════════

    def _search(self, query: str) -> str:
        """Execute memory search"""
        # v1.2.20: under a non-primary context (subagent/cron/flush) the
        # provider never initializes an agent or user id. Searching anyway
        # queried user "" and returned a misleading "No relevant memories".
        if self._skip_writes or not self._agent:
            return "Memory is unavailable in this context"
        if not query:
            return "Please provide search keywords"
        # M-5 fix: propagate project/session/profile scope like prefetch does,
        # otherwise search hits the default scope and returns memories from the
        # wrong project/profile, inconsistent with prefetch.
        result = self._agent.retrieve_for_task(
            task_context=query,
            user_id=self._user_id,
            task_id=self._session_id or None,
            platform=PLATFORM,
            project=self._project_id,
            session_id=self._session_id,
            profile=self._profile,
        )
        return self._format_search_result(result)

    def _retrieve(self, detail: str = "brief") -> str:
        """Get user memory profile"""
        if self._skip_writes or not self._agent:
            return "Memory is unavailable in this context"
        user_data = self._agent.user_agent.get(
            self._user_id, platform=PLATFORM, profile=self._profile)
        if detail == "brief":
            prefs = user_data.get("preferences", {})
            if not prefs:
                return "No user preference records yet"
            lines = [f"- {k}: {v}" for k, v in list(prefs.items())[:8]]
            return (
                "User preferences:\n" + "\n".join(lines)
                if lines
                else "No user preference records yet"
            )
        else:
            return json.dumps(user_data, indent=2, ensure_ascii=False, default=str)

    # ── Hermes v0.23.1 optional hooks ──────────────────────────

    def recall_status(self):
        """What the last prefetch injected (deterministic recall indicator)."""
        if _RecallStatus is None:
            return None
        n = int(self._last_recall_count or 0)
        if n <= 0:
            return None
        return _RecallStatus(provider_label="EchoMind", count=n)

    def identity_signature(self) -> Dict[str, Any]:
        """Identity values that must bust a cached gateway agent when changed.

        Read-only and cheap; called even on an uninitialized instance (the
        gateway memoizes one such instance). v1.2.20: every value used to come
        from instance state that is empty before initialize(), so the signature
        was a CONSTANT and the hook could never bust the cache. Read the
        config-derived values directly when no agent exists yet.
        """
        db_path = ""
        default_user = ""
        config_stamp = ""
        try:
            if self._agent is not None:
                db_path = str(self._agent.db.db_path)
            else:
                cfg = self._cfg
                if cfg is None:
                    from core.config_manager import ConfigManager
                    cfg = ConfigManager()
                    self._cfg = cfg
                db_path = str(cfg.get("db", "path", default="") or "")
                if db_path:
                    db_path = os.path.expanduser(db_path)
                default_user = str(cfg.get_top_level("default_user", "") or "")
                try:
                    # Editing the same config file must also invalidate the
                    # cached gateway agent (path alone would not change).
                    config_stamp = str(os.stat(cfg.config_path).st_mtime_ns)
                except (OSError, TypeError):
                    config_stamp = ""
        except Exception:
            db_path = ""
        sig = {
            "echomind.user_id": self._user_id or default_user or "",
            "echomind.profile": self._profile or "default",
            "echomind.project": self._project_id or "default",
            "echomind.db_path": db_path,
        }
        if config_stamp:
            sig["echomind.config_mtime"] = config_stamp
        if self._identity_extra:
            sig["echomind.identity"] = dict(self._identity_extra)
        return sig

    def unavailable_reason(self) -> str:
        """Hint shown when the provider is present but unavailable."""
        return ""

    @staticmethod
    def _format_evidence(result: Dict) -> str:
        evidence = result.get("evidence") if isinstance(result, dict) else None
        if not isinstance(evidence, dict) or not evidence:
            return ""
        support = evidence.get("support_ids") or []
        if isinstance(support, (list, tuple, set)):
            support_text = ",".join(str(x) for x in support[:8])
        else:
            support_text = str(support)
        try:
            suff = f"{float(evidence.get('sufficiency', 0.0)):.4f}"
        except (TypeError, ValueError):
            suff = "0.0000"
        return (f"Evidence: sufficiency={suff} "
                f"reason={evidence.get('reason', 'unknown')} "
                f"abstain_recommended={bool(evidence.get('abstain_recommended', False))} "
                f"support_ids={support_text}")

    def _format_prefetch_context(self, result: Dict) -> str:
        """Format retrieval results as compact markdown context injection.

        Token-efficient: max 5 memories, one-liner profile, <memory-context> wrapper.
        Compatible with Hermes v0.20+ build_memory_context_block.
        """
        memories = result.get("retrieved_memories", [])
        evidence_text = self._format_evidence(result)
        if not memories:
            return evidence_text

        lines = ["<memory-context>"]
        if evidence_text:
            lines += [evidence_text, ""]

        # One-liner user profile
        user_data = result.get("user", {})
        prefs = user_data.get("preferences", {}) if isinstance(user_data, dict) else {}
        pref_tags = []
        for k in ("response_style", "code_style", "language"):
            v = prefs.get(k)
            if v:
                pref_tags.append(v)
        if pref_tags:
            lines.append(f"**User** ({self._user_id}): {', '.join(pref_tags[:3])}")

        # Memory table — compact, 5 items max
        if memories:
            lines.append("")
            for mem in memories[:5]:
                source = mem.source.replace("_", " ").title()
                content = mem.content[:120].replace("\n", " ").replace("|", "\\|")
                trust = getattr(mem, 'trust_score', None) or 0.5
                lines.append(f"- [{source}][trust={trust:.2f}] {content}")

        lines.append("</memory-context>")
        return "\n".join(lines)

    def _format_search_result(self, result: Dict) -> str:
        """Format retrieval results as LLM friendly text"""
        memories = result.get("retrieved_memories", [])
        evidence_text = self._format_evidence(result)
        if not memories:
            return evidence_text or "No relevant memories found"

        lines = ["Found the following relevant memories:"]
        if evidence_text:
            lines += [evidence_text, ""]
        for i, mem in enumerate(memories[:8], 1):
            lines.append(f"{i}. [{mem.source}] {mem.content[:150]}")
        return "\n".join(lines)


# Hermes plugin Registration entry point
# Hermes will through importlib load this module and call register()
def register(ctx, **kwargs):
    provider = EchomindMemoryProvider()
    ctx.register_memory_provider(provider)
    logger.info("EchoMind Memory Provider registered for Hermes")

# v1.2.20: the module-level singleton helper (`_get_llm_client` /
# `_hermes_llm_fn`) was dead code since reflection moved to the per-agent
# client (MainMemoryAgent._get_llm_client). It was also the exact cross-profile
# leak this release removed, so it must not come back.

