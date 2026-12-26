"""
Tessallite Model Service — FastAPI application entry point.

Registers all API routers.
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

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.exception_handlers import http_exception_handler
from fastapi.middleware.cors import CORSMiddleware

from shared.auth.csrf import BROWSER_CORS_HEADERS, CSRFMiddleware
from shared.auth.lockout import AccountLocked
from shared.config.bootstrap import keep_system_snapshot_current, refresh_system_snapshot
from shared.db.tenant_readiness import prime_tenant_readiness
from shared.config.settings import get_settings
from shared.db.model_draft_revision import (
    MODEL_REVISION_CONFLICT_HEADER,
    MODEL_REVISION_HEADER,
    EditorRevisionMiddleware,
)
from shared.metrics import RATE_LIMIT_REJECTIONS, PrometheusMiddleware, metrics_response
from shared.middleware.rate_limiter import attach_limiter, build_limiter
from shared.db.session import TenantRequestSessionMiddleware
from shared.service_readiness import probe_metadata_database
from src.kpi_deploy_resolver import KpiSnapshotInvalidError
from src.api import (
    access,
    admin,
    aggregates,
    alerts,
    alias_map,
    analytics,
    audit,
    auth,
    auth_windows,
    calendar,
    connections,
    conformed_dimensions,
    data_quality,
    data_tags,
    atscale_import,
    catalog_import,
    collibra,
    solidatus,
    cube_import,
    dbt_import,
    dimensions,
    fact_groups,
    fact_group_assistant,
    edition,
    embed,
    downstream_assets,
    export,
    field_compatibility,
    git_settings,
    glossary,
    group_mappings,
    hierarchies,
    impact_analysis,
    impact_scan,
    import_export,
    pat_tokens,
    joins,
    kpis,
    license_alerts,
    definition_resolve,
    project_import_export,
    yaml_export,
    lineage,
    llm_config,
    logs,
    lookml_export,
    measures,
    metrics,
    model_docs,
    model_settings,
    models,
    named_sets,
    named_queries,
    notifications,
    odc,
    parameters,
    personas,
    pivot_views,
    pockets,
    preferences,
    project_settings,
    projects,
    refresh,
    join_population_health,
    row_security,
    saved_queries,
    scheduler_config,
    scratchpad_measures,
    hierarchy_health,
    schema_changes,
    schema_drift,
    security_audit,
    sources,
    source_updates,
    sso,
    system_settings,
    system_logs,
    system_log_ingest,
    webhooks,
    table_attributes,
    table_preview,
    tables,
    targets,
    tenant_branding,
    tenants,
    xmla_windows_settings,
    user_defined_attributes,
    translations,
    validation,
    versions,
)

settings = get_settings()
settings.require_system_admin_password()




@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
    # startup
    await refresh_system_snapshot(service="model-service")
    # Bug-11288: load the migration graph now, not in the first tenant request.
    prime_tenant_readiness()
    # Build the license manager from the persisted (UI-fed) license in the system
    # DB so the edition/limits + any enforcement reflect it without a restart.
    try:
        from src.licensing_guard import (
            reload_license_manager,
            report_ignored_unlimited_setting,
            report_unsupported_public_keys_env,
        )
        # Bug-9223: the removed LICENSE_PUBLIC_KEYS setting is ignored; say so once.
        report_unsupported_public_keys_env()
        report_ignored_unlimited_setting()
        await reload_license_manager()
    except Exception:  # noqa: BLE001 — never block startup on license load
        logging.getLogger(__name__).warning("license manager load failed", exc_info=True)
    # Bug-9225: fail-FAST on an SSO deployment with no public origin. A
    # redirect-based backend in AUTH_BACKENDS must publish an absolute callback
    # address to the identity provider, which comes from PUBLIC_BASE_URL and is
    # never derived from a request header. Deliberately NOT caught: an install
    # that names saml/oidc without it is not finished, and the operator should
    # learn that here rather than from a failed sign-in weeks later.
    from src.api.sso import sso_startup_validate
    sso_startup_validate()
    async with keep_system_snapshot_current():
        yield
    # Shutdown (shared/config/shutdown_budget.py): flush source pools.
    from shared.config.shutdown_budget import run_shutdown_cleanup
    from shared.source_pool import close_all_pools
    from src.api.named_set_worker import drain_preparation_workers

    await close_all_pools()
    await run_shutdown_cleanup([("named-set workers", drain_preparation_workers)], logging.getLogger(__name__))


def create_app() -> FastAPI:
    """Build and return a fully-wired model-service FastAPI application.

    The module-level ``app`` singleton (``app = create_app()`` below) is the
    process application; ``uvicorn src.main:app`` and every
    ``from src.main import app`` import keep the identical, fully-wired app —
    this factory only makes that same wiring constructible on demand.

    Tests that must assert route/middleware wiring against a clean, unpolluted
    instance build their own app via this factory instead of inspecting the
    process-global ``app``. The global is shared by every test in the process
    and can, in principle, be mutated by a sibling (route table, dependency
    overrides, openapi cache), which makes any assertion read off it fragile to
    collection order. Building a fresh app removes that whole class — see
    ``tests/test_body_fk_scope_p3c.py::test_every_guarded_route_takes_its_scope_ids_from_the_path``.

    Bug-9002 correction (2026-08-13): this factory is real, independent
    hardening, but it was NOT what fixed that test's standing CI-red failure.
    The actual cause was FastAPI version drift — CI's editable install
    (``uv pip install -e ".[dev]"``) does not read ``uv.lock`` and floated past
    the pinned 0.136.1, and a newer FastAPI's ``include_router()`` stopped
    flattening an included router's routes into ``APIRoute`` instances on
    ``.routes`` (wrapping them in ``_IncludedRouter`` instead), which broke
    ``isinstance(route, APIRoute)`` route-inspection on a FRESH ``create_app()``
    instance identically to the global — no sibling pollution required,
    reproduced in single-test isolation. Fixed by pinning ``fastapi==0.136.1``
    in CI's install step (``.github/workflows/ci.yml``, every
    ``python-tests-*`` job) and in ``scripts/run-like-ci.sh``, not in this
    module. See ``docs/execution/issue-intake/2026-08-12-model-service-ci-route-matrix-test-isolation-failure.md``
    for the full reproduction.
    """
    app = FastAPI(
        title="Tessallite Model Service",
        version="0.1.0",
        description="Semantic model management, metadata, and lineage for Tessallite.",
        lifespan=lifespan,
    )
    app.state.require_directory_account = auth.require_directory_account
    app.state.resolve_pat_access = auth.resolve_pat_access

    @app.exception_handler(AccountLocked)
    async def account_locked(request: Request, exc: AccountLocked) -> Response:
        # Discovery can recover from a locked tenant before reaching this handler.
        RATE_LIMIT_REJECTIONS.inc()
        return await http_exception_handler(request, exc)

    @app.exception_handler(KpiSnapshotInvalidError)
    async def invalid_kpi_snapshot(request: Request, exc: KpiSnapshotInvalidError) -> Response:
        # Nested KPI evaluation and history reads also resolve deployed definitions.
        return await http_exception_handler(
            request, HTTPException(status_code=409, detail=f"{exc.error_code}: {exc}"),
        )

    # -----------------------------------------------------------------------
    # Model Builder draft revision. The route runs in the request context
    # this middleware binds so a write
    # made from a stale view of the model draft is refused with 409.
    # -----------------------------------------------------------------------
    # Register first so ownership starts in the route task, inside BaseHTTPMiddleware.
    app.add_middleware(TenantRequestSessionMiddleware)
    app.add_middleware(EditorRevisionMiddleware)

    # -----------------------------------------------------------------------
    # Rate limiting — LOGIN-ONLY on this service.
    # Per docs/architecture/architecture_rate-limit-placement.md (user decision
    # 2026-08-14), the per-tenant request-rate throttle for USER QUERIES lives on
    # the gateway, NOT on the operational/metadata API: attaching the blanket
    # limiter here throttled the model builder's own operational-DB metadata reads
    # (one /tables/{id}/attributes call per table) and 429'd on model-open. But
    # this service OWNS the SPA/direct auth endpoints (/auth/login[/discover],
    # /auth/system/login), whose brute-force protection (rate_limit.login_per_minute)
    # must NOT be dropped with it. login_only=True keeps that login throttle and
    # passes the operational API through un-throttled. Other user-query surfaces
    # here keep their own scoped limits (ad-hoc KPI: rate_limit.adhoc_kpi_per_minute
    # in api/kpis.py).
    # -----------------------------------------------------------------------
    attach_limiter(app, build_limiter(), login_only=True)

    # -----------------------------------------------------------------------
    # CORS
    # -----------------------------------------------------------------------
    origins = [o.strip() for o in settings.CORS_ORIGINS.split(",") if o.strip()]
    embed_origins = [o.strip() for o in settings.ALLOWED_EMBED_ORIGINS.split(",") if o.strip()]
    origins = list(dict.fromkeys(origins + embed_origins))
    app.add_middleware(
        CORSMiddleware,
        allow_origins=origins,
        allow_credentials=True,
        allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
        allow_headers=[*BROWSER_CORS_HEADERS, "X-Impact-Acknowledged", MODEL_REVISION_HEADER],
        expose_headers=[
            MODEL_REVISION_HEADER, MODEL_REVISION_CONFLICT_HEADER,
            "X-Tessallite-Export-Truncated", "X-Tessallite-Export-Row-Cap",
        ],
    )
    app.add_middleware(CSRFMiddleware)
    app.add_middleware(PrometheusMiddleware, service_name="model-service")

    # -----------------------------------------------------------------------
    # Routers
    # -----------------------------------------------------------------------
    PREFIX = "/api/v1"

    app.include_router(admin.router, prefix=PREFIX)
    app.include_router(system_logs.router, prefix=PREFIX)
    app.include_router(system_log_ingest.router, prefix=PREFIX)
    app.include_router(analytics.router, prefix=PREFIX)
    app.include_router(audit.router, prefix=PREFIX)
    app.include_router(auth.router, prefix=PREFIX)
    app.include_router(auth.internal_router)
    app.include_router(license_alerts.internal_router)
    app.include_router(pat_tokens.router, prefix=PREFIX)
    app.include_router(auth_windows.router, prefix=PREFIX)
    app.include_router(tenants.router, prefix=PREFIX)
    app.include_router(xmla_windows_settings.router, prefix=PREFIX)
    app.include_router(projects.router, prefix=PREFIX)
    app.include_router(edition.router, prefix=PREFIX)
    app.include_router(access.router, prefix=PREFIX)
    app.include_router(connections.router, prefix=PREFIX)
    app.include_router(models.router, prefix=PREFIX)
    app.include_router(pockets.router, prefix=PREFIX)
    app.include_router(sources.router, prefix=PREFIX)
    app.include_router(source_updates.router, prefix=PREFIX)
    app.include_router(calendar.router, prefix=PREFIX)
    app.include_router(tables.router, prefix=PREFIX)
    app.include_router(tables.batch_router, prefix=PREFIX)
    app.include_router(table_preview.router, prefix=PREFIX)
    app.include_router(table_attributes.router, prefix=PREFIX)
    app.include_router(user_defined_attributes.router, prefix=PREFIX)
    app.include_router(targets.router, prefix=PREFIX)
    app.include_router(hierarchies.router, prefix=PREFIX)
    app.include_router(dimensions.router, prefix=PREFIX)
    app.include_router(conformed_dimensions.router, prefix=PREFIX)
    app.include_router(fact_groups.router, prefix=PREFIX)
    app.include_router(fact_group_assistant.router, prefix=PREFIX)
    app.include_router(dimensions.bulk_router, prefix=PREFIX)
    app.include_router(measures.router, prefix=PREFIX)
    app.include_router(definition_resolve.router, prefix=PREFIX)
    app.include_router(field_compatibility.router, prefix=PREFIX)
    app.include_router(named_sets.router, prefix=PREFIX)
    app.include_router(named_queries.router, prefix=PREFIX)
    app.include_router(kpis.router, prefix=PREFIX)
    app.include_router(kpis.internal_router)
    app.include_router(joins.router, prefix=PREFIX)
    app.include_router(parameters.router, prefix=PREFIX)
    app.include_router(personas.router, prefix=PREFIX)
    app.include_router(aggregates.router, prefix=PREFIX)
    app.include_router(row_security.router, prefix=PREFIX)
    app.include_router(refresh.router, prefix=PREFIX)
    app.include_router(refresh.model_refresh_router, prefix=PREFIX)
    app.include_router(saved_queries.router, prefix=PREFIX)
    app.include_router(pivot_views.router, prefix=PREFIX)
    app.include_router(alerts.router, prefix=PREFIX)
    app.include_router(alerts.revalidate_router, prefix=PREFIX)
    app.include_router(lineage.router, prefix=PREFIX)
    app.include_router(logs.router, prefix=PREFIX)
    app.include_router(notifications.router, prefix=PREFIX)
    app.include_router(notifications.tenant_router, prefix=PREFIX)
    app.include_router(preferences.router, prefix=PREFIX)
    app.include_router(preferences.project_router, prefix=PREFIX)
    app.include_router(metrics.router, prefix=PREFIX)
    app.include_router(export.router, prefix=PREFIX)
    app.include_router(scheduler_config.router, prefix=PREFIX)
    app.include_router(llm_config.router, prefix=PREFIX)
    app.include_router(system_settings.router, prefix=PREFIX)
    app.include_router(project_settings.router, prefix=PREFIX)
    app.include_router(model_settings.router, prefix=PREFIX)
    app.include_router(join_population_health.router, prefix=PREFIX)
    app.include_router(git_settings.router, prefix=PREFIX)
    app.include_router(git_settings.project_router, prefix=PREFIX)
    app.include_router(glossary.router, prefix=PREFIX)
    app.include_router(glossary.public_router, prefix=PREFIX)
    app.include_router(translations.router, prefix=PREFIX)
    app.include_router(alias_map.router, prefix=PREFIX)
    app.include_router(versions.router, prefix=PREFIX)
    app.include_router(import_export.router, prefix=PREFIX)
    app.include_router(lookml_export.router, prefix=PREFIX)
    app.include_router(project_import_export.router, prefix=PREFIX)
    app.include_router(yaml_export.router, prefix=PREFIX)
    app.include_router(dbt_import.router, prefix=PREFIX)
    app.include_router(cube_import.router, prefix=PREFIX)
    app.include_router(atscale_import.router, prefix=PREFIX)
    app.include_router(catalog_import.router, prefix=PREFIX)
    app.include_router(collibra.router, prefix=PREFIX)
    app.include_router(solidatus.router, prefix=PREFIX)
    app.include_router(embed.router, prefix=PREFIX)
    app.include_router(sso.router, prefix=PREFIX)
    app.include_router(group_mappings.router, prefix=PREFIX)
    app.include_router(webhooks.router, prefix=PREFIX)
    app.include_router(hierarchy_health.router, prefix=PREFIX)
    app.include_router(schema_changes.router, prefix=PREFIX)
    app.include_router(schema_drift.router, prefix=PREFIX)
    app.include_router(security_audit.router, prefix=PREFIX)
    app.include_router(data_quality.router, prefix=PREFIX)
    app.include_router(data_tags.router, prefix=PREFIX)
    app.include_router(data_tags.restriction_router, prefix=PREFIX)
    app.include_router(downstream_assets.router, prefix=PREFIX)
    app.include_router(downstream_assets.query_ref_router, prefix=PREFIX)
    app.include_router(impact_scan.router, prefix=PREFIX)
    app.include_router(impact_analysis.router, prefix=PREFIX)
    app.include_router(validation.router, prefix=PREFIX)
    # Bug-8986: refresh-progress stream removed by owner decision (module deleted).
    app.include_router(tenant_branding.router, prefix=PREFIX)
    app.include_router(model_docs.router, prefix=PREFIX)
    app.include_router(scratchpad_measures.router, prefix=PREFIX)
    app.include_router(odc.router, prefix=PREFIX)

    async def _metadata_db_ready() -> tuple[bool, str]:
        """Cheap serving-readiness ping (F-030-01). Process liveness is ``/liveness``."""
        return await probe_metadata_database()

    @app.get("/liveness")
    async def liveness() -> dict:
        return {"status": "ok", "service": "model-service"}

    @app.get("/readiness")
    async def readiness(response: Response) -> dict:
        """Bounded metadata-database readiness without changing ``/health``."""
        body: dict = {"status": "ok", "service": "model-service"}
        ready, detail = await _metadata_db_ready()
        if not ready:
            body["status"] = "degraded"
            body["detail"] = "metadata database unreachable"
            response.status_code = 503
            logging.getLogger(__name__).error(
                "model-service /readiness DEGRADED — metadata DB unavailable: %s",
                detail,
            )
        return body

    @app.get("/health")
    async def health(response: Response) -> dict:
        """Serving readiness: 503 when the metadata database cannot be reached.

        F-030-01 / F-105-12: a 200 here used to mean only "uvicorn is running".
        Compose, Helm, GCP smoke, and the SPA ``/health`` front door treat this
        status code as "the control plane can serve". Keep ``/liveness`` process-only.
        """
        body: dict = {"status": "ok", "service": "model-service"}
        ready, detail = await _metadata_db_ready()
        # G-028-01: surface the Alembic stamp when readable. Do NOT 503 on a
        # missing stamp — local deploy starts this process before migrations.
        try:
            from sqlalchemy import text as _text

            from shared.db.session import SystemSessionLocal as _Sys

            async with _Sys() as session:
                # The system stamp lives in tess_system (as startup_migrations
                # reads it); unqualified, every health probe logged an error.
                row = await session.execute(
                    _text("SELECT version_num FROM tess_system.alembic_version")
                )
                rev = row.scalar()
            if rev:
                body["schema_revision"] = str(rev)
        except Exception:  # noqa: BLE001 — health must never raise
            body["schema_revision"] = None
        if not ready:
            body["status"] = "degraded"
            body["detail"] = "metadata database unreachable"
            response.status_code = 503
            logging.getLogger(__name__).error(
                "model-service /health DEGRADED — metadata DB unreachable: %s", detail
            )
        return body

    @app.get("/metrics", include_in_schema=False)
    async def prometheus_metrics(request: Request):
        return metrics_response(request)

    return app


app = create_app()
