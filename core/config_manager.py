import copy
import os
import re
import threading
import yaml
import logging
from typing import Any, Dict, Optional

logger = logging.getLogger("ConfigManager")

_ENV_REF_RE = re.compile(r'^\$\{[A-Za-z_][A-Za-z0-9_]*\}$')


def expand_env_value(value: Any, default: str = "") -> Any:
    """Expand a whole-value ``${VAR}`` reference from the environment.

    Used for secrets such as ``server.api_key`` / ``llm.api_key`` so a config
    can reference an env var (``api_key: "${ECHOMIND_API_KEY}"``) instead of
    embedding the secret. Non-string values and strings that are not a single
    ``${VAR}`` reference are returned unchanged. An unset variable yields
    ``default``.
    """
    if not isinstance(value, str):
        return value
    stripped = value.strip()
    if not _ENV_REF_RE.match(stripped):
        return value
    return os.environ.get(stripped[2:-1], default)


def is_env_reference(value: Any) -> bool:
    """True if *value* is an entire ``${VAR}`` reference."""
    return isinstance(value, str) and bool(_ENV_REF_RE.match(value.strip()))


def _resolve_config_path(explicit_path: Optional[str] = None) -> str:
    if explicit_path:
        return os.path.expanduser(explicit_path)
    env_path = os.environ.get("ECHOMIND_CONFIG")
    if env_path:
        logger.info("Using config from ECHOMIND_CONFIG=%s", env_path)
        return os.path.expanduser(env_path)
    return os.path.expanduser("~/.echomind/echomind_config.yaml")


_SEARCH_PATHS = [
    "./echomind_config.yaml",
    "~/.echomind/echomind_config.yaml",
]


def _try_load_ext_params() -> dict:
    """Attempt to load supplementary engine parameters.

    Returns a dict of config overrides or empty dict.
    """

    try:
        from ._native_engine import _get_extra_params

        return _get_extra_params()
    except ImportError:
        return {}


def _load_bundled_yaml(resource_name: str) -> object:
    """Load a bundled YAML resource next to this module.

    P2-16 (v1.2.16 audit) + P2-1 (v1.2.17 review): the resources now live
    INSIDE ``core/`` and ship as package data, so the ``importlib.resources``
    lookup actually resolves in an installed wheel (previously the files sat at
    the repo root and the packaged lookup could never hit — pip installs
    silently got empty domain keywords / language profiles). The filesystem
    fallback covers a source checkout run without the package being importable.
    Returns the parsed value, or None on any failure.
    """
    import importlib.resources
    try:
        # Wheel / installed layout: the YAMLs ship inside the core package.
        ref = importlib.resources.files("core").joinpath(resource_name)
        if ref.is_file():
            with ref.open("r", encoding="utf-8") as f:
                return yaml.safe_load(f)
    except Exception:
        logger.debug("Bundled %s not found as package resource", resource_name)
    try:
        # Source checkout: the YAMLs sit NEXT TO this module (core/).
        _path = os.path.join(
            os.path.dirname(os.path.abspath(__file__)), resource_name)
        if os.path.isfile(_path):
            with open(_path, "r", encoding="utf-8") as f:
                return yaml.safe_load(f)
    except Exception:
        pass
    logger.debug("Failed to load bundled %s, using defaults", resource_name)
    return None


def _load_bundled_keywords() -> dict:
    """Load domain keywords from the bundled domain_keywords.yaml.
    Returns empty dict on any failure — domain detection proceeds gracefully.
    """
    data = _load_bundled_yaml("domain_keywords.yaml")
    return data if isinstance(data, dict) else {}


def _load_bundled_language_profiles() -> dict:
    """Load language profiles from the bundled language_profiles.yaml.
    This file is tracked in git and distributed to all users.
    Returns empty dict on any failure — language detection degrades gracefully.
    """
    data = _load_bundled_yaml("language_profiles.yaml")
    return data if isinstance(data, dict) else {}

FALLBACK_CONFIG = {
    # Identity fallback (v1.2.14 usage-path fix): when an entrypoint does
    # not receive an explicit user_id, memories are scoped to this user
    # instead of a per-session id or the shared "cli".
    "default_user": "default",
    "project_scope": {
        "aliases": {},
    },
    "rl": {
        "initial_weights": {
            "relevance": [0.30, 0.50],
            "recency": [0.15, 0.25],
            "frequency": [0.10, 0.20],
            "explicit_feedback": [0.10, 0.20],
            "trust_score": [0.05, 0.15],
        },
        "learning_rate": 0.07,
        "decay_factor": 0.97,
        "max_buffer_size": 50,
        "seed": None,
    },
"reflection": {
        "batch_size": [5, 12],
        "max_daily":  [5, 20],
        "min_records": 6,
        # Recuris absorption #4: paired bootstrap gate.
        # v1.3.2 (Phase 0): gate is honest about what is observable. When
        # enabled without real paired before/after samples it runs in
        # "shadow" mode (records verdict, never fakes a comparison or drops
        # the reflection); enforce requires gate_enforce=true AND a store
        # providing real paired samples.
        "gate_enabled": False,
        "gate_mode": "shadow",
        "gate_enforce": False,
        "gate_reg_cap": 1,
        "gate_n_boot": 3000,
        "min_confidence": 0.65,
    },
    "retrieval": {
        # NOTE: experience_min_success_rate_initial is a SWITCH, not a rate —
        # experience entries carry only success: bool. Values >0.5 drop failed
        # experiences (find_similar_tasks), which also makes the
        # _SCORE_FAILED_MULT branch unreachable; <=0.5 includes them.
        "experience_min_success_rate_initial": 0.7,
        "experience_limit": 5,
        # v1.2.22: per-agent in-memory mirror cap (legacy 5,000). Raise for
        # larger single-process deployments; DB-side retrieval lands in v1.3.
        "max_items": 20000,
        # v1.3: DB-side knowledge retrieval. "legacy" is a safe rollback.
        "engine": "fts",
        "evidence_threshold": 0.30,
        "injection_gate": {
            "mode": "shadow",
            "skip_reasons": ["no_match", "low_coverage", "stale_conflict"],
            "gate_sources": ["knowledge", "experience", "research", "notes"],
        },
        "research_top_k": 5,
        "context_limit": 2,
        # Deprecated since v1.2.13: unused — experience scoring no longer has
        # a constant recency term (freshness is the single recency lever).
        # "recency_multiplier": 0.5,
        "state_scan_limit": 1000,
        # v1.3 perf: lifecycle sweep is throttled per user on the read path.
        "state_sweep_interval_s": 60,
        # v1.3.2 (Phase 0): near-duplicate candidate suppression at retrieval.
        "near_dup": {
            "enabled": True,
            "similarity_threshold": 0.90,
        },
        # v1.3.2 (Phase 0): extend DB-side FTS beyond knowledge_memory.
        "fts_all_tables": True,
        "fts_trigram_enabled": True,
        "session_tools": {
            "enabled": False,
            "default_limit": 20,
            "max_limit": 100,
            "max_messages": 100,
            "max_chars_per_message": 2000,
            "max_total_chars": 16000,
        },
    },
    "storage": {
        # v1.2.22: startup mirror limit and knowledge content cap. The legacy
        # constants were 5,000 and 2,000; both are now configurable.
        "load_limit": 20000,
        "max_content_chars": 4000,
        "chunk_chars": 1500,
        "hot_cache_limit": 500,
        "hot_context_limit": 20,
    },
    "inference": {
        "min_occurrence": 2,
        "strategy": "keyword",
        "keywords": {
            "concise_response": ["brief", "concise"],
            "detailed_type": ["type hint", "Optional[str]"],
            "concise_code": ["concise", "no comments"],
        },
    },
    "topic_keywords": {},
    "llm": {
        "provider": "openai_compatible",
        "endpoint": "",
        "host": "",
        "port": 0,
        "api_key": "",
        "model": "local",
        "temperature": 0.3,
        "max_tokens": 1500,
        "timeout": 60,
        "semantic_model": "",
        "semantic_temperature": 0,
        "semantic_max_tokens": 4,
        # v1.3.2 (Phase 0): retry policy + circuit breaker.
        "retry_attempts": 3,
        "retry_base_sleep": 0.5,
        "retry_max_sleep": 30.0,
        "circuit_fail_threshold": 5,
        "circuit_cooldown_s": 30.0,
    },
    "hooks": {
        "max_context_chars": 8000,
        "project": "",
        # v1.3.2 (Phase 0): capture a redacted full-transcript delta.
        "capture_transcript": True,
        "redact_secrets": True,
        "transcript_max_messages": 200,
    },
    "server": {
        "host": "127.0.0.1",
        "port": 8005,
        "api_key": "",
        "cors_origins": ["http://localhost:8005"],
    },
    "domain": {
        "default": "general",
        "keywords": _load_bundled_keywords(),
    },
    "entities": {
        "technologies": [
            "python", "docker", "postgresql", "react", "node.js",
            "machine-learning", "microservices",
        ],
    },
    "language_profiles": _load_bundled_language_profiles(),
    "default_project": "default",
}


class ConfigManager:

    def __init__(
        self, config_path: Optional[str] = None, ext_params: Optional[dict] = None
    ):
        self._config_path = _resolve_config_path(config_path)
        self._ext_params = (
            ext_params if ext_params is not None else _try_load_ext_params()
        )
        # Precedence: an explicit ``config_path`` or ECHOMIND_CONFIG must win
        # over the default search locations. Previously the resolved path was
        # appended LAST, so a ./echomind_config.yaml or
        # ~/.echomind/echomind_config.yaml always shadowed it — ECHOMIND_CONFIG
        # was effectively ignored whenever either default file existed.
        explicit_or_env = (
            config_path is not None or bool(os.environ.get("ECHOMIND_CONFIG"))
        )
        if explicit_or_env:
            _resolved = os.path.expanduser(self._config_path)
            self._search_paths = [self._config_path] + [
                p for p in _SEARCH_PATHS
                if os.path.expanduser(p) != _resolved
            ]
        else:
            self._search_paths = _SEARCH_PATHS.copy()
            self._search_paths.append(self._config_path)
        self._yaml_cache: dict = {}
        self._runtime_overrides: dict = {}
        self._active_path: Optional[str] = None
        self._observers: list = []
        self._load_config()

    def _load_config(self):
        for path_candidate in self._search_paths:
            full_path = os.path.expanduser(path_candidate)
            if not os.path.exists(full_path):
                continue
            try:
                with open(full_path, "r", encoding="utf-8") as f:
                    data = yaml.safe_load(f)
                self._active_path = full_path
                self._yaml_cache = data or {}
                self._validate_config()
                logger.info("Config loaded from: %s", full_path)
                return
            except (yaml.YAMLError, OSError) as e:
                logger.warning(
                    "Config parse error (%s): %s, trying next path", full_path, e
                )
                continue
        logger.info("No valid config found, using FALLBACK_CONFIG")
        self._active_path = None
        self._yaml_cache = {}

    def _validate_config(self):
        """Lightweight schema validation for critical config values.

        Invalid values are recorded and reverted to FALLBACK_CONFIG defaults at
        read time (P2.6) — the user's YAML data itself is never mutated (the
        old form ``del sec_data[key]`` edited the cache reference, so the
        user's value was unrecoverable until reload).

        Schema: {section.key: (expected_type, validator_fn)}
        """
        schema = {
            "server.port": (int, lambda v: v > 0 and v < 65536),
            "reflection.max_daily": (int, lambda v: v > 0),
            "reflection.batch_size": (int, lambda v: v > 0),
            "reflection.min_records": (int, lambda v: v > 0),
            "rl.learning_rate": (float, lambda v: 0 < v < 1),
            "rl.decay_factor": (float, lambda v: 0 < v < 1),
            "rl.max_buffer_size": (int, lambda v: v > 0),
            "retrieval.max_items": (int, lambda v: v > 0),
            "storage.load_limit": (int, lambda v: v > 0),
            "storage.max_content_chars": (int, lambda v: v >= 256),
            "storage.chunk_chars": (int, lambda v: v >= 256),
            "storage.hot_cache_limit": (int, lambda v: v > 0),
            "storage.hot_context_limit": (int, lambda v: v > 0),
            "retrieval.state_sweep_interval_s": (int, lambda v: v >= 0),
            "retrieval.evidence_threshold": (float, lambda v: 0.0 <= v <= 1.0),
            "llm.retry_attempts": (int, lambda v: v >= 1),
            "llm.retry_base_sleep": (float, lambda v: v >= 0),
            "llm.retry_max_sleep": (float, lambda v: v >= 0),
            "llm.circuit_fail_threshold": (int, lambda v: v >= 1),
            "llm.circuit_cooldown_s": (float, lambda v: v >= 0),
            "reflection.min_confidence": (float, lambda v: 0.0 <= v <= 1.0),
            "hooks.transcript_max_messages": (int, lambda v: v > 0),
        }
        self._invalid_keys = set()
        for section_key, (expected_type, validator) in schema.items():
            sec, key = section_key.split(".", 1)
            sec_data = self._yaml_cache.get(sec, {})
            if not isinstance(sec_data, dict):
                continue
            val = sec_data.get(key)
            if val is None:
                continue
            # Type check
            if not isinstance(val, expected_type):
                if isinstance(val, (list, tuple)):
                    # P2.6: list/tuple range configs still get their ELEMENTS
                    # validated (previously any list bypassed the range check,
                    # so reflection.max_daily: [-5, -1] produced a negative
                    # daily limit and silently disabled reflection).
                    if any(not (isinstance(v, expected_type) and (validator is None or validator(v)))
                           for v in val):
                        logger.warning(
                            "Config %s: element out of range %r. Using default.",
                            section_key, val,
                        )
                        self._invalid_keys.add(section_key)
                    continue
                logger.warning(
                    "Config %s: expected %s, got %s (value=%r). Using default.",
                    section_key, expected_type.__name__, type(val).__name__, val,
                )
                self._invalid_keys.add(section_key)
                continue
            # Range check
            if validator and not validator(val):
                logger.warning(
                    "Config %s: value %r out of valid range. Using default.",
                    section_key, val,
                )
                self._invalid_keys.add(section_key)

        # Nested block validation: retrieval.injection_gate. Invalid mode or
        # non-dict block resets the whole block to FALLBACK defaults via
        # _invalid_keys; invalid list members are filtered by the gate module
        # (decide_injection) and warned here once at load time.
        ret_cfg = self._yaml_cache.get("retrieval", {})
        if isinstance(ret_cfg, dict) and "injection_gate" in ret_cfg:
            gate = ret_cfg.get("injection_gate")
            if not isinstance(gate, dict):
                logger.warning(
                    "Config retrieval.injection_gate: expected mapping, got %s; "
                    "using default", type(gate).__name__)
                self._invalid_keys.add("retrieval.injection_gate")
            else:
                mode = gate.get("mode", "shadow")
                mode_norm = "off" if mode is False else str(mode or "").strip().lower()
                if mode_norm not in ("off", "shadow", "enforce"):
                    logger.warning(
                        "Config retrieval.injection_gate.mode: invalid %r; "
                        "using default shadow", mode)
                    self._invalid_keys.add("retrieval.injection_gate.mode")
                from .injection_gate import VALID_SKIP_REASONS, VALID_GATE_SOURCES
                for list_key, valid in (("skip_reasons", VALID_SKIP_REASONS),
                                        ("gate_sources", VALID_GATE_SOURCES)):
                    if list_key in gate:
                        raw_list = gate.get(list_key)
                        items = raw_list if isinstance(raw_list, (list, tuple, set)) else [raw_list]
                        if not isinstance(raw_list, (list, tuple, set)) and raw_list is not None:
                            logger.warning(
                                "Config retrieval.injection_gate.%s: expected list; "
                                "using default", list_key)
                            self._invalid_keys.add(f"retrieval.injection_gate.{list_key}")
                            continue
                        bad = [x for x in items
                               if str(x or "").strip().lower() not in valid]
                        if bad:
                            logger.warning(
                                "Config retrieval.injection_gate.%s: ignoring invalid "
                                "entries %r", list_key, bad)

    def get(self, section: str, key: str, default: Any = None) -> Any:
        runtime_key = f"{section}.{key}"
        if runtime_key in self._runtime_overrides:
            return self._runtime_overrides[runtime_key]

        # P2.6: a value the schema validation rejected falls through to the
        # fallback default instead of being served (the user's YAML entry is
        # preserved for inspection).
        if runtime_key in getattr(self, "_invalid_keys", ()):
            section_fb = FALLBACK_CONFIG.get(section, {})
            if isinstance(section_fb, dict):
                return section_fb.get(key, default)
            return default

        # YAML takes priority over engine ext_params (user config wins)
        yaml_val = self._yaml_cache.get(section, {}).get(key)
        if yaml_val is not None:
            return yaml_val

        ext_val = self._ext_params.get(section, {}).get(key)
        if ext_val is not None:
            return ext_val

        section_fb = FALLBACK_CONFIG.get(section, {})
        if isinstance(section_fb, dict):
            return section_fb.get(key, default)

        return default

    def get_top_level(self, key: str, default: Any = None) -> Any:
        """Read a top-level (non-sectioned) config key, e.g. `default_project`.

        Top-level keys live alongside sections in the YAML, so they are not
        reachable via get(section, key). Precedence: runtime override (keyed as
        the bare key) > YAML top-level value > FALLBACK_CONFIG top-level value >
        default.
        """
        if key in self._runtime_overrides:
            return self._runtime_overrides[key]
        yaml_val = self._yaml_cache.get(key)
        if yaml_val is not None:
            return yaml_val
        fb_val = FALLBACK_CONFIG.get(key)
        if fb_val is not None:
            return fb_val
        return default

    def get_project_aliases(self) -> Dict[str, str]:
        """Return optional local project alias → canonical-path mapping."""
        try:
            section = self.get_section("project_scope")
            aliases = section.get("aliases", {})
            if not isinstance(aliases, dict):
                return {}
            return {
                str(k).strip(): str(v).strip()
                for k, v in aliases.items()
                if str(k).strip() and str(v or "").strip()
            }
        except Exception:
            return {}

    def get_section(self, section: str) -> dict:
        base = copy.deepcopy(FALLBACK_CONFIG.get(section, {}))

        def _deep_update(target, source):
            for k, v in source.items():
                if isinstance(v, dict) and isinstance(target.get(k), dict):
                    target[k] = _deep_update(dict(target[k]), v)
                else:
                    target[k] = v
            return target

        # ext_params applied first (lowest priority), then YAML overwrites (user config wins)
        # Deep-copy to prevent callers from mutating cached values
        ext_sec = copy.deepcopy(self._ext_params.get(section, {}))
        if isinstance(ext_sec, dict):
            _deep_update(base, ext_sec)
        yaml_sec = copy.deepcopy(self._yaml_cache.get(section, {}))
        if isinstance(yaml_sec, dict):
            _deep_update(base, yaml_sec)
        # P2-9 (v1.2.16 audit) + P0-2 (v1.2.17 review): a schema-invalid YAML
        # value falls back to the FALLBACK default, so get_section() agrees with
        # get() (which already returns the fallback for such keys). This must
        # run BEFORE runtime overrides: otherwise a hot-update
        # (/api/config/parameter → set_runtime) on an invalid key was silently
        # reverted to the default here, while get() kept serving the override —
        # the two APIs disagreed and the override never took effect. A runtime
        # override is an explicit, validated operator action and always wins.
        for section_key in getattr(self, "_invalid_keys", ()):
            sec, key = section_key.split(".", 1)
            if sec != section:
                continue
            if f"{sec}.{key}" in self._runtime_overrides:
                continue
            fb_sec = FALLBACK_CONFIG.get(sec, {})
            if "." in key:
                # Nested invalid key (e.g. retrieval.injection_gate.mode):
                # restore that specific leaf from FALLBACK_CONFIG if known.
                fb_cur = fb_sec
                base_cur = base
                parts = key.split(".")
                for part in parts[:-1]:
                    if not isinstance(fb_cur, dict) or part not in fb_cur:
                        fb_cur = None
                        break
                    fb_cur = fb_cur[part]
                    if not isinstance(base_cur, dict):
                        break
                    if part not in base_cur or not isinstance(base_cur[part], dict):
                        base_cur[part] = {}
                    base_cur = base_cur[part]
                if isinstance(fb_cur, dict) and parts[-1] in fb_cur:
                    if isinstance(base_cur, dict):
                        base_cur[parts[-1]] = copy.deepcopy(fb_cur[parts[-1]])
                continue
            if isinstance(fb_sec, dict) and key in fb_sec:
                base[key] = copy.deepcopy(fb_sec[key])
            else:
                base.pop(key, None)
        # Apply runtime overrides (set via set_runtime) — highest priority.
        # Dotted keys under a section (e.g. "injection_gate.mode" from
        # /api/config/parameter or set_runtime("retrieval.injection_gate.mode"))
        # must land in the nested dict rather than becoming a literal key.
        def _set_nested(target: dict, dotted: str, value: Any) -> None:
            parts = dotted.split(".")
            cur = target
            for part in parts[:-1]:
                nxt = cur.get(part)
                if not isinstance(nxt, dict):
                    nxt = {}
                    cur[part] = nxt
                cur = nxt
            cur[parts[-1]] = value

        runtime_applied = False
        for kp, kv in self._runtime_overrides.items():
            parts = kp.split(".", 1)
            if len(parts) == 2 and parts[0] == section:
                _set_nested(base, parts[1], copy.deepcopy(kv))
                runtime_applied = True
        del runtime_applied
        return base

    def set_runtime(self, key_path: str, value: Any):
        self._runtime_overrides[key_path] = value
        logger.info("Runtime override: %s = %s", key_path, value)

    def on_reload(self, callback):
        """Register callback invoked on config reload."""
        self._observers.append(callback)

    def reload(self):
        # Preserve runtime overrides across reload (e.g. Hermes LLM sync)
        saved_overrides = dict(self._runtime_overrides)
        self._load_config()
        self._runtime_overrides.clear()
        self._runtime_overrides.update(saved_overrides)
        # Notify LLM client singleton to reload on next get (if any)
        try:
            from .llm_client import reload_llm_client
            reload_llm_client()
        except Exception:
            pass
        # Invalidate lang_utils profile cache
        try:
            from .lang_utils import reload_lang_profiles
            reload_lang_profiles()
        except Exception:
            pass
        for cb in self._observers:
            try:
                cb()
            except Exception as e:
                logger.warning("Config reload observer failed: %s", e)

    @property
    def config_path(self) -> str:
        return self._active_path or self._config_path


_config_manager: Optional[ConfigManager] = None
_config_manager_lock = threading.Lock()
# P2.6: extra instances keyed by config path, so repeated get_config_manager
# calls with the same path reuse ONE instance (previously every call built a
# fresh ConfigManager whose set_runtime overrides never propagated anywhere).
_extra_managers: Dict[str, "ConfigManager"] = {}


def get_config_manager(
    config_path: Optional[str] = None, ext_params: Optional[dict] = None
) -> ConfigManager:
    global _config_manager
    if config_path is None and ext_params is None:
        if _config_manager is not None:
            return _config_manager
        with _config_manager_lock:
            if _config_manager is None:
                _config_manager = ConfigManager()
        return _config_manager
    if ext_params is not None:
        # ext_params callers (Hermes initialize) get one-shot instances.
        return ConfigManager(config_path=config_path, ext_params=ext_params)
    key = str(config_path)
    inst = _extra_managers.get(key)
    if inst is None:
        inst = ConfigManager(config_path=config_path)
        _extra_managers[key] = inst
    return inst
