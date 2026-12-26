"""
Tessallite Query Router — FastAPI application entry point.
"""
from __future__ import annotations

import logging
import sys

logging.basicConfig(
    stream=sys.stderr,
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)

from contextlib import asynccontextmanager
from typing import AsyncGenerator

from fastapi import FastAPI, Request, Response
from fastapi.middleware.cors import CORSMiddleware

from shared.config.bootstrap import keep_system_snapshot_current, refresh_system_snapshot
from shared.config.settings import get_settings
from shared.db.session import TenantRequestSessionMiddleware
from shared.metrics import PrometheusMiddleware, metrics_response
from shared.service_readiness import probe_metadata_database, probe_runtime_database
from src.api.connection_introspect import router as conn_introspect_router
from src.api.drill_routes import router as drill_router
from src.api.headless import router as headless_router
from src.api.introspect import router as introspect_router
from src.api.source_table_probe import router as source_table_probe_router
from src.api.plugin import router as plugin_router
from src.api.fact_group_answer import router as fact_group_answer_router
from src.api.routes import configure_result_cache, router as query_router
from src.api.text_order import router as text_order_router
from src.api.workload_binding import router as workload_binding_router
from src.api.workarea_status import router as workarea_status_router
from src.routing.cross_connection_parity import configure_collation_cache

settings = get_settings()


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
    await refresh_system_snapshot(service="query-router")
    configure_result_cache()
    configure_collation_cache()
    from shared.core_restart import recover_owner
    from src.core_restart_recovery import recover

    await recover_owner("query-router", recover)
    async with keep_system_snapshot_current():
        yield
    # Shutdown (shared/config/shutdown_budget.py): flush source pools first,
    # then close the runtime receipt database, best effort.
    from shared.config.shutdown_budget import run_shutdown_cleanup
    from shared.db.runtime import close_runtime_database
    from shared.source_pool import close_all_pools

    await close_all_pools()
    await run_shutdown_cleanup(
        [("runtime database", close_runtime_database)], logging.getLogger(__name__),
    )


app = FastAPI(
    title="Tessallite Query Router",
    version="0.1.0",
    description="Intercepts queries, routes to aggregates or source, executes and returns results.",
    lifespan=lifespan,
)

origins = [o.strip() for o in settings.CORS_ORIGINS.split(",") if o.strip()]
from shared.auth.csrf import BROWSER_CORS_HEADERS, CSRFMiddleware
# Register first so ownership starts in the route task, inside BaseHTTPMiddleware.
app.add_middleware(TenantRequestSessionMiddleware)
app.add_middleware(
    CORSMiddleware,
    allow_origins=origins,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=list(BROWSER_CORS_HEADERS),
)
app.add_middleware(CSRFMiddleware)
app.add_middleware(PrometheusMiddleware, service_name="query-router")
# Bug-9127: outermost, so QueryLog.response_ms covers the whole request.
from src.logging.request_timing import RequestTimingMiddleware
app.add_middleware(RequestTimingMiddleware)

app.include_router(query_router, prefix="/api/v1")
app.include_router(text_order_router, prefix="/api/v1")
app.include_router(fact_group_answer_router, prefix="/api/v1")
app.include_router(workload_binding_router, prefix="/api/v1")
app.include_router(workarea_status_router, prefix="/api/v1")
app.include_router(drill_router, prefix="/api/v1")
app.include_router(introspect_router, prefix="/api/v1")
app.include_router(source_table_probe_router, prefix="/api/v1")
app.include_router(conn_introspect_router, prefix="/api/v1")
app.include_router(headless_router)
app.include_router(plugin_router)


async def _metadata_db_ready() -> tuple[bool, str]:
    """Cheap metadata readiness ping (F-030-01). Process liveness is ``/liveness``."""
    return await probe_metadata_database()


async def _runtime_db_ready() -> tuple[bool, str]:
    """Bug-10050: the runtime database is required: the working tables of combined answers live there."""
    return await probe_runtime_database()


async def _serving_dependencies_ready() -> tuple[bool, str]:
    """Both metadata and runtime must be reachable for serving readiness."""
    meta_ok, meta_detail = await _metadata_db_ready()
    if not meta_ok:
        return False, f"metadata database unreachable: {meta_detail}"
    runtime_ok, runtime_detail = await _runtime_db_ready()
    if not runtime_ok:
        return False, f"runtime database unreachable: {runtime_detail}"
    return True, "ok"


@app.get("/liveness")
async def liveness() -> dict:
    return {"status": "ok", "service": "query-router"}


@app.get("/readiness")
async def readiness(response: Response) -> dict:
    """Serving readiness: the metadata database and the runtime database."""
    body: dict = {"status": "ok", "service": "query-router"}
    ready, detail = await _serving_dependencies_ready()
    if not ready:
        body["status"] = "degraded"
        body["detail"] = detail
        response.status_code = 503
        logging.getLogger(__name__).error(
            "query-router /readiness DEGRADED — %s", detail
        )
    return body


@app.get("/health")
async def health(response: Response) -> dict:
    """Serving readiness for orchestrators (Compose/Helm/GCP/SPA front door).

    F-030-01 / F-105-12 / Bug-10050: 200 means the query path can serve —
    metadata reachable **and** runtime receipt DB reachable. Keep
    ``/liveness`` process-only.
    """
    body: dict = {"status": "ok", "service": "query-router"}
    ready, detail = await _serving_dependencies_ready()
    if not ready:
        body["status"] = "degraded"
        body["detail"] = detail
        response.status_code = 503
        logging.getLogger(__name__).error(
            "query-router /health DEGRADED — %s", detail
        )
    return body


@app.get("/metrics", include_in_schema=False)
async def prometheus_metrics(request: Request):
    return metrics_response(request)
