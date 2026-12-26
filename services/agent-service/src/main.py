"""
Tessallite Agent Service — FastAPI entry point.

Project-scoped conversational agent backend. Phase Agent-A1 ships the
service skeleton, schema, and conversation/turn store. Real LLM calls
arrive in Phase B; SSE + outbound webhooks in Phase C.

Surfaces:
  - Internal (chat page)   — tenant session cookie auth
  - External (downstream)  — project-scoped API key auth (Phase C)

This file mirrors the layout of model-service / query-router / scheduler.
"""
from __future__ import annotations

import logging
import sys
from contextlib import asynccontextmanager
from typing import AsyncGenerator

# Configure stderr logging before importing routers so operational INFO
# records (such as interrupted async reviews and webhook dispatches) reach
# process logs under Uvicorn's default config while third-party HTTP/SDK
# loggers remain at WARNING and do not emit request URLs or credentials.
logging.basicConfig(
    stream=sys.stderr,
    level=logging.WARNING,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
for _app_logger_name in ("src", "shared"):
    logging.getLogger(_app_logger_name).setLevel(logging.INFO)

from fastapi import FastAPI, Request, Response
from fastapi.middleware.cors import CORSMiddleware

from shared.config.bootstrap import keep_system_snapshot_current, refresh_system_snapshot
from shared.db.tenant_readiness import prime_tenant_readiness
from shared.config.settings import get_settings
from shared.db.session import TenantRequestSessionMiddleware
from shared.metrics import PrometheusMiddleware, metrics_response
from shared.service_readiness import probe_metadata_database
from src.webhooks.dispatcher import close_client as _close_webhook_client
from src.webhooks.dispatcher import init_client as _init_webhook_client
from src.api import (
    agent_config,
    agent_log,
    conversations,
    eval as eval_api,
    kpis,
    maintenance,
    personas,
    query_shapes,
    rubrics,
    webhooks,
)

settings = get_settings()


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
    await refresh_system_snapshot(service="agent-service")
    # Bug-11288: load the migration graph now, not in the first tenant request.
    prime_tenant_readiness()
    from shared.core_restart import recover_owner
    from src.core_restart_recovery import recover

    await recover_owner("agent-service", recover)
    # QSE-17 / Bug-10094: report projects whose stored query-shape document
    # fails this platform version's validation. Report-only; never blocks start.
    from src.planning.registry_sweep import sweep_stored_shape_registries

    try:
        await sweep_stored_shape_registries()
    except Exception:
        logging.getLogger(__name__).exception("Query-shape revalidation sweep failed")
    # Bug-5756 — initialise the shared httpx client for webhook dispatch.
    await _init_webhook_client()
    async with keep_system_snapshot_current():
        yield
    await _close_webhook_client()


app = FastAPI(
    title="Tessallite Agent Service",
    version="0.1.0",
    description=(
        "Project-scoped conversational agent backend. Phase A: scaffolding "
        "+ canned responses. Phase B: real LLM. Phase C: public surface."
    ),
    lifespan=lifespan,
)

# ---------------------------------------------------------------------------
# Rate limiting — deliberately NOT attached here.
# Per docs/architecture/architecture_rate-limit-placement.md (user decision
# 2026-08-14), the per-tenant request-rate throttle lives where USER QUERIES
# enter (the gateway), not on this service. Agent-service is LLM-bound; its
# real exposure is LLM COST, already guarded by per-project budget/spend
# controls (Bug-6334, api/eval.py cost ledger), not by request rate. A
# request-rate limiter here would not bound that cost and is not re-added.
# ---------------------------------------------------------------------------

origins = [o.strip() for o in settings.CORS_ORIGINS.split(",") if o.strip()]
embed_origins = [o.strip() for o in settings.ALLOWED_EMBED_ORIGINS.split(",") if o.strip()]
origins = list(dict.fromkeys(origins + embed_origins))
from shared.auth.csrf import BROWSER_CORS_HEADERS, CSRFMiddleware
# Register first so ownership starts in the route task, inside BaseHTTPMiddleware.
app.add_middleware(TenantRequestSessionMiddleware)
app.add_middleware(
    CORSMiddleware,
    allow_origins=origins,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=[*BROWSER_CORS_HEADERS, "Idempotency-Key"],
)
app.add_middleware(CSRFMiddleware)
app.add_middleware(PrometheusMiddleware, service_name="agent-service")

PREFIX = "/api/v1"

app.include_router(agent_config.router, prefix=PREFIX)
app.include_router(query_shapes.router, prefix=PREFIX)
app.include_router(conversations.router, prefix=PREFIX)
app.include_router(personas.router, prefix=PREFIX)
app.include_router(rubrics.router, prefix=PREFIX)
app.include_router(webhooks.router, prefix=PREFIX)
app.include_router(kpis.router, prefix=PREFIX)
app.include_router(eval_api.router, prefix=PREFIX)
app.include_router(maintenance.router, prefix=PREFIX)
app.include_router(agent_log.router, prefix=PREFIX)


async def _metadata_db_ready() -> tuple[bool, str]:
    return await probe_metadata_database()


@app.get("/health")
async def health() -> dict:
    return {"status": "ok", "service": "agent-service"}


@app.get("/liveness")
async def liveness() -> dict:
    return {"status": "ok", "service": "agent-service"}


@app.get("/readiness")
async def readiness(response: Response) -> dict:
    """Return 503 when agent-service's direct metadata dependency is unavailable."""
    body: dict = {"status": "ok", "service": "agent-service"}
    ready, detail = await _metadata_db_ready()
    if not ready:
        body["status"] = "degraded"
        body["detail"] = "metadata database unreachable"
        response.status_code = 503
        logging.getLogger(__name__).error(
            "agent-service /readiness DEGRADED — metadata DB unavailable: %s", detail
        )
    return body


@app.get("/metrics", include_in_schema=False)
async def prometheus_metrics(request: Request):
    return metrics_response(request)
