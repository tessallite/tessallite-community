"""Model-service startup migration gate with per-tenant isolation.

The deployment wrappers retain their explicit migration checks, but a
container can also be refreshed directly. Keeping the gate in the image makes
that path safe: the process only reaches Uvicorn after the system branch has
reached its mode-scoped Alembic head and each tenant either reaches its head or
is logged as unavailable and refused at the shared request boundary. Readiness
is derived again from the authoritative tenant row and schema stamp; this gate
does not write a second availability state.

Bug-9947: a Cloud Run service with ``minScale: 0`` starts a container on every
scale-from-zero request, so the full gate (one Alembic subprocess for the
system branch, the runtime branch and every tenant) ran before each cold
request inside a 60 s request budget. Cloud Run migrates at deploy time
(``deploy/gcp/steps/07_services.sh`` migrates system, every tenant and the
runtime schema against the held revision before promoting it), so its
manifest selects ``MODEL_SERVICE_STARTUP_MIGRATIONS=verify``: a start reads the
system stamp in-process and skips the gate when it is at ``system@head``. A
system schema that is behind, missing or unreadable runs the full gate exactly
as the default mode does, so the first start of a new image still migrates and
a direct refresh never serves a stale system schema. Tenants stay fail-closed
at the shared request boundary (``shared/db/tenant_readiness.py``) and the
runtime schema at query-router readiness (``shared/service_readiness.py``).
Compose/Core and Helm keep the default ``upgrade`` mode.

``DEPLOY_TENANTS`` selects a comma-separated subset in requested order. An
explicit selection is validated against the existing system registry before
any migration, including in verify mode. Omitted stale tenants stay refused
by the same readiness boundary; an empty selection retains all-tenant startup.
Nonempty selections containing blank tenant entries are rejected.
"""
from __future__ import annotations

import asyncio
import logging
import os

from sqlalchemy import select, text
from shared.config.bootstrap import refresh_system_snapshot
from shared.config.settings import get_settings

from shared.db.models import SystemTenant
from shared.db.session import SystemSessionLocal, normalize_tenant_db_url
from shared.db.tenant_readiness import migration_scripts
from shared.security.credential_crypto import decrypt_str
from shared.tenant_selection import select as select_tenants
from src.migration_runner import (
    AlembicMigrationError,
    run_alembic as _run_alembic,
    redact_dsn as _redact_dsn,
    tenant_schema_at_head as _tenant_schema_at_head,
)

logger = logging.getLogger(__name__)

_MODE_ENV = "MODEL_SERVICE_STARTUP_MIGRATIONS"
_UPGRADE = "upgrade"
_VERIFY = "verify"


def _safe_failure_reason(exc: BaseException) -> str:
    """Keep startup diagnostics useful without retaining connection URLs."""
    if isinstance(exc, AlembicMigrationError):
        detail = exc.redacted_stderr
    else:
        detail = f"{type(exc).__name__}: {exc}"
    return _redact_dsn(detail).strip() or type(exc).__name__


def _record_tenant_failure(
    slug: str,
    exc: BaseException,
    *,
    cause: str | None = None,
) -> None:
    reason = cause or _safe_failure_reason(exc)
    logger.error(
        "model-service tenant unavailable after startup migration failure "
        "tenant=%s cause=%s access_refused=true repair=system-admin-tenant-migration",
        slug,
        reason,
    )


def _run_startup_alembic(
    phase: str,
    *,
    tenant_slug: str = "",
    database_url: str = "",
) -> None:
    """Run one gate phase and log safe Alembic diagnostics on failure."""
    try:
        _run_alembic(
            phase,
            tenant_slug=tenant_slug,
            database_url=database_url,
        )
    except AlembicMigrationError as exc:
        logger.error(
            "model-service startup Alembic migration failed phase=%s "
            "tenant=%s target=%s stderr=%s",
            exc.phase,
            exc.tenant_slug,
            exc.target_revision,
            _redact_dsn(exc.redacted_stderr),
        )
        raise


async def _tenant_migration_targets() -> list[tuple[str, bytes]]:
    """Read every tenant's identifier and encrypted migration target.

    Inactive tenants are included deliberately. They remain persisted schema
    owners and must not be left behind when an image is refreshed and later
    reactivated. Decryption belongs immediately before each migration, so the
    parent never retains every tenant's plaintext URL at once.
    """
    async with SystemSessionLocal() as session:
        result = await session.execute(
            select(SystemTenant).order_by(SystemTenant.slug)
        )
        tenants = result.scalars().all()
        return [(tenant.slug, tenant.encrypted_db_url) for tenant in tenants]


async def migrate_before_serve() -> None:
    """Migrate system, then runtime, and isolate tenant migration failures."""
    # Bug-12404: an explicit selection must be checked before ANY migration.
    # The registry must already exist to select tenants; an unreadable registry
    # fails closed. Default startup still bootstraps a fresh system first.
    targets = None
    requested = os.environ.get("DEPLOY_TENANTS", "")
    if requested:
        registered = await _tenant_migration_targets()
        chosen, left_out, unknown = select_tenants([slug for slug, _ in registered], requested)
        if unknown:
            logger.error("not a registered tenant: %s; no startup migrations run", ", ".join(unknown))
            raise ValueError("DEPLOY_TENANTS names an unregistered tenant")
        if left_out:
            logger.warning("not upgraded in this deploy: %s; stale tenant sessions remain refused",
                           ", ".join(left_out))
        by_slug = dict(registered)
        targets = [(slug, by_slug[slug]) for slug in chosen]

    logger.info("running model-service system migration before serving")
    _run_startup_alembic("system")
    # Once the system schema exists, honour its configured admin timeout for
    # tenant migrations just as the authenticated migration endpoint does.
    await refresh_system_snapshot()

    # Bug-10511: Core starts query-router only once this gate has passed, so the
    # runtime (receipts + working tables) schema reaches head here, fail closed,
    # instead of after Core already reports ready. A deployment without the
    # runtime database configured keeps the explicit /migrate/runtime step.
    runtime_url = str(get_settings().RUNTIME_MIGRATION_DATABASE_URL or "").strip()
    if runtime_url:
        logger.info("running runtime migration before serving")
        _run_startup_alembic("runtime", database_url=runtime_url)
    else:
        logger.warning(
            "runtime migration skipped before serving: "
            "RUNTIME_MIGRATION_DATABASE_URL is not configured"
        )

    if targets is None:
        targets = await _tenant_migration_targets()
    logger.info("running tenant migrations before serving (tenants=%d)", len(targets))
    failed_tenants: list[str] = []
    for slug, encrypted_url in targets:
        logger.info("running tenant migration before serving (tenant=%s)", slug)
        stored_url = database_url = None
        phase = "decrypt"
        try:
            stored_url = decrypt_str(encrypted_url)
            phase = "migrate"
            database_url = normalize_tenant_db_url(stored_url, slug)
            if await _tenant_schema_at_head(tenant_slug=slug, database_url=database_url):
                logger.info("tenant schema verified at head before serving (tenant=%s)", slug)
            else:
                _run_startup_alembic(
                    "tenant",
                    tenant_slug=slug,
                    database_url=database_url,
                )
        except Exception as exc:  # noqa: BLE001 — isolate this tenant only
            failed_tenants.append(slug)
            _record_tenant_failure(
                slug,
                exc,
                cause=(
                    "stored DB credentials cannot be decrypted with configured keys"
                    if phase == "decrypt" else None
                ),
            )
        finally:
            # Release our references after this subprocess. Python strings are
            # not securely zeroised; the existing environment handoff is kept.
            stored_url = database_url = None

    logger.info(
        "model-service startup migration gate passed; healthy tenants are "
        "available and failed tenants remain refused until repaired "
        "(unavailable=%d)",
        len(failed_tenants),
    )


def _startup_mode() -> str:
    """Selected gate mode; anything unrecognised keeps the full upgrade gate."""
    raw = os.environ.get(_MODE_ENV, "").strip().lower()
    if raw in ("", _UPGRADE):
        return _UPGRADE
    if raw == _VERIFY:
        return _VERIFY
    logger.warning(
        "%s=%r is not 'upgrade' or 'verify'; running the full migration gate",
        _MODE_ENV,
        raw,
    )
    return _UPGRADE


async def _system_schema_at_head() -> bool:
    """True only when tess_system carries exactly the image's system@head.

    Every other outcome (missing or unreadable stamp, unresolvable graph, older
    or unknown revision, database error) returns False so the caller runs the
    full gate instead of serving on an unverified schema.
    """
    try:
        head = migration_scripts().get_revision("system@head")
        if head is None or not head.revision:
            return False
        async with SystemSessionLocal() as session:
            result = await session.execute(
                text("SELECT version_num FROM tess_system.alembic_version")
            )
            rows = list(result.scalars().all())
    except Exception as exc:  # noqa: BLE001 — fall back to the full gate
        logger.info(
            "system schema stamp could not be verified (%s); running the full gate",
            type(exc).__name__,
        )
        return False
    return len(rows) == 1 and str(rows[0]) == str(head.revision)


async def startup_gate() -> None:
    """Run the gate in the configured mode (see the module docstring)."""
    # Explicit tenant upgrades must not be skipped by the system-only fast
    # verification mode, including validation of unknown tenant names.
    if (not os.environ.get("DEPLOY_TENANTS", "")
            and _startup_mode() == _VERIFY and await _system_schema_at_head()):
        logger.info(
            "model-service startup migration gate verified: system schema at "
            "head; tenant and runtime schemas are migrated by the deployment "
            "step and refused at their own boundaries while behind (mode=verify)"
        )
        return
    await migrate_before_serve()


def main() -> None:
    """Run the gate as the container entrypoint's pre-serve process."""
    logging.basicConfig(level=logging.INFO)
    try:
        asyncio.run(startup_gate())
    except Exception as exc:
        # DB/driver exceptions can contain connection URLs. The phase and tenant
        # are logged above; never print exception details containing credentials.
        logger.error(
            "model-service startup migration gate failed (%s); refusing to serve",
            type(exc).__name__,
        )
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
