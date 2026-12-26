"""
Admin routes — database migrations and credential rotation.

GET  /admin/migrate/budget          — report this runner's schema upgrade deadline
POST /admin/migrate/system          — run system schema migrations (Alembic)
POST /admin/migrate/tenant/{slug}   — run tenant schema migrations (Alembic)
POST /admin/rotate-credentials      — re-encrypt all stored credentials with the current key
"""
from __future__ import annotations

import asyncio
import base64
import logging
import time
from contextlib import aclosing
from subprocess import TimeoutExpired

from fastapi import APIRouter, Body, Depends, HTTPException, Request, status
from fastapi.routing import APIRoute
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import load_only

from shared.audit.logger import audit_required
from shared.audit.system import system_audit
from shared.config.settings import get_settings
from shared.db.models import (
    CollibraConnection,
    LLMProviderConfig,
    LocalUser,
    PersonalAccessToken,
    PhysicalCleanupTask,
    ProjectAgentConfig,
    ProjectConnection,
    ProjectSetting,
    SolidatusConnection,
    SystemTenant,
    TenantSetting,
    WebhookDelivery,
    WebhookEndpoint,
)
from shared.db.session import get_system_db, get_tenant_maintenance_db, normalize_tenant_db_url
from shared.db.tenant_readiness import raise_tenant_readiness_error
from shared.licensing.errors import LicenseError
from shared.licensing.loader import build_registry
from shared.licensing.verify import verify_license
from shared.physical_cleanup import RETRYABLE_STATUSES as CLEANUP_RETRYABLE_STATUSES
from shared.security.credential_crypto import decrypt_str, re_encrypt_blob
from shared.webhooks.dispatcher import emit_webhook_logged as emit_webhook
from shared.webhooks.dispatcher import rekey_destination_url
from src.migration_runner import (
    AlembicMigrationError,
    MigrationDeadlineExceeded,
    migration_timeout_seconds,
    run_alembic as _run_alembic,
    tenant_schema_at_head as _tenant_schema_at_head,
)
from src.api.git_settings import GIT_REMOTE_SETTING_KEY
from src.auth import ntlm_password
from src.auth.sso_overlay import SSO_CONFIG_KEY
from src.auth.middleware import CurrentUser, require_system_admin
from src.licensing_guard import (
    clear_license_doc,
    _ensure_fresh_manager,
    get_license_manager,
    installed_license_source,
    license_public_keys,
    license_status,
    load_license_doc_from_db,
    reload_license_manager,
    store_license_doc,
)

settings = get_settings()
router = APIRouter(prefix="/admin", tags=["admin"], dependencies=[Depends(require_system_admin)])
logger = logging.getLogger(__name__)


class MigrationBudget(BaseModel):
    timeout_seconds: int
    request_timeout_seconds: int


class _MigrationRoute(APIRoute):
    def get_route_handler(self):
        handler = super().get_route_handler()

        async def handle(request: Request):
            # Start before dependency resolution. Discovery, readiness and
            # Alembic share the budget, including time already spent in auth.
            started = time.monotonic()
            seconds = migration_timeout_seconds()
            request.state.migration_budget = seconds
            request.state.migration_deadline = started + seconds
            budget = asyncio.timeout(max(0, request.state.migration_deadline - time.monotonic()))
            try:
                async with budget:
                    response = await handler(request)
                    if time.monotonic() >= request.state.migration_deadline:
                        raise MigrationDeadlineExceeded()
                    return response
            except TimeoutExpired:
                # Python has reaped the Alembic process. Its database session
                # can still be unwinding, so the operator must keep the lock.
                raise HTTPException(
                    status_code=status.HTTP_504_GATEWAY_TIMEOUT,
                    detail="Alembic exceeded the migration request deadline. Verify database completion before clearing the deployment lock.",
                ) from None
            except TimeoutError as exc:
                if not budget.expired() and not isinstance(exc, MigrationDeadlineExceeded):
                    raise
                raise HTTPException(
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                    detail="Migration request exceeded control.admin_timeout.",
                ) from exc

        return handle


migration_router = APIRouter(route_class=_MigrationRoute)


def _migration_deadline(request: Request) -> float:
    # The gate sends the budget verified against both transport deadlines.
    # If settings grew between the GET and POST, refuse before any schema work.
    verified = request.headers.get("X-Tessallite-Migration-Budget-Seconds")
    if verified is not None and verified != str(request.state.migration_budget):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Migration budget changed. Verify migration deadlines again before retrying.",
        )
    return request.state.migration_deadline


@router.get("/migrate/budget")
async def migration_budget() -> MigrationBudget:
    """Report the enforced whole-request deadline on this migration runner."""
    seconds = migration_timeout_seconds()
    return MigrationBudget(timeout_seconds=seconds, request_timeout_seconds=seconds)


async def _upgrade(*args, **kwargs) -> dict:
    # The runner computes the remaining request budget inside the worker.
    # Cancellation cannot stop a running thread. Let it reap Alembic before
    # releasing the request, preserving the subprocess timeout response.
    worker = asyncio.create_task(asyncio.to_thread(_run_alembic, *args, **kwargs))
    try:
        return await asyncio.shield(worker)
    except asyncio.CancelledError:
        await worker
        raise


@migration_router.post("/migrate/system")
async def migrate_system(
    request: Request, current_user: CurrentUser = Depends(require_system_admin),
) -> dict:
    """Run Alembic migrations for the system schema (tess_system)."""
    try:
        return await _upgrade(
            "system", deadline=_migration_deadline(request),
            actor=current_user.email or current_user.user_id or "",
        )
    except AlembicMigrationError as exc:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Migration failed: {exc.redacted_stderr}",
        ) from exc


@migration_router.post("/migrate/runtime")
async def migrate_runtime(
    request: Request, current_user: CurrentUser = Depends(require_system_admin),
) -> dict:
    """Run the append-only receipt migration in the runtime database.

    Runtime migrations use their own owner DSN. The query-router receives only
    ``RUNTIME_DATABASE_URL`` and its insert/select role; it must never receive
    this migration credential.
    """
    runtime_url = str(get_settings().RUNTIME_MIGRATION_DATABASE_URL or "").strip()
    if not runtime_url:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Runtime migration database is not configured",
        )
    return await _upgrade(
        "runtime", database_url=runtime_url, deadline=_migration_deadline(request),
        actor=current_user.email or current_user.user_id or "",
    )


@migration_router.post("/migrate/tenant/{tenant_slug}")
async def migrate_tenant(
    tenant_slug: str,
    request: Request,
    sys_db: AsyncSession = Depends(get_system_db),
    current_user: CurrentUser = Depends(require_system_admin),
) -> dict:
    """Run Alembic migrations for a tenant schema ({slug}_meta)."""
    deadline = _migration_deadline(request)
    result = await sys_db.execute(
        select(SystemTenant).where(SystemTenant.slug == tenant_slug)
    )
    tenant = result.scalar_one_or_none()
    if tenant is None:
        raise HTTPException(status_code=404, detail=f"Tenant '{tenant_slug}' not found")

    try:
        try:
            db_url = normalize_tenant_db_url(
                decrypt_str(tenant.encrypted_db_url),
                tenant.slug,
            )
        except Exception as exc:  # noqa: BLE001 - report an actionable 503
            raise_tenant_readiness_error(
                tenant_slug=tenant.slug,
                operation="system-admin tenant migration",
                cause=(
                    "stored DB credentials cannot be decrypted with configured keys"
                ),
                original=exc,
            )
        if await _tenant_schema_at_head(tenant_slug=tenant_slug, database_url=db_url):
            return {"status": "ok", "mode": "tenant", "output": "tenant schema already at head"}
        return await _upgrade(
            "tenant", tenant_slug, database_url=db_url, deadline=deadline,
            actor=current_user.email or current_user.user_id or "",
        )
    except AlembicMigrationError as exc:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Migration failed: {exc.redacted_stderr}",
        ) from exc


router.include_router(migration_router)


async def _rotate_model_blobs(
    db: AsyncSession,
    model_cls,
    attr_name: str,
    counter_key: str,
    rotated: dict[str, int],
) -> None:
    stmt = select(model_cls)
    rotate = re_encrypt_blob
    if model_cls in (WebhookEndpoint, ProjectAgentConfig):
        # A rotation must not overwrite a concurrently replaced signing
        # secret. NO KEY UPDATE still permits inserts referencing the row.
        stmt = stmt.order_by(model_cls.id).with_for_update(key_share=True)
    elif model_cls is PhysicalCleanupTask:
        # Only a task that can still run needs its credentials. The drain
        # claims with SKIP LOCKED, so a task locked here is skipped, not raced.
        stmt = (
            stmt.where(PhysicalCleanupTask.status.in_(CLEANUP_RETRYABLE_STATUSES))
            .order_by(PhysicalCleanupTask.id)
            .with_for_update()
        )
    elif model_cls is WebhookDelivery:
        field = getattr(model_cls, attr_name)
        stmt = (
            stmt.options(load_only(field))
            .where(field.is_not(None))
            .order_by(WebhookDelivery.id)
            .with_for_update()
        )
        if attr_name == "destination_url_snapshot":
            rotate = rekey_destination_url
    rows = (await db.execute(stmt)).scalars().all()
    for row in rows:
        blob = getattr(row, attr_name, None)
        if not blob:
            continue
        new_blob, changed = rotate(blob)
        if changed:
            setattr(row, attr_name, new_blob)
            rotated[counter_key] += 1


async def _rotate_setting_secrets(db: AsyncSession, rotated: dict[str, int]) -> None:
    """Re-key the secrets stored inside JSON settings, keeping every other field.

    The tenant OIDC client secret (``sso.config``: base64 of the Fernet token)
    and the tenant and project Git remote tokens (``git_remote``: the Fernet
    token as text). Rows are locked so a concurrent settings save, which locks
    the same row, cannot write back the pre-rotation ciphertext.
    """
    tenant_rows = (await db.execute(
        select(TenantSetting)
        .where(TenantSetting.key.in_((SSO_CONFIG_KEY, GIT_REMOTE_SETTING_KEY)))
        .order_by(TenantSetting.key)
        .with_for_update()
    )).scalars().all()
    project_rows = (await db.execute(
        select(ProjectSetting)
        .where(ProjectSetting.key == GIT_REMOTE_SETTING_KEY)
        .order_by(ProjectSetting.project_id)
        .with_for_update()
    )).scalars().all()
    for row in [*tenant_rows, *project_rows]:
        value = dict(row.value_json or {})
        if row.key == SSO_CONFIG_KEY:
            oidc = dict(value.get("oidc") or {})
            enc = oidc.get("client_secret_enc")
            if not (isinstance(enc, str) and enc.strip()):
                continue
            new_blob, changed = re_encrypt_blob(base64.b64decode(enc.strip()))
            if changed:
                oidc["client_secret_enc"] = base64.b64encode(new_blob).decode("ascii")
                row.value_json = {**value, "oidc": oidc}
                rotated["sso_client_secrets"] += 1
        else:
            enc = value.get("encrypted_token")
            if not enc:
                continue
            new_blob, changed = re_encrypt_blob(enc.encode())
            if changed:
                row.value_json = {**value, "encrypted_token": new_blob.decode()}
                rotated["git_tokens"] += 1


@router.post("/rotate-credentials")
async def rotate_credentials(
    sys_db: AsyncSession = Depends(get_system_db),
    current_user: CurrentUser = Depends(require_system_admin),
) -> dict:
    """Re-encrypt all stored credentials from the previous key to the current key.

    Workflow:
      1. Generate a new Fernet key.
      2. Set CREDENTIAL_ENCRYPTION_KEY=<new> and CREDENTIAL_ENCRYPTION_KEY_PREVIOUS=<old>.
      3. Restart services (dual-key window is now active — reads succeed with either key).
      4. Call this endpoint to re-encrypt everything under the new key. A
         credential no configured key can read fails its tenant (HTTP 500).
      5. Call it again: every count is 0 once nothing is left under an old key.
      6. Remove CREDENTIAL_ENCRYPTION_KEY_PREVIOUS and restart.
    """
    rotated = {
        "tenants": 0,
        "connections": 0,
        "llm_keys": 0,
        "webhooks": 0,
        "webhook_delivery_secrets": 0,
        "webhook_delivery_urls": 0,
        "solidatus_connections": 0,
        "collibra_connections": 0,
        "pat_ntlm_hashes": 0,
        "user_ntlm_password_hashes": 0,
        "agent_webhook_secrets": 0,
        "cleanup_task_credentials": 0,
        "sso_client_secrets": 0,
        "git_tokens": 0,
    }
    failed_tenants: list[str] = []
    actor = current_user.email or current_user.user_id

    tenants = (await sys_db.execute(select(SystemTenant))).scalars().all()

    for t in tenants:
        try:
            async with aclosing(get_tenant_maintenance_db(t.slug)) as tenant_sessions:
                tenant_db = await anext(tenant_sessions)
                before = rotated.copy()
                await _rotate_model_blobs(
                    tenant_db,
                    ProjectConnection,
                    "encrypted_credentials",
                    "connections",
                    rotated,
                )
                await _rotate_model_blobs(
                    tenant_db,
                    LLMProviderConfig,
                    "encrypted_api_key",
                    "llm_keys",
                    rotated,
                )
                await _rotate_model_blobs(
                    tenant_db,
                    WebhookEndpoint,
                    "signing_secret",
                    "webhooks",
                    rotated,
                )
                await _rotate_model_blobs(
                    tenant_db,
                    WebhookDelivery,
                    "signing_secret_snapshot",
                    "webhook_delivery_secrets",
                    rotated,
                )
                await _rotate_model_blobs(
                    tenant_db,
                    WebhookDelivery,
                    "destination_url_snapshot",
                    "webhook_delivery_urls",
                    rotated,
                )
                await _rotate_model_blobs(
                    tenant_db,
                    SolidatusConnection,
                    "encrypted_credentials",
                    "solidatus_connections",
                    rotated,
                )
                await _rotate_model_blobs(
                    tenant_db,
                    CollibraConnection,
                    "encrypted_credentials",
                    "collibra_connections",
                    rotated,
                )
                await _rotate_model_blobs(
                    tenant_db,
                    PersonalAccessToken,
                    "ntlm_hash_encrypted",
                    "pat_ntlm_hashes",
                    rotated,
                )
                await _rotate_model_blobs(
                    tenant_db,
                    ProjectAgentConfig,
                    "webhook_signing_secret",
                    "agent_webhook_secrets",
                    rotated,
                )
                await _rotate_model_blobs(
                    tenant_db,
                    PhysicalCleanupTask,
                    "encrypted_credentials",
                    "cleanup_task_credentials",
                    rotated,
                )
                await _rotate_setting_secrets(tenant_db, rotated)
                if await ntlm_password.lock_setting(tenant_db):
                    await _rotate_model_blobs(
                        tenant_db,
                        LocalUser,
                        "ntlm_password_hash_encrypted",
                        "user_ntlm_password_hashes",
                        rotated,
                    )

                changes = {key: n - before[key] for key, n in rotated.items() if n != before[key]}
                if changes:
                    await audit_required(
                        tenant_db, action="credentials.rotate", severity="critical",
                        actor_email=actor, target_type="tenant", target_name=t.slug,
                        detail=changes,
                    )
                await tenant_db.commit()
        except Exception:
            logger.exception("Failed to rotate credentials for tenant %s", t.slug)
            failed_tenants.append(t.slug)

    for t in tenants:
        new_blob, changed = re_encrypt_blob(t.encrypted_db_url)
        if changed:
            t.encrypted_db_url = new_blob
            rotated["tenants"] += 1

    await system_audit(
        sys_db, action="credentials.rotate", severity="critical", required=True,
        actor_email=actor, target_type="system",
        detail={"tenants": rotated["tenants"], "failed_tenants": failed_tenants},
    )
    await sys_db.commit()

    if failed_tenants:
        raise HTTPException(
            status_code=500,
            detail=f"Rotation failed for tenants: {', '.join(failed_tenants)}. "
                   "Dual-key window is still active — retry is safe.",
        )

    return {"status": "ok", "rotated": rotated}


# ---------------------------------------------------------------------------
# License manager (system-admin). Upload / replace the signed license from the
# UI (Bug-5466). The license is fed from the frontend and persisted in the
# SYSTEM DB (not a file/env), so it survives restart and works on read-only
# hosts (e.g. Cloud Run). Verified with the built-in public key before it is
# stored; applied immediately via a manager reload. Closed engine untouched.
# ---------------------------------------------------------------------------

async def _license_status() -> dict:
    """Non-secret license/edition status for the admin UI."""
    mgr = await _ensure_fresh_manager()
    status = license_status(mgr)
    # The licence in force comes from the database (installed here) or from
    # LICENSE_FILE (the Community install); only a database licence can be
    # removed from the UI.
    source = await installed_license_source()
    return {
        "edition": status.get("edition"),
        "status": status,
        "entitlements": mgr.entitlements(),
        "enforcement_enabled": status.get("enforcement", True),
        "has_license": source is not None,
        "license_source": source,
    }


@router.get("/license")
async def get_license_status() -> dict:
    """Current edition/entitlements + whether a license is installed."""
    return await _license_status()


@router.post("/license")
async def install_license(
    body: dict = Body(..., description="The signed license JSON document"),
    current_user: CurrentUser = Depends(require_system_admin),
) -> dict:
    """Verify the uploaded license and persist it to the system DB, applying it
    immediately (no restart, no file, works on read-only hosts)."""
    # Verify signature + expiry BEFORE persisting (offline, pure), against the
    # built-in Tessallite key only (Bug-9223: no operator-supplied keys).
    try:
        lic = verify_license(body, build_registry(license_public_keys()))
    except LicenseError as exc:
        # Bug-8164: return the STRUCTURED failure taxonomy, not opaque prose, so a
        # consumer (the admin UI, an automation client) can branch on a stable
        # ``error_code`` token instead of parsing the human message.
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"error_code": exc.error_code, "message": f"License rejected: {exc}"},
        )

    async for sys_db in get_system_db():
        await store_license_doc(
            body, installed_by=getattr(current_user, "email", None), db=sys_db
        )
        await system_audit(
            sys_db,
            action="license.install",
            severity="critical",
            actor_email=getattr(current_user, "email", None),
            target_type="license",
            target_name=str(getattr(lic, "license_id", "")),
            detail={"edition": getattr(lic, "edition", None)},
        )
        await sys_db.commit()
        break
    await reload_license_manager()
    await emit_webhook("__system__", "license.installed", {
        "license_id": str(getattr(lic, "license_id", "")),
    })

    logger.warning(
        "[LICENSE] installed license_id=%s edition=%s by=%s",
        getattr(lic, "license_id", "?"),
        get_license_manager().status().get("edition"),
        getattr(current_user, "email", "?"),
    )
    return {"status": "installed", "license": await _license_status()}


@router.delete("/license")
async def uninstall_license(
    current_user: CurrentUser = Depends(require_system_admin),
) -> dict:
    """Remove the installed license (operational revocation, model-service side).

    Bug-6476: gives a system admin an operable path to deactivate a license that
    was revoked or superseded upstream. Removing it reverts entitlements
    immediately — to the full product when enforcement is off, or fail-closed
    unactivated (Community caps deny) when enforcement is on. Upstream/automatic
    propagation of an issuer-side revocation is a separate control-plane concern.
    """
    removed = False
    async for sys_db in get_system_db():
        removed = await clear_license_doc(db=sys_db)
        await system_audit(
            sys_db,
            action="license.uninstall",
            severity="critical",
            actor_email=getattr(current_user, "email", None),
            target_type="license",
            detail={"removed": removed},
        )
        await sys_db.commit()
        break
    await reload_license_manager()
    await emit_webhook("__system__", "license.uninstalled", {"removed": removed})

    # A licence mounted via LICENSE_FILE (the Helm/Compose install path,
    # Bug-5485) is reloaded on the manager reload even after the DB document is
    # deleted. Detect that so the response does not misleadingly report the
    # licence as gone. load_license_doc_from_db checks the DB first (now empty)
    # then falls through to the file. Note this reports the file is PRESENT, not
    # that it is valid — an expired/untrusted file reloads fail-closed, and the
    # nested ``license.status`` carries the true activated flag.
    file_license_present = (await load_license_doc_from_db()) is not None

    if file_license_present:
        result_status = "file_license_present"
    elif removed:
        result_status = "removed"
    else:
        result_status = "no_license"

    logger.warning(
        "[LICENSE] uninstalled license (removed=%s, file_license_present=%s) by=%s",
        removed,
        file_license_present,
        getattr(current_user, "email", "?"),
    )
    response = {
        "status": result_status,
        "license": await _license_status(),
    }
    if file_license_present:
        response["message"] = (
            "A licence file mounted via LICENSE_FILE is still present and was "
            "reloaded after the database licence was removed. Check "
            "license.status.activated for whether it currently governs "
            "entitlements, and remove or replace the mounted file at the "
            "deployment level to fully revoke."
        )
    return response
