"""
Tenant provisioning and management routes.

POST /tenants   — system admin only: creates a SystemTenant + provisions schemas.
GET  /tenants   — system admin: list all; tenant user: see own tenant only.
GET  /tenants/me — tenant user: get own tenant info from JWT.
"""
from __future__ import annotations

import asyncio
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import func, or_, select, text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from shared.audit.system import system_audit
from shared.audit.logger import audit_required, get_audit_level, resolve_audit_level
from shared.auth.browser_logout import retire_tenant_locators
from shared.config.registry import get_def
from shared.config.resolver import get_setting, set_setting
from shared.config.settings import get_settings
from shared.connector_qualify import safe_ident
from shared.db.models import SystemTenant
from shared.auth.authority_fence import lock_system_authority
from shared.middleware.rate_limiter import audit_client_address
from shared.db.session import (
    get_tenant_maintenance_db,
    evict_tenant_engine,
    get_system_db,
    get_tenant_db,
    normalize_tenant_db_url,
)
from shared.schemas.pydantic_models import TenantCreate, TenantResponse, TenantUpdate
from shared.semantic.fiscal_year_labels import (
    FISCAL_YEAR_LABEL_SETTING,
    extract_fiscal_year_label_format,
    FISCAL_YEAR_LABEL_FORMATS,
    render_fiscal_year_label,
)
from shared.security.credential_crypto import decrypt_str, encrypt_str
from shared.refresh_lock_core import dedicated_advisory_lock, lock_id
from src.api._tenant_schemas import create_tenant_schemas, release_tenant_schemas
from src.auth.tenant_sessions import close_tenant_sessions

from src.api.system_settings import SettingWrite, SettingsListResponse, setting_item
from src.auth.middleware import (
    CurrentUser,
    require_human_user,
    require_system_admin,
    require_tenant_admin,
    is_canonical_human_system_admin,
)
from src.api._new_slug import refuse_ambiguous_slug
from src.licensing_guard import enforce_create_cap, get_license_manager

settings = get_settings()
router = APIRouter(prefix="/tenants", tags=["tenants"])
_RESERVED_TENANT_SLUGS = frozenset({"__system__", "_discover"})


def _refuse_reserved_tenant_slug(slug: str) -> None:
    if slug in _RESERVED_TENANT_SLUGS:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Tenant slug '{slug}' is reserved",
        )
    if get_license_manager().classify_tenant(slug) == "demo":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Tenant slug '{slug}' is reserved for the built-in demo tenant",
        )
_AUDIT_SETTINGS = ("audit.log_level", "audit.retention_days", "query_log.retention_days")


class FiscalYearLabelFormatRequest(BaseModel):
    """Tenant setting payload; strict extras keep the JSONB contract closed."""

    model_config = ConfigDict(extra="forbid")

    format: str

    @field_validator("format")
    @classmethod
    def _validate_format(cls, value: str) -> str:
        # Let FastAPI turn the registry vocabulary error into a 422 rather than
        # letting a bad token reach a calendar rebuild.
        extract_fiscal_year_label_format(value)
        return value


class FiscalYearLabelFormatResponse(FiscalYearLabelFormatRequest):
    available_formats: list[str] = list(FISCAL_YEAR_LABEL_FORMATS)
    format_examples: dict[str, str] = Field(default_factory=lambda: {
        token: render_fiscal_year_label(2025, token) for token in FISCAL_YEAR_LABEL_FORMATS
    })


def _resolve_calendar_target_tenant(tenant_id: str, current_user: CurrentUser) -> str:
    """Resolve the path target without ever opening the system tenant DB."""
    if (
        getattr(current_user, "role", None) == "system_admin"
        and getattr(current_user, "tenant_id", None) == "__system__"
        and is_canonical_human_system_admin(current_user)
    ):
        if not tenant_id or tenant_id == "__system__":
            raise HTTPException(status_code=400, detail="A real target tenant is required")
        return tenant_id
    if tenant_id != current_user.tenant_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="tenant_id does not match the authenticated tenant",
        )
    return current_user.tenant_id


def _assert_own_tenant(tenant_id: str, current_user: CurrentUser) -> None:
    """Compatibility guard for callers/tests; system admins resolve targets."""
    _resolve_calendar_target_tenant(tenant_id, current_user)


def _encrypt_db_url(url: str) -> bytes:
    # Rotation-aware: encrypts under the current key (the first rotation key).
    return encrypt_str(url)


@router.post("", response_model=TenantResponse, status_code=status.HTTP_201_CREATED)
async def create_tenant(
    body: TenantCreate,
    request: Request,
    sys_db: AsyncSession = Depends(get_system_db),
    _admin: CurrentUser = Depends(require_system_admin),
) -> TenantResponse:
    """
    Provisions a new tenant inside the shared database:
    1. Refuses reserved or licence-demo slugs and validates slug uniqueness.
    2. Uses the shared system database resolved from current settings.
    3. Creates {slug}_meta and {slug}_aggregates schemas in that DB.
    4. Stores the encrypted DB URL in system DB.
    """
    # One system-database lock per slug, across replicas and independent of
    # edition enforcement. The dedicated connection keeps ownership through
    # both the registry commit and any rollback/schema compensation. PostgreSQL
    # releases it on context exit or connection loss; no process-local state or
    # TTL is authoritative. Busy callers can retry after this attempt finishes.
    async with dedicated_advisory_lock(
        sys_db,
        lock_id(f"tenant:provision:{body.slug}"),
        on_conflict=lambda: HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Tenant with slug '{body.slug}' is being provisioned; retry",
        ),
    ):
        return await _create_tenant(body, request, sys_db, _admin)


async def _create_tenant(
    body: TenantCreate, request: Request, sys_db: AsyncSession, _admin: CurrentUser,
) -> TenantResponse:
    _refuse_reserved_tenant_slug(body.slug)
    refuse_ambiguous_slug(body.slug)
    # Uniqueness before the edition cap: a repeated installation at its cap must
    # learn that the tenant exists (409), not that it may not create one. The slug
    # lock held by the caller keeps this answer valid until the insert.
    result = await sys_db.execute(
        select(SystemTenant).where(SystemTenant.slug == body.slug)
    )
    existing = result.scalar_one_or_none()
    if existing:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Tenant with slug '{body.slug}' already exists",
        )

    # Edition cap: count existing OWN (non-demo) tenants; demo does not count.
    async def _count_own_tenants() -> int:
        rows = await sys_db.execute(select(SystemTenant.slug))
        mgr = get_license_manager()
        return sum(
            1 for s in rows.scalars().all() if mgr.classify_tenant(str(s)) != "demo"
        )

    # Bug-6567: pass sys_db so the count-then-create is serialised with an
    # advisory lock, preventing two concurrent tenant creates at cap-1.
    await enforce_create_cap("tenant", _count_own_tenants, db=sys_db)

    # Every tenant lives in the shared system database; the retired per-tenant
    # database_url option is refused by the request schema.
    db_url = normalize_tenant_db_url(settings.SYSTEM_DATABASE_URL, body.slug)

    # Create schemas in the target database
    try:
        created_schemas = await create_tenant_schemas(db_url, body.slug)
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"Failed to provision tenant schemas: {exc}",
        )

    encrypted = _encrypt_db_url(db_url)
    tenant = SystemTenant(
        slug=body.slug,
        display_name=body.display_name,
        encrypted_db_url=encrypted,
        db_schema_prefix=body.slug,
        is_active=True,
    )
    sys_db.add(tenant)
    client_ip = audit_client_address(request)
    try:
        await system_audit(
            sys_db,
            action="tenant.create",
            severity="critical",
            actor_email=_admin.email,
            target_type="tenant",
            target_id=tenant.id,
            target_name=tenant.slug,
            tenant_slug=tenant.slug,
            ip_address=client_ip,
            detail={"display_name": tenant.display_name},
        )
        await sys_db.commit()
    except Exception as exc:
        await sys_db.rollback()
        # Bug-9310: the schemas this attempt created are released unless a
        # tenant with this slug now exists (a concurrent create won the slug).
        # If that cannot be checked, they are left in place.
        try:
            winner = await sys_db.execute(
                select(SystemTenant.id).where(SystemTenant.slug == body.slug)
            )
            unowned = winner.scalar_one_or_none() is None
        except Exception:
            unowned = False
        if unowned:
            await release_tenant_schemas(db_url, created_schemas)
        if isinstance(exc, IntegrityError):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Tenant with slug '{body.slug}' already exists",
            )
        raise
    await sys_db.refresh(tenant)
    return TenantResponse.model_validate(tenant)


@router.get("", response_model=list[TenantResponse])
async def list_tenants(
    limit: int = Query(default=100, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    search: str = Query(default="", max_length=200),
    sys_db: AsyncSession = Depends(get_system_db),
    _admin: CurrentUser = Depends(require_system_admin),
) -> list[TenantResponse]:
    """System admin only: one bounded page of tenants ordered by slug.

    ``search`` filters the whole tenant collection (slug or display name,
    case-insensitive substring) before paging, so a tenant on any page can
    be found from the administration screen.
    """
    stmt = select(SystemTenant)
    term = search.strip()
    if term:
        pattern = (
            "%" + term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        )
        stmt = stmt.where(
            or_(
                SystemTenant.slug.ilike(pattern, escape="\\"),
                SystemTenant.display_name.ilike(pattern, escape="\\"),
            )
        )
    result = await sys_db.execute(
        stmt.order_by(SystemTenant.slug).limit(limit).offset(offset)
    )
    tenants = result.scalars().all()
    return [TenantResponse.model_validate(t) for t in tenants]


@router.get("/me", response_model=TenantResponse)
async def get_my_tenant(
    sys_db: AsyncSession = Depends(get_system_db),
    current_user: CurrentUser = Depends(require_human_user),
) -> TenantResponse:
    """Tenant user: get info about own tenant (from JWT tenant_id)."""
    from sqlalchemy import select
    result = await sys_db.execute(
        select(SystemTenant).where(SystemTenant.slug == current_user.tenant_id)
    )
    tenant = result.scalar_one_or_none()
    if tenant is None:
        raise HTTPException(status_code=404, detail="Tenant not found")
    return TenantResponse.model_validate(tenant)


@router.get(
    "/{tenant_id}/calendar-settings",
    response_model=FiscalYearLabelFormatResponse,
)
async def get_calendar_settings(
    tenant_id: str,
    current_user: CurrentUser = Depends(require_tenant_admin),
) -> FiscalYearLabelFormatResponse:
    """Read the tenant-wide fiscal/retail year caption convention."""
    target_tenant_id = _resolve_calendar_target_tenant(tenant_id, current_user)
    tenant_db_factory = get_tenant_maintenance_db if is_canonical_human_system_admin(current_user) else get_tenant_db
    async for tenant_db in tenant_db_factory(target_tenant_id):
        value = await get_setting(
            FISCAL_YEAR_LABEL_SETTING,
            tenant_session=tenant_db,
            tenant_id=target_tenant_id,
        )
        try:
            token = extract_fiscal_year_label_format(value)
        except ValueError as exc:
            # A row written outside the registry is corrupt. Do not silently
            # serve a different label convention; make the operator repair it.
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="Stored fiscal year label format is invalid",
            ) from exc
        return FiscalYearLabelFormatResponse(format=token)
    raise HTTPException(status_code=500, detail="DB session exhausted")


@router.put(
    "/{tenant_id}/calendar-settings",
    response_model=FiscalYearLabelFormatResponse,
)
async def update_calendar_settings(
    tenant_id: str,
    body: FiscalYearLabelFormatRequest,
    current_user: CurrentUser = Depends(require_tenant_admin),
) -> FiscalYearLabelFormatResponse:
    """Set the tenant caption convention used on the next calendar rebuild."""
    target_tenant_id = _resolve_calendar_target_tenant(tenant_id, current_user)
    tenant_db_factory = get_tenant_maintenance_db if is_canonical_human_system_admin(current_user) else get_tenant_db
    async for tenant_db in tenant_db_factory(target_tenant_id):
        previous = await get_setting(
            FISCAL_YEAR_LABEL_SETTING,
            tenant_session=tenant_db,
            tenant_id=target_tenant_id,
        )
        previous_token = extract_fiscal_year_label_format(previous)
        await audit_required(
            tenant_db,
            action="settings.update",
            severity="warn",
            actor_email=current_user.email or current_user.user_id,
            target_type="tenant_setting",
            target_name=target_tenant_id,
            detail={
                "setting": FISCAL_YEAR_LABEL_SETTING,
                "before": previous_token,
                "after": body.format,
            },
        )
        await set_setting(
            FISCAL_YEAR_LABEL_SETTING,
            body.model_dump(),
            actor=current_user.email or current_user.user_id,
            tenant_session=tenant_db,
            tenant_id=target_tenant_id,
            tenant_scope=True,
        )
        # ``set_setting`` commits the existing tenant-settings transaction and
        # invalidates its resolver cache. Re-read so the response is the
        # persisted effective value, matching the branding/settings APIs.
        value = await get_setting(
            FISCAL_YEAR_LABEL_SETTING,
            tenant_session=tenant_db,
            tenant_id=target_tenant_id,
        )
        return FiscalYearLabelFormatResponse(
            format=extract_fiscal_year_label_format(value)
        )
    raise HTTPException(status_code=500, detail="DB session exhausted")


@router.get("/{tenant_id}/audit-settings", response_model=SettingsListResponse)
async def list_tenant_audit_settings(
    tenant_id: str,
    admin: CurrentUser = Depends(require_system_admin),
) -> SettingsListResponse:
    """List audit level and retention settings for one workspace."""
    target = _resolve_calendar_target_tenant(tenant_id, admin)
    async for db in get_tenant_maintenance_db(target):
        items = []
        for key in _AUDIT_SETTINGS:
            if key == "audit.log_level":
                value = await get_audit_level(db)
            else:
                value = await get_setting(key, tenant_session=db, tenant_id="")
            items.append(setting_item(get_def(key, "tenant"), value))
        return SettingsListResponse(items=items)
    raise HTTPException(status_code=500, detail="DB session exhausted")


@router.put("/{tenant_id}/audit-settings/{key}")
async def write_tenant_audit_setting(
    tenant_id: str,
    key: str,
    body: SettingWrite,
    admin: CurrentUser = Depends(require_system_admin),
) -> dict:
    """Save and audit a workspace log setting in the same transaction."""
    if key not in _AUDIT_SETTINGS:
        raise HTTPException(status_code=404, detail="Unknown tenant audit setting")
    target = _resolve_calendar_target_tenant(tenant_id, admin)
    definition = get_def(key, "tenant")
    actor = admin.email or admin.user_id
    async for db in get_tenant_maintenance_db(target):
        async def audit_change(before: Any, after: Any) -> None:
            if key == "audit.log_level":
                before = resolve_audit_level(before)
                after = resolve_audit_level(after)
            await audit_required(
                db, action="settings.update", severity="warn", actor_email=actor,
                target_type="tenant_setting", target_name=key,
                detail={
                    "before": definition.default if before is None else before,
                    "after": definition.default if after is None else after,
                },
            )

        try:
            await set_setting(
                key, body.value, actor=actor, tenant_session=db,
                tenant_id=target, tenant_scope=True, audit_change=audit_change,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"status": "ok", "key": key}
    raise HTTPException(status_code=500, detail="DB session exhausted")


@router.get("/{tenant_id}", response_model=TenantResponse)
async def get_tenant(
    tenant_id: str,
    sys_db: AsyncSession = Depends(get_system_db),
    _admin: CurrentUser = Depends(require_system_admin),
) -> TenantResponse:
    """System admin only: get any tenant by slug."""
    from sqlalchemy import select
    result = await sys_db.execute(
        select(SystemTenant).where(SystemTenant.slug == tenant_id)
    )
    tenant = result.scalar_one_or_none()
    if tenant is None:
        raise HTTPException(status_code=404, detail="Tenant not found")
    return TenantResponse.model_validate(tenant)


@router.patch("/{tenant_id}", response_model=TenantResponse)
async def update_tenant(
    tenant_id: str,
    body: TenantUpdate,
    request: Request,
    sys_db: AsyncSession = Depends(get_system_db),
    _admin: CurrentUser = Depends(require_system_admin),
) -> TenantResponse:
    """System admin only: update tenant display name and active flag.

    Disabling a tenant also closes every open session of the tenant
    (``close_tenant_sessions``); enabling it again does not reopen them. The
    disable records ``sessions_closing_since`` with the flag, and the tenant
    cannot be enabled again until a close has completed and cleared it.

    The slug is intentionally immutable — it is the schema name and is
    referenced by every downstream tenant table, so renaming would require
    a schema rename plus a re-encryption of the stored DB URL. Out of
    scope for an admin edit dialog.
    """
    from sqlalchemy import select

    if "is_active" in body.model_fields_set:
        await lock_system_authority(sys_db, tenant_id=tenant_id)

    result = await sys_db.execute(
        select(SystemTenant).where(SystemTenant.slug == tenant_id)
    )
    tenant = result.scalar_one_or_none()
    if tenant is None:
        raise HTTPException(status_code=404, detail="Tenant not found")

    updates = body.model_dump(exclude_unset=True)
    # Bug-10248: a tenant whose deletion started and did not complete admits
    # no work (session admission refuses it). Re-enabling it would show an
    # active tenant that fails every request; the one recovery is to retry
    # the deletion.
    if updates.get("is_active") is True and tenant.deletion_started_at is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                "This tenant's deletion started but did not complete, so it "
                "cannot be re-enabled. Retry the deletion."
            ),
        )
    if updates.get("is_active") is True and tenant.sessions_closing_since is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                "This tenant's open sessions have not all been closed since it "
                "was disabled, so it cannot be enabled yet. Disable the tenant "
                "again to close them, then enable it."
            ),
        )
    for key, value in updates.items():
        setattr(tenant, key, value)
    closing = updates.get("is_active") is False and tenant.deletion_started_at is None
    if closing:
        # Recorded with the disable, under the same authority lock: a failed
        # or still-running close keeps the tenant from being enabled.
        tenant.sessions_closing_since = func.clock_timestamp()
    client_ip = audit_client_address(request)
    await system_audit(
        sys_db,
        action="tenant.update",
        severity="critical",
        actor_email=_admin.email,
        target_type="tenant",
        target_id=tenant.id,
        target_name=tenant.slug,
        tenant_slug=tenant.slug,
        ip_address=client_ip,
        detail={"display_name": tenant.display_name, "updates": sorted(updates.keys())},
    )
    await sys_db.commit()
    await sys_db.refresh(tenant)
    if closing:
        # The disable is committed first: from here no new work is admitted.
        # Then every open session closes (constitution 3.15, owner 9 Dec 2026).
        # Repeating a disable repeats the close. A tenant under deletion is
        # skipped: it cannot be enabled again and its tables may be gone.
        closing_since = tenant.sessions_closing_since
        # End the refresh's read transaction so this request holds no system
        # connection while the close opens its own: on a capped system pool a
        # close waiting for a connection held here, or by a concurrent
        # disable's close, would never finish.
        await sys_db.commit()
        try:
            await close_tenant_sessions(tenant.slug, actor_email=_admin.email)
        except Exception as exc:
            await system_audit(
                sys_db,
                action="tenant.sessions_close_failed",
                severity="critical",
                actor_email=_admin.email,
                target_type="tenant",
                target_id=tenant.id,
                target_name=tenant.slug,
                tenant_slug=tenant.slug,
                ip_address=client_ip,
                detail={"reason": type(exc).__name__},
            )
            await sys_db.commit()
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail=(
                    "The tenant is disabled and admits no new work, but its open "
                    "sessions could not be closed. Disable the tenant again to retry."
                ),
            ) from exc
        # Clear only this disable's marker: a later disable whose close is
        # still running keeps its own, and the tenant stays unenableable.
        await lock_system_authority(sys_db, tenant_id=tenant_id)
        await sys_db.execute(
            update(SystemTenant)
            .where(SystemTenant.id == tenant.id, SystemTenant.sessions_closing_since == closing_since)
            .values(sessions_closing_since=None)
        )
        await sys_db.commit()
        await sys_db.refresh(tenant)
    return TenantResponse.model_validate(tenant)


@router.delete("/{tenant_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_tenant(
    tenant_id: str,
    request: Request,
    sys_db: AsyncSession = Depends(get_system_db),
    _admin: CurrentUser = Depends(require_system_admin),
) -> None:
    from sqlalchemy import select

    result = await sys_db.execute(
        select(SystemTenant).where(SystemTenant.slug == tenant_id)
    )
    tenant = result.scalar_one_or_none()
    if tenant is None:
        raise HTTPException(status_code=404, detail="Tenant not found")

    # Bug-8972 / Bug-10223: mark the tenant as deleting BEFORE dropping schemas.
    # Tenant session admission (shared.db.session._resolve_tenant_dsn) refuses
    # a tenant with deletion_started_at on every replica, so no new work
    # starts; DROP below then waits (bounded) for in-flight work to finish.
    tenant.is_active = False
    tenant.deletion_started_at = func.now()
    await sys_db.flush()

    client_ip = audit_client_address(request)
    await system_audit(
        sys_db,
        action="tenant.delete",
        severity="critical",
        actor_email=_admin.email,
        target_type="tenant",
        target_id=tenant.id,
        target_name=tenant.slug,
        tenant_slug=tenant.slug,
        ip_address=client_ip,
        detail={"display_name": tenant.display_name},
    )
    await sys_db.commit()

    # Bug-8972: evict the tenant engine BEFORE dropping schemas so that
    # new requests cannot acquire a connection to the about-to-be-dropped
    # schemas, and existing pooled connections are drained.
    await evict_tenant_engine(tenant_id)

    db_url = normalize_tenant_db_url(decrypt_str(tenant.encrypted_db_url), tenant.slug)

    drain_seconds = int(get_settings().TENANT_DELETE_DRAIN_TIMEOUT_SECONDS)
    engine = create_async_engine(db_url, echo=False)
    async def _drop_schemas() -> None:
        async with engine.begin() as conn:
            # DROP needs an exclusive lock on every object in the schemas, so
            # it waits for in-flight tenant transactions to finish. lock_timeout
            # bounds each single lock wait.
            await conn.execute(text(f"SET LOCAL lock_timeout = '{drain_seconds}s'"))
            await conn.execute(text(f"DROP SCHEMA IF EXISTS {safe_ident(f'{tenant.slug}_meta')} CASCADE"))
            await conn.execute(text(f"DROP SCHEMA IF EXISTS {safe_ident(f'{tenant.slug}_aggregates')} CASCADE"))

    try:
        # Bug-10233: lock_timeout applies per lock, so it alone does not bound
        # the deletion. The whole drop transaction runs under one overall
        # deadline; on expiry it is cancelled and rolled back (schemas intact).
        await asyncio.wait_for(_drop_schemas(), timeout=drain_seconds)
    except Exception as exc:
        # Recovery contract: the drop is transactional, so both schemas are
        # still intact; the tenant stays disabled (no new work is admitted)
        # and the operator retries the deletion. It is never re-enabled here.
        await system_audit(
            sys_db,
            action="tenant.delete_incomplete",
            severity="critical",
            actor_email=_admin.email,
            target_type="tenant",
            target_id=tenant.id,
            target_name=tenant.slug,
            tenant_slug=tenant.slug,
            ip_address=client_ip,
            detail={"reason": type(exc).__name__, "drain_seconds": drain_seconds},
        )
        await sys_db.commit()
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=(
                "Tenant deletion did not complete: its data could not be removed "
                f"within {drain_seconds}s ({type(exc).__name__}). The tenant stays "
                "disabled and admits no new work. Retry the deletion."
            ),
        ) from exc
    finally:
        await engine.dispose()

    await retire_tenant_locators(sys_db, tenant_id)
    await sys_db.delete(tenant)
    await sys_db.commit()
