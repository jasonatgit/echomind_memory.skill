# echomind_memory — FastAPI Service entry point (v2, SQLite)
# Based on upstream update: github.com/jasonatgit/echomind_memory.skill

import hmac
import json
import os
import re
import sys
import time
import uuid
from collections import defaultdict
from typing import Any, Dict, List, Optional
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException, Depends, Request, Body
from fastapi.middleware.cors import CORSMiddleware
from fastapi.security import APIKeyHeader
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel
import logging
import uvicorn

from core.memory_agent import MainMemoryAgent
from core._reflective_version import get_echomind_version
from core.config_manager import expand_env_value, get_config_manager, is_env_reference
from core.provenance import normalize_origin_client, resolve_project_reference
from core.models.context import ContextMessage
from core.storage.schema import LATEST_SCHEMA_VERSION, REQUIRED_TABLES

logger = logging.getLogger("EchoMind.API")

# ── Init ──
memory_agent = MainMemoryAgent()

cfg = get_config_manager().get_section("server")

# ── API Key Auth ──
API_KEY_NAME = "X-API-Key"
api_key_header = APIKeyHeader(name=API_KEY_NAME, auto_error=False)


_AUTH_LOGGED: tuple | None = None


def _auth_state() -> tuple[str, str, str]:
    """Resolve the current auth mode without collapsing three states to two.

    - ``off``: ``server.api_key`` is explicitly empty and no env key is set.
    - ``on``: a literal key or a resolvable ``${VAR}`` reference is configured.
    - ``misconfigured``: the config contains a ``${VAR}`` reference whose
      variable is missing/empty. This must never silently become ``off``.
    """
    raw = get_config_manager().get_section("server").get("api_key", "")
    if isinstance(raw, str):
        raw = raw.strip()
    if isinstance(raw, str) and raw:
        if is_env_reference(raw):
            resolved = expand_env_value(raw, "")
            if not str(resolved).strip():
                return "misconfigured", "", raw
            return "on", str(resolved), raw
        return "on", str(raw), raw

    # Hermes v0.23 `memory setup` writes secrets to .env via env_var (the
    # schema marks api_key secret), never to server.api_key. Read the env
    # fallback so configuring the key only in .env still enables auth.
    env_value = (os.environ.get("ECHOMIND_API_KEY", "")
                 or os.environ.get("ECHOMIND_API_TOKEN", ""))
    if env_value:
        return "on", env_value, "ECHOMIND_API_KEY"
    return "off", "", ""


def _log_auth_state(mode: str, source: str) -> None:
    """Log auth state transitions once instead of on every request."""
    global _AUTH_LOGGED
    state = (mode, source)
    if state == _AUTH_LOGGED:
        return
    _AUTH_LOGGED = state
    if mode == "misconfigured":
        logger.error(
            "server.api_key references %s but it is empty — refusing ALL "
            "protected requests (fail-closed). Set the variable or set "
            "server.api_key to \"\" to disable auth explicitly.", source)
    elif mode == "off":
        host = str(get_config_manager().get_section("server").get("host", ""))
        if host and host not in ("127.0.0.1", "localhost", "::1"):
            logger.warning(
                "Authentication is disabled while listening on %s; bind to "
                "loopback or configure server.api_key.", host)
        else:
            logger.info("Authentication disabled (server.api_key is empty)")
    else:
        logger.info("Authentication enabled (source=%s)", source)


def _check_api_key(api_key: str | None, expected: str) -> str:
    if not api_key:
        raise HTTPException(status_code=403, detail="Missing API key header")
    if not hmac.compare_digest(str(api_key), expected):
        raise HTTPException(status_code=403, detail="Invalid or missing API key")
    return api_key


def verify_api_key(api_key: str = Depends(api_key_header)):
    # M-3 fix: read the api_key live from the config manager on every request
    # instead of using the module-level `cfg` snapshot taken at import time.
    # Otherwise /api/config/parameter and /api/config/reload hot-updates would
    # never take effect on authentication.
    mode, expected, source = _auth_state()
    _log_auth_state(mode, source)
    if mode == "off":
        return ""  # explicit no-auth mode, backward compatible
    if mode == "misconfigured":
        raise HTTPException(
            status_code=401,
            detail="Server auth misconfigured: api_key env var is empty")
    return _check_api_key(api_key, expected)


@asynccontextmanager
async def lifespan(app: FastAPI):
    _log_auth_state(*_auth_state()[:2])
    memory_agent.enable_persistence()
    yield
    # P1-10 (v1.2.16 audit): the shutdown previously skipped the reflection
    # thread entirely — disable_persistence() closed the DB under a possibly
    # still-running auto-reflection thread, silently dropping the reflection
    # on every server restart. MainMemoryAgent.shutdown() flushes pending
    # reflections, joins the thread (bounded by the LLM retry budget), then
    # disables persistence — same contract as main.py's atexit and
    # hermes_provider.shutdown.
    try:
        memory_agent.shutdown()
    except Exception:
        logger.exception("lifespan: shutdown failed")
        try:
            memory_agent.disable_persistence()
        except Exception:
            pass


app = FastAPI(title="EchoMind Memory", version=get_echomind_version(), lifespan=lifespan)
cors_origins = cfg.get("cors_origins", ["http://localhost:8005"])
app.add_middleware(CORSMiddleware, allow_origins=cors_origins, allow_methods=["GET", "POST", "DELETE"], allow_headers=["Content-Type", "X-API-Key"])

_STARTED_AT = time.time()

# Interactive API docs are useful in local no-auth mode, but must not stay
# public when a key is configured. They are served by FastAPI outside the
# route dependency graph, so the middleware below hides them (404) whenever
# auth is enabled or misconfigured.
_DOC_PATHS = {"/docs", "/redoc", "/openapi.json"}
_METRIC_REQUESTS = defaultdict(int)
_METRIC_DURATION = defaultdict(float)
_REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
_METRIC_TABLES = {
    "knowledge": "knowledge_memory",
    "experience": "experience_memory",
    "task": "task_memory",
    "context": "context_memory",
    "user": "user_memory",
    "paper": "research_papers",
    "note": "research_notes",
    "transcript": "session_transcripts",
    "reflection": "reflections",
    "memory_state": "memory_states",
    "knowledge_evolution": "knowledge_evolution",
    "context_archive": "context_archive",
    "hit_history": "hit_history",
    "reflection_daily_count": "reflection_daily_count",
}


@app.middleware("http")
async def _request_id_metrics(request: Request, call_next):
    if request.url.path.rstrip("/") in _DOC_PATHS:
        mode, _, _ = _auth_state()
        if mode != "off":
            return JSONResponse(status_code=404, content={"detail": "Not Found"})
    supplied_rid = request.headers.get("X-Request-ID", "")
    rid = (supplied_rid if _REQUEST_ID_RE.fullmatch(supplied_rid)
           else uuid.uuid4().hex)
    request.state.request_id = rid
    t0 = time.perf_counter()
    response = await call_next(request)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    route = getattr(request.scope.get("route"), "path", None) or "__unmatched__"
    key = (route, request.method, str(response.status_code))
    _METRIC_REQUESTS[key] += 1
    _METRIC_DURATION[key] += elapsed_ms
    if response.status_code >= 500:
        logger.warning(
            "request_id=%s method=%s path=%s status=%s duration_ms=%.1f",
            rid, request.method, route, response.status_code, elapsed_ms)
    elif response.status_code >= 400 or elapsed_ms >= 1000.0:
        logger.info(
            "request_id=%s method=%s path=%s status=%s duration_ms=%.1f",
            rid, request.method, route, response.status_code, elapsed_ms)
    response.headers["X-Request-ID"] = rid
    return response


def _readiness_snapshot(db) -> Dict[str, Any]:
    """Return readiness facts without conflating memory-state rows with tables."""
    tables = set(db.get_table_names())
    missing = sorted(set(REQUIRED_TABLES) - tables)
    schema_version = db.get_schema_version()
    ready = not missing and schema_version == LATEST_SCHEMA_VERSION
    return {
        "status": "ready" if ready else "not_ready",
        "tables": len(tables),
        "required_tables": len(REQUIRED_TABLES),
        "missing_tables": missing,
        "schema_version": schema_version,
        "latest_schema_version": LATEST_SCHEMA_VERSION,
        "fts_enabled": bool(getattr(db, "_fts_enabled", False)),
    }


# ── Health ──
@app.get("/health")
async def health():
    # Liveness only: this endpoint is intentionally unauthenticated. Version,
    # schema, and database metadata live behind auth (/ready or diagnostics).
    return {"status": "ok", "storage": "sqlite"}


@app.get("/ready")
def ready(api_key: str = Depends(api_key_header)):
    mode, expected, source = _auth_state()
    _log_auth_state(mode, source)
    if mode == "misconfigured":
        # Readiness must stay reachable without a valid key: no key can be
        # valid while the configured reference is unresolved, and this is the
        # signal operators need to diagnose the fail-closed state.
        return JSONResponse(
            status_code=503,
            content={"status": "not_ready", "reason": "auth_misconfigured"})
    if mode == "on":
        _check_api_key(api_key, expected)
    try:
        snapshot = _readiness_snapshot(memory_agent.db)
        payload = {"version": get_echomind_version(), "storage": "sqlite",
                   **snapshot}
        if snapshot["status"] != "ready":
            logger.warning("ready check failed: %s", snapshot)
            return JSONResponse(status_code=503, content=payload)
        return payload
    except Exception as e:
        logger.warning("ready check failed: %s", e)
        return JSONResponse(status_code=503, content={"status": "not_ready", "detail": "storage unavailable"})


@app.get("/metrics")
def metrics(auth=Depends(verify_api_key)):
    lines = [
        "# HELP echomind_up Service is up",
        "# TYPE echomind_up gauge",
        "echomind_up 1",
        "# HELP echomind_uptime_seconds Uptime",
        "# TYPE echomind_uptime_seconds gauge",
        f"echomind_uptime_seconds {max(0.0, time.time() - _STARTED_AT):.3f}",
        f'echomind_info{{version="{get_echomind_version()}"}} 1',
    ]
    # Each table is probed independently: a single missing/legacy table must
    # not abort the whole block and silently drop the remaining metrics.
    for name, table in _METRIC_TABLES.items():
        try:
            row = memory_agent.db._conn.execute(
                f"SELECT COUNT(*) FROM {table}").fetchone()
            lines.append(f'echomind_memory_rows{{table="{name}"}} {int(row[0])}')
        except Exception as e:
            logger.debug("metrics: table %s unavailable: %s", table, e)
    try:
        if getattr(memory_agent.db, "_fts_enabled", False):
            row = memory_agent.db._conn.execute(
                "SELECT COUNT(*) FROM knowledge_fts").fetchone()
            lines.append(f'echomind_fts_rows {int(row[0])}')
    except Exception as e:
        logger.debug("metrics: fts count failed: %s", e)
    try:
        lines.append(f'echomind_db_bytes {os.path.getsize(memory_agent.db.db_path)}')
    except (OSError, TypeError):
        pass
    # RL / self-learning health.
    #
    # Without this, the only externally visible sign that learning is running
    # is that /api/memory/feedback returns 200. Weight drift, hit rate and
    # divergence are all computed already (RLWeightOptimizer._compute_divergence,
    # hit_history, the paired gate) but were unreachable from outside the
    # process, so "is it learning or just moving?" could not be answered.
    # Emitted per-user because weights are per-user; a multi-user deployment
    # should scrape with aggregation rather than emit thousands of series.
    try:
        opt = memory_agent.rl_optimizer
        with opt._lock:
            weights = dict(opt.get_current_weights())
        lines += [
            "# HELP echomind_rl_weight Learned RL weight by dimension",
            "# TYPE echomind_rl_weight gauge",
        ]
        for dim, val in weights.items():
            lines.append(f'echomind_rl_weight{{dimension="{dim}"}} {float(val):.6f}')
        lines += [
            "# HELP echomind_rl_update_count Number of weight updates applied",
            "# TYPE echomind_rl_update_count counter",
            f"echomind_rl_update_count {int(opt.update_counter)}",
            "# HELP echomind_rl_divergence KL divergence from the last policy snapshot",
            "# TYPE echomind_rl_divergence gauge",
        ]
        try:
            lines.append(f"echomind_rl_divergence {float(opt._compute_divergence()):.6f}")
        except Exception as exc:
            logger.debug("metrics: divergence failed: %s", exc)
    except Exception as e:
        logger.debug("metrics: rl block failed: %s", e)
    try:
        row = memory_agent.db._conn.execute(
            "SELECT COUNT(*), SUM(hit) FROM hit_history").fetchone()
        total = int(row[0] or 0)
        hits = int(row[1] or 0)
        lines += [
            "# HELP echomind_hit_history_total Recorded retrieval outcomes",
            "# TYPE echomind_hit_history_total gauge",
            f"echomind_hit_history_total {total}",
            "# HELP echomind_hit_rate Share of retrievals that hit",
            "# TYPE echomind_hit_rate gauge",
        ]
        if total:
            lines.append(f"echomind_hit_rate {hits / total:.6f}")
    except Exception as e:
        logger.debug("metrics: hit history failed: %s", e)
    lines += [
        "# HELP echomind_requests_total HTTP requests",
        "# TYPE echomind_requests_total counter",
    ]
    for (route, method, status), count in _METRIC_REQUESTS.items():
        lines.append(f'echomind_requests_total{{path="{route}",method="{method}",status="{status}"}} {count}')
    lines += [
        "# HELP echomind_request_duration_ms_sum HTTP duration sum",
        "# TYPE echomind_request_duration_ms_sum counter",
    ]
    for (route, method, status), total in _METRIC_DURATION.items():
        lines.append(f'echomind_request_duration_ms_sum{{path="{route}",method="{method}",status="{status}"}} {total:.3f}')
    return Response("\n".join(lines) + "\n", media_type="text/plain")


# ── Models ──
class RetrieveRequest(BaseModel):
    user_id: str
    platform: Optional[str] = None
    query: str
    task_id: Optional[str] = None
    max_results: int = 5
    project: str = "default"
    session_id: str = ""
    profile: str = "default"
    tags: List[str] = []
    tags_match_all: bool = False
    origin_platform: Optional[str] = None
    origin_client: Optional[str] = None


class StoreRequest(BaseModel):
    user_id: str
    platform: Optional[str] = None
    task_id: str
    title: Optional[str] = None
    context: List[Dict[str, Any]]
    task_status: str
    success: bool = False
    experience_summary: Optional[str] = None
    project: Optional[str] = "default"
    session_id: Optional[str] = ""
    correction: bool = False
    profile: str = "default"
    tags: List[str] = []
    origin_client: Optional[str] = None
    turn: int = 0
    # When False, the turn is stored as task/context/experience only and the
    # assistant reply is NOT extracted as a knowledge entry. High-frequency
    # per-turn callers (e.g. the Hermes sync_turn hook) use this to avoid
    # filling knowledge_memory with every assistant message.
    extract_knowledge: bool = True

class FeedbackRequest(BaseModel):
    user_id: str
    task_id: str
    feedback: str
    retrieved_memories: List[Dict[str, Any]]
    profile: str = "default"

class SyncCodeRequest(BaseModel):
    project_root: str
    user_id: str

class ResearchPaperRequest(BaseModel):
    title: str
    authors: Optional[List[str]] = None
    year: Optional[int] = None
    journal: Optional[str] = None
    abstract: str = ""
    keywords: Optional[List[str]] = None
    domain: str = "general"
    paper_type: str = "theory"
    key_points: Optional[List[str]] = None
    importance_score: float = 0.5

class ResearchNoteRequest(BaseModel):
    user_id: str
    topic: str
    content: str
    linked_papers: List[str] = []
    tags: List[str] = []


class ReflectRequest(BaseModel):
    """Reflection endpoint — build prompt or process result"""
    user_id: str
    platform: Optional[str] = "http"
    count: int = 8
    record_ids: Optional[List[str]] = None
    llm_response: Optional[str] = None
    profile: str = "default"


class QueryRequest(BaseModel):
    """Structured provenance query (v1.2.14) — exact source predicates,
    no relevance scoring. Supports 'one day's memories' via date_from/date_to."""
    user_id: str
    profile: str = "default"
    memory_type: str = "all"
    project: Optional[str] = None
    tags: List[str] = []
    tags_match_all: bool = False
    origin_platform: Optional[str] = None
    origin_client: Optional[str] = None
    date_from: Optional[str] = None
    date_to: Optional[str] = None
    limit: int = 20


# ── Error handler (v1.2.0: avoid leaking internal details) ──

EXCEPTION_RESPONSE = {"status": "error", "detail": "Internal server error"}


def _error_response(e: Exception, log_context: str = "") -> JSONResponse:
    """Unified error response — logs exception, returns HTTP 500."""
    logger.error(f"{log_context}: {e}", exc_info=True)
    return JSONResponse(
        status_code=500,
        content={"status": "error", "detail": "Operation failed"},
    )


@app.exception_handler(HTTPException)
async def http_exception_handler(request, exc: HTTPException):
    return JSONResponse(
        status_code=exc.status_code,
        content={"status": "error", "detail": exc.detail},
    )


# ── Routes ──
@app.post("/api/memory/retrieve")
def api_retrieve(req: RetrieveRequest, auth=Depends(verify_api_key)):
    try:
        result = memory_agent.retrieve_for_task(
            req.query, req.user_id, req.task_id,
            platform=req.platform or "http",
            project=_resolve_http_project(req.project),
            session_id=req.session_id, profile=req.profile,
            max_results=req.max_results,
            tags=req.tags, tags_match_all=req.tags_match_all,
            # P0-1 fix (v1.2.14 review): NO origin strong-cast. The transport
            # already soft-penalizes cross-origin records; origin hard filters
            # apply only when the caller explicitly passes them — forcing
            # "http" here made every MCP retrieval (routed through this
            # endpoint) hard-filter against its own writes and return nothing.
            origin_platform=req.origin_platform,
            origin_client=req.origin_client,
        )
        # P2.1: core honors max_results; no second slice here.
        working = [
            {"source": m.source, "content": m.content,
             "importance": m.importance, "metadata": m.metadata}
            for m in result["working_memory"]
        ]
        return {
            "working_memory": working,
            "experience_memory": result.get("raw_memory_sources", {}).get("experience", []),
            "knowledge_memory": result.get("raw_memory_sources", {}).get("knowledge", []),
            "confidence_score": result.get("confidence_score", 0.0),
            "evidence": result.get("evidence", {}),
            "used_weights": memory_agent.rl_optimizer.get_current_weights(),
            "feedback_requested": result.get("feedback_request", False),
            "raw_memory_sources": result.get("raw_memory_sources", {}),
            "task_features": result.get("task_features", {}),
        }
    except Exception as e:
            return _error_response(e, "api_retrieve")

@app.post("/api/memory/store")
def api_store(req: StoreRequest, auth=Depends(verify_api_key)):
    try:
        # Convert context messages to dict format (handles both Pydantic models and raw dicts)
        ctx = []
        for m in req.context:
            if hasattr(m, "model_dump"):
                ctx.append(m.model_dump())
            elif isinstance(m, dict):
                ctx.append(m)
            else:
                ctx.append({"role": getattr(m, "role", "user"), "content": getattr(m, "content", "")})
        ok = memory_agent.store(
            req.user_id, req.task_id, ctx,
            req.task_status, req.success, req.experience_summary,
            platform=req.platform or "http", title=req.title,
            project=_resolve_http_project(req.project),
            session_id=req.session_id or "",
            correction=req.correction,
            profile=req.profile,
            tags=req.tags,
            origin_client=req.origin_client,
            turn=req.turn,
            extract_knowledge=req.extract_knowledge,
        )
        return {"status": "stored" if ok else "error", "user_id": req.user_id, "task_id": req.task_id}
    except Exception as e:
        return _error_response(e, "api_store")

@app.get("/api/memory/search-sessions")
def search_sessions(q: str = "", user_id: str = None, project: str = None, limit: int = 5, auth=Depends(verify_api_key)):
    if not memory_agent or not memory_agent.is_persistence_enabled():
        return {"results": [], "message": "Persistence is not enabled"}
    try:
        results = memory_agent.db.search_transcripts(
            q, user_id, _resolve_optional_http_project(project), limit)
        return {"results": results, "count": len(results)}
    except Exception as e:
        logger.error("search_sessions: %s", e, exc_info=True)
        return JSONResponse(status_code=500, content={"results": [], "error": "Search failed"})


def _session_tools_cfg() -> dict:
    try:
        cfg = get_config_manager().get_section("retrieval").get("session_tools", {})
        return cfg if isinstance(cfg, dict) else {}
    except Exception:
        return {}


def _session_tools_enabled() -> bool:
    val = _session_tools_cfg().get("enabled", False)
    if isinstance(val, bool):
        return val
    if isinstance(val, str):
        return val.strip().lower() in ("true", "1", "yes", "on")
    return bool(val)


def _project_aliases() -> dict:
    try:
        return get_config_manager().get_project_aliases()
    except Exception:
        return {}


def _default_project_scope() -> str:
    try:
        return str(get_config_manager().get_top_level("default_project", "default") or "default")
    except Exception:
        return "default"


def _resolve_http_project(project: Optional[str]) -> str:
    return resolve_project_reference(
        project or _default_project_scope(),
        aliases=_project_aliases(),
        default="default",
    )


def _resolve_optional_http_project(project: Optional[str]):
    if project is None or not str(project).strip():
        return None
    return resolve_project_reference(
        project, aliases=_project_aliases(), default="default")


def _session_project_scope(project: Optional[str]) -> str:
    return _resolve_http_project(project)


def _session_cfg_int(key: str, default: int, minimum: int = 1) -> int:
    try:
        return max(minimum, int(_session_tools_cfg().get(key, default)))
    except (TypeError, ValueError):
        return default


def _require_session_tools_enabled():
    if not _session_tools_enabled():
        raise HTTPException(status_code=403, detail="Session tools are disabled")


@app.get("/api/memory/sessions")
def api_list_sessions(
    user_id: str,
    project: Optional[str] = None,
    profile: str = "default",
    limit: Optional[int] = None,
    offset: int = 0,
    auth=Depends(verify_api_key),
):
    _require_session_tools_enabled()
    if not str(user_id or "").strip():
        raise HTTPException(status_code=400, detail="user_id required")
    if not memory_agent or not memory_agent.is_persistence_enabled():
        return {"results": [], "count": 0, "message": "Persistence is not enabled"}
    try:
        max_limit = _session_cfg_int("max_limit", 100)
        default_limit = _session_cfg_int("default_limit", 20)
        limit_v = max(1, min(int(limit) if limit is not None else default_limit, max_limit))
        offset_v = max(0, int(offset))
        project_scope = _session_project_scope(project)
        profile_v = profile or "default"
        results = memory_agent.list_sessions(
            user_id, project=project_scope, profile=profile_v,
            limit=limit_v, offset=offset_v)
        return {
            "results": results,
            "count": len(results),
            "limit": limit_v,
            "offset": offset_v,
            "project": project_scope,
            "profile": profile_v,
        }
    except Exception as e:
        logger.error("api_list_sessions: %s", e, exc_info=True)
        return JSONResponse(status_code=500, content={"results": [], "error": "Session list failed"})


@app.get("/api/memory/sessions/search")
def api_search_sessions(
    q: str = "",
    user_id: str = "",
    project: Optional[str] = None,
    profile: str = "default",
    limit: int = 10,
    offset: int = 0,
    auth=Depends(verify_api_key),
):
    _require_session_tools_enabled()
    if not str(user_id or "").strip():
        raise HTTPException(status_code=400, detail="user_id required")
    if not memory_agent or not memory_agent.is_persistence_enabled():
        return {"results": [], "count": 0, "message": "Persistence is not enabled"}
    try:
        max_limit = min(_session_cfg_int("max_limit", 100), 50)
        limit_v = max(1, min(int(limit), max_limit))
        offset_v = max(0, int(offset))
        project_scope = _session_project_scope(project)
        profile_v = profile or "default"
        results = memory_agent.search_sessions(
            q, user_id, project=project_scope, profile=profile_v,
            limit=limit_v, offset=offset_v)
        return {
            "results": results,
            "count": len(results),
            "limit": limit_v,
            "offset": offset_v,
            "project": project_scope,
            "profile": profile_v,
        }
    except Exception as e:
        logger.error("api_search_sessions: %s", e, exc_info=True)
        return JSONResponse(status_code=500, content={"results": [], "error": "Session search failed"})


@app.get("/api/memory/sessions/{session_id}")
def api_read_session(
    session_id: str,
    user_id: str,
    project: Optional[str] = None,
    profile: str = "default",
    offset: int = 0,
    limit: int = 100,
    auth=Depends(verify_api_key),
):
    _require_session_tools_enabled()
    if not str(user_id or "").strip():
        raise HTTPException(status_code=400, detail="user_id required")
    if not memory_agent or not memory_agent.is_persistence_enabled():
        raise HTTPException(status_code=503, detail="Persistence is not enabled")
    try:
        max_messages = _session_cfg_int("max_messages", 100)
        limit_v = max(1, min(int(limit), max_messages))
        offset_v = max(0, int(offset))
        project_scope = _session_project_scope(project)
        profile_v = profile or "default"
        result = memory_agent.read_session(
            session_id, user_id, project=project_scope, profile=profile_v,
            offset=offset_v, limit=limit_v,
            max_chars_per_message=_session_cfg_int("max_chars_per_message", 2000, 64),
            max_total_chars=_session_cfg_int("max_total_chars", 16000, 256))
        if not result:
            raise HTTPException(status_code=404, detail="Session not found")
        return {"session": result}
    except HTTPException:
        raise
    except Exception as e:
        logger.error("api_read_session: %s", e, exc_info=True)
        return JSONResponse(status_code=500, content={"error": "Session read failed"})

@app.post("/api/memory/feedback")
def api_feedback(req: FeedbackRequest, auth=Depends(verify_api_key)):
    try:
        memory_agent.record_feedback(req.user_id, req.task_id, req.feedback, req.retrieved_memories, profile=req.profile)
        return {"status": "feedback_received", "user_id": req.user_id}
    except Exception as e:
        return _error_response(e, "api_feedback")

@app.post("/api/memory/sync-code")
def api_sync_code(req: SyncCodeRequest, auth=Depends(verify_api_key)):
    try:
        memory_agent.sync_to_code_project(req.project_root, req.user_id)
        return {"status": "synced", "path": f"{req.project_root}/.echomind"}
    except Exception as e:
        return _error_response(e, "api_sync_code")

@app.post("/api/research/paper")
def api_add_paper(req: ResearchPaperRequest, auth=Depends(verify_api_key)):
    try:
        paper_id = memory_agent.add_research_paper(
            title=req.title, authors=req.authors, year=req.year,
            journal=req.journal, abstract=req.abstract, keywords=req.keywords,
            domain=req.domain, paper_type=req.paper_type,
            key_points=req.key_points, importance_score=req.importance_score)
        return {"status": "stored", "paper_id": paper_id, "title": req.title}
    except Exception as e:
        return _error_response(e, "api_add_paper")

@app.post("/api/research/note")
def api_add_note(req: ResearchNoteRequest, auth=Depends(verify_api_key)):
    try:
        note_id = memory_agent.add_research_note(
            user_id=req.user_id, topic=req.topic, content=req.content,
            linked_papers=req.linked_papers, tags=req.tags)
        return {"status": "stored", "note_id": note_id, "topic": req.topic}
    except Exception as e:
        return _error_response(e, "api_add_note")


# ── Reflection (v1.1.0) ──
@app.post("/api/reflect")
def api_reflect(req: ReflectRequest, auth=Depends(verify_api_key)):
    """
    Two-phase reflection endpoint:
    - llm_response=None → returns prompt for caller to process (Path B)
    - llm_response=... → parses and writes back (Path A / process)
    """
    try:
        if req.llm_response is None:
            records = memory_agent.get_recent_episodic(req.user_id, req.count, profile=req.profile)
            prompt, record_ids = memory_agent.reflective.build_prompt(
                records, req.user_id, req.platform or "http"
            )
            return {
                "phase": "build",
                "prompt": prompt,
                "record_ids": record_ids,
                "record_count": len(records),
            }
        else:
            # Fetch full records (not just IDs) for process_result
            full_records = memory_agent.get_recent_episodic(req.user_id, req.count, profile=req.profile)
            # Filter to requested IDs (if specified)
            if req.record_ids:
                id_set = set(req.record_ids)
                records = [r for r in full_records if r.get("id") in id_set]
                if not records:
                    # Records may have been evicted; use placeholders
                    records = [{"id": rid, "content": "", "text": ""} for rid in id_set]
            else:
                records = full_records
            output = memory_agent.reflective.process_result(
                raw_response=req.llm_response,
                records=records,
                user_id=req.user_id,
                platform=req.platform or "http",
            )
            if output is None:
                # M-6 fix: process_result returns None both for a genuine parse
                # failure AND for hitting the daily reflection limit. Distinguish
                # them so callers get 429 (limit) not a misleading 400 (parse).
                # P5-B made the limit per-user; pass req.user_id so the 429 path
                # doesn't TypeError (audit HIGH-1).
                if memory_agent.reflective._check_daily_limit(req.user_id):
                    raise HTTPException(
                        status_code=429,
                        detail="Daily reflection limit reached; try again tomorrow",
                    )
                raise HTTPException(
                    status_code=400,
                    detail="Reflection failed: parse error or confidence too low",
                )
            # Handle both ReflectionOutput and dict/string returns
            if hasattr(output, "key_insights"):
                insights = len(output.key_insights)
                preferences = len(output.user_preferences)
                rules = len(output.procedural_rules)
                knowledge = len(output.new_knowledge)
                confidence = output.confidence
                trace_used = bool(getattr(output, "trace_used", False))
                retrieval_traces = list(getattr(output, "retrieval_traces", []) or [])
                gate = dict(getattr(output, "gate", {}) or {})
            elif isinstance(output, dict):
                insights = len(output.get("key_insights", []))
                preferences = len(output.get("user_preferences", []))
                rules = len(output.get("procedural_rules", []))
                knowledge = len(output.get("new_knowledge", []))
                confidence = output.get("confidence", 0.0)
                trace_used = bool(output.get("trace_used", False))
                retrieval_traces = list(output.get("retrieval_traces", []) or [])
                gate = dict(output.get("gate", {}) or {})
            else:
                # Raw string or unexpected type
                insights = 0
                preferences = 0
                rules = 0
                knowledge = 0
                confidence = 0.0
                trace_used = False
                retrieval_traces = []
                gate = {}
            return {
                "phase": "done",
                "insights": insights,
                "preferences": preferences,
                "rules": rules,
                "knowledge": knowledge,
                "confidence": confidence,
                "trace_used": trace_used,
                "retrieval_traces": retrieval_traces,
                "gate": gate,
            }
    except HTTPException:
        raise
    except Exception as e:
        return _error_response(e, "api_reflect")


# ── Config (v1.1.0) ──
class ConfigUpdateRequest(BaseModel):
    section: str
    key: str
    value: Any


@app.get("/api/config")
def api_get_config(auth=Depends(verify_api_key)):
    cfg = get_config_manager()
    return {
        "config_path": cfg.config_path,
        "sections": {
            "rl": cfg.get_section("rl"),
            "reflection": cfg.get_section("reflection"),
            "retrieval": cfg.get_section("retrieval"),
            "inference": cfg.get_section("inference"),
            "llm": {k: v for k, v in cfg.get_section("llm").items() if k != "api_key"},
            "server": {k: v for k, v in cfg.get_section("server").items() if k != "api_key"},
        }
    }


@app.post("/api/config/parameter")
def api_set_config_param(req: ConfigUpdateRequest, auth=Depends(verify_api_key)):
    # P2.7: section whitelist + protected keys. An authenticated caller could
    # previously overwrite server.api_key / llm.api_key (locking out the
    # operator or re-pointing the LLM at an attacker-controlled endpoint).
    # Hermes LLM sync uses set_runtime directly on the config manager, so it
    # is unaffected by this HTTP-level guard.
    _ALLOWED_SECTIONS = {"rl", "reflection", "retrieval", "inference",
                         "server", "llm", "cleanup", "entities", "user"}
    _PROTECTED_KEYS = {"api_key"}
    if req.section not in _ALLOWED_SECTIONS:
        raise HTTPException(status_code=400, detail=f"Unknown config section: {req.section}")
    if req.key in _PROTECTED_KEYS:
        raise HTTPException(status_code=403, detail=f"Config key '{req.key}' cannot be changed at runtime")
    cfg = get_config_manager()
    key_path = f"{req.section}.{req.key}"
    cfg.set_runtime(key_path, req.value)
    # v1.2.20: the agent owns a per-agent LLM client now; without this a
    # hot-update of llm.* (endpoint/api_key/model) never took effect until
    # restart. refresh_config() also drops caches derived from config.
    try:
        memory_agent.refresh_config()
    except Exception:
        logger.debug("memory_agent.refresh_config failed after parameter set",
                     exc_info=True)
    return {"status": "ok", "key": key_path, "value": req.value}


@app.post("/api/config/reload")
def api_reload_config(auth=Depends(verify_api_key)):
    cfg = get_config_manager()
    cfg.reload()
    # v1.2.20: `cfg.reload()` only resets the module LLM singleton, but the
    # HTTP agent builds its own per-agent client (cached via _llm_client_built)
    # and is not registered as a reload observer. Refresh it explicitly so the
    # documented hot-reload of llm.endpoint/api_key/model actually applies.
    try:
        memory_agent.refresh_config()
    except Exception:
        logger.warning("memory_agent.refresh_config failed after reload",
                       exc_info=True)
    return {"status": "reloaded", "config_path": cfg.config_path}


# ── Delete API (O-9) ──


class DeleteRequest(BaseModel):
    # delete-user ignores this field; keep a default so the documented payload
    # (user_id/profile/confirm) is sufficient.
    memory_type: str = "user"
    memory_id: Optional[str] = None
    user_id: Optional[str] = None
    profile: Optional[str] = None
    # v1.2.22: destructive account deletion requires an explicit confirmation.
    confirm: Optional[str] = None

@app.delete("/api/memory/{memory_type}/{memory_id}")
def api_delete_memory(memory_type: str, memory_id: str, auth=Depends(verify_api_key)):
    # P2.7: an unknown type is a client error (400), not a server error.
    if memory_type not in memory_agent.db.MEMORY_TABLES:
        raise HTTPException(status_code=400, detail=f"Unknown memory type: {memory_type}")
    try:
        # P2-8 (v1.2.16 audit): route through the agent layer so the deleted
        # record is ALSO dropped from the in-memory fast path (the old direct
        # db.delete_memory left it retrievable until restart).
        deleted = memory_agent.delete_memory(memory_type, memory_id)
        return {"status": "deleted" if deleted else "not_found", "memory_type": memory_type, "memory_id": memory_id}
    except Exception as e:
        logger.error(f"api_delete_memory: {e}", exc_info=True)
        return JSONResponse(status_code=500, content={"status": "error", "detail": "Delete failed"})

@app.post("/api/memory/query")
def api_query_memory(req: QueryRequest, auth=Depends(verify_api_key)):
    """Structured provenance query (v1.2.14): project/tags/origin/date
    predicates, no relevance scoring. Unknown memory types return 400."""
    try:
        results = memory_agent.query_memory(
            memory_type=req.memory_type, user_id=req.user_id,
            profile=req.profile, project=_resolve_optional_http_project(req.project),
            tags=req.tags, tags_match_all=req.tags_match_all,
            origin_platform=req.origin_platform,
            origin_client=req.origin_client,
            date_from=req.date_from, date_to=req.date_to,
            limit=req.limit,
        )
        return {"results": results, "count": len(results)}
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        logger.error("api_query_memory: %s", e, exc_info=True)
        return JSONResponse(status_code=500, content={"results": [], "error": "Query failed"})


@app.post("/api/memory/delete-user")
def api_delete_user(req: DeleteRequest, auth=Depends(verify_api_key)):
    if not req.user_id:
        raise HTTPException(status_code=422, detail="user_id required")
    if str(req.confirm or "") != str(req.user_id):
        raise HTTPException(
            status_code=400,
            detail="confirm must equal user_id for delete-user",
        )
    try:
        counts = memory_agent.delete_user_memories(req.user_id, profile=req.profile)
        return {"status": "deleted", "user_id": req.user_id, "counts": counts}
    except Exception as e:
        logger.error(f"api_delete_user: {e}", exc_info=True)
        return JSONResponse(status_code=500, content={"status": "error", "detail": "Delete failed"})

@app.post("/api/memory/cleanup")
def api_cleanup(auth=Depends(verify_api_key)):
    try:
        # L-R2 fix: TTLs come from config (cleanup section) instead of being
        # hardcoded, so operators can tune retention without a code change.
        def _ttl(mtype, default):
            try:
                return int(get_config_manager().get("cleanup", f"ttl_{mtype}", default))
            except (TypeError, ValueError):
                return default
        ttl = {
            "context": _ttl("context", 30),
            "task": _ttl("task", 90),
            "experience": _ttl("experience", 180),
            "knowledge": _ttl("knowledge", 0),
        }
        counts = memory_agent.cleanup_expired(ttl)
        return {"status": "cleaned", "counts": counts, "ttl": ttl}
    except Exception as e:
        logger.error(f"api_cleanup: {e}", exc_info=True)
        return JSONResponse(status_code=500, content={"status": "error", "detail": "Cleanup failed"})


# ── Memory Health ──
@app.get("/api/memory/health")
def api_memory_health(auth=Depends(verify_api_key)):
    try:
        stats = memory_agent.db.get_memory_stats()
        return {"status": "ok", "stats": stats}
    except Exception as e:
        logger.error(f"api_memory_health: {e}", exc_info=True)
        return JSONResponse(status_code=500, content={"status": "error", "detail": "Health check failed"})

class StateRequest(BaseModel):
    state: str
    reason: str = ""

@app.get("/api/memory/autoreflection")
def api_autoreflection(auth=Depends(verify_api_key)):
    """Expose the autoreflection self-assessment score (0-4) and diagnostics.

    W-4 fix: compute_autoreflection_score previously had no external entry point
    (only direct Python calls), so the "autoreflective score" claimed in
    README/CHANGELOG was unreachable by users/agents.
    """
    try:
        score, summary = memory_agent.compute_autoreflection_score()
        return {"status": "ok", "score": score, "summary": summary}
    except Exception as e:
        # P2-10 (v1.2.16 audit): never echo internal exception text to clients —
        # it can leak paths/SQL through the API. Log verbosely, return generic.
        logger.error(f"api_autoreflection: {e}", exc_info=True)
        return JSONResponse(status_code=500, content={"status": "error", "detail": "Autoreflection assessment failed"})

@app.get("/api/memory/archive")
def api_memory_archive(user_id: str = "default", profile: str = "default",
                       auth=Depends(verify_api_key)):
    """Export full memory archive as markdown (v1.2.9)."""
    try:
        md = memory_agent.export_memory_to_markdown(user_id, profile)
        return {"md": md, "user_id": user_id, "profile": profile}
    except Exception as e:
        # P2-10 (v1.2.16 audit): generic error to clients; internal text logged.
        logger.error(f"api_memory_archive: {e}", exc_info=True)
        return JSONResponse(status_code=500, content={"status": "error", "detail": "Archive export failed"})

@app.post("/api/memory/{memory_type}/{memory_id}/state")
def api_set_memory_state(memory_type: str, memory_id: str,
                                req: StateRequest, auth=Depends(verify_api_key)):
    try:
        memory_agent.db.save_memory_state(
            memory_type, memory_id, req.state, reason=req.reason, source="user")
        return {"status": "ok", "memory_type": memory_type, "memory_id": memory_id, "state": req.state}
    except Exception as e:
        logger.error(f"api_set_memory_state: {e}", exc_info=True)
        return JSONResponse(status_code=500, content={"status": "error", "detail": "State update failed"})


# ── Knowledge Evolution ──
@app.get("/api/knowledge/{knowledge_id}/evolution")
def api_knowledge_evolution(knowledge_id: str, auth=Depends(verify_api_key)):
    try:
        # M-R2 fix: use the public persistence flag + store API instead of
        # reaching into the private db._conn / _persistence_enabled attrs.
        if not memory_agent.is_persistence_enabled():
            return JSONResponse(status_code=400, content={"status": "error", "detail": "Persistence not enabled"})
        chain = memory_agent.db.get_evolution_chain(knowledge_id)
        return {"knowledge_id": knowledge_id, "evolution": chain}
    except Exception as e:
        logger.error(f"api_knowledge_evolution: {e}", exc_info=True)
        return JSONResponse(status_code=500, content={"status": "error", "detail": "Evolution lookup failed"})


# ── Client memory hooks (v1.2.21) ──
# Thin, fail-open endpoints used by the Claude Code plugin hooks and the
# OpenCode plugin. They reuse the same agent and never raise to the client:
# long-term memory is an enhancement, not a dependency of the conversation.

@app.post("/api/hooks/claude")
def api_hooks_claude(request: Request, payload: Any = Body(...), auth=Depends(verify_api_key)):
    try:
        from adapters.hooks_api import handle_claude_hook
        payload = _with_identity_headers(payload, request)
        return handle_claude_hook(memory_agent, payload)
    except Exception as e:
        logger.warning("api_hooks_claude failed: %s", e, exc_info=True)
        return {}


@app.post("/api/hooks/opencode")
def api_hooks_opencode(request: Request, payload: Any = Body(...), auth=Depends(verify_api_key)):
    try:
        from adapters.hooks_api import handle_opencode_hook
        payload = _with_identity_headers(payload, request)
        return handle_opencode_hook(memory_agent, payload)
    except Exception as e:
        logger.warning("api_hooks_opencode failed: %s", e, exc_info=True)
        return {"context": "", "count": 0}


def _with_identity_headers(payload: Any, request: Request) -> Any:
    """Merge optional identity headers into a hook payload.

    HTTP hooks cannot use shell environment variables, so the plugin forwards
    ECHOMIND_HOOK_USER/PROFILE/PROJECT as headers. Explicit payload fields win.
    """
    if not isinstance(payload, dict):
        return payload
    merged = dict(payload)
    for field, header in (("user_id", "x-echomind-user"),
                          ("profile", "x-echomind-profile"),
                          ("project", "x-echomind-project")):
        if merged.get(field):
            continue
        value = request.headers.get(header)
        if value:
            merged[field] = value
    return merged


# ── MCP over HTTP (P3-1: Streamable HTTP MCP — JSON-RPC minimal viable) ──

try:
    from adapters.mcp_common import handle_mcp_request
    _MCP_AVAILABLE = True
except ImportError:
    _MCP_AVAILABLE = False

@app.post("/mcp")
async def mcp_endpoint(request: dict, http_request: Request, auth=Depends(verify_api_key)):
    # F8 (v1.2.15 audit): /mcp is a full-memory read/write surface and was
    # the only unauthenticated route; it now requires the same X-API-Key as
    # /api/* (no key configured → still open, matching verify_api_key).
    import asyncio
    if not _MCP_AVAILABLE:
        return {"jsonrpc": "2.0", "error": {"code": -32603, "message": "MCP not available"}}
    try:
        # F6 (v1.2.15 audit): per-connection client identity over HTTP —
        # initialize attribution is keyed by Mcp-Session-Id (or X-Session-Id);
        # X-Client-Name gives a per-request override for clients that never
        # send a session id.
        session_id = (http_request.headers.get("mcp-session-id", "")
                      or http_request.headers.get("x-session-id", ""))
        raw_client = http_request.headers.get("x-client-name", "").strip()
        header_client = normalize_origin_client(raw_client) if raw_client else ""
        resp = await asyncio.to_thread(handle_mcp_request, request, session_id, header_client)
        # M-7 fix + P2.7: JSON-RPC 2.0 notifications expect NO response body.
        # The old `{}` placeholder made strict clients fail to parse; an HTTP
        # transport answers a notification with an empty 202 instead.
        if resp is None:
            return Response(status_code=202)
        return resp
    except Exception as e:
        logger.error(f"mcp_endpoint: {e}", exc_info=True)
        return {"jsonrpc": "2.0", "error": {"code": -32603, "message": str(e)}}

@app.get("/mcp")
async def mcp_handshake(auth=Depends(verify_api_key)):
    return {"jsonrpc": "2.0", "result": {"protocolVersion": "2024-11-05"}}


# ── Entry ──
if __name__ == "__main__":
    port = int(sys.argv[1]) if len(sys.argv) > 1 else cfg.get("port", 8005)
    host = cfg.get("host", "127.0.0.1")
    print(f"EchoMind Memory v{get_echomind_version()} — HTTP API Mode")
    print(f"  Endpoint: http://{host}:{port}")
    print(f"  Docs:     http://{host}:{port}/docs")
    uvicorn.run(app, host=host, port=port, log_level="info")
