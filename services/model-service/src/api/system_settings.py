"""System-level configuration API.

Administrative endpoints guarded by ``require_system_admin``:

  GET  /system/settings              — registry + current effective values
  PUT  /system/settings/{key}        — write a single value (validated)
  GET  /system/settings/restart-pending — saved changes a running service has not loaded
  GET  /system/settings/bootstrap    — read-only mirror of bootstrap env values

The GET endpoint returns one JSON object per key with the registry
metadata (type, default, description, restart_required, section) plus the
currently stored value, so the UI can render forms purely off the
response payload.
"""
from __future__ import annotations

from typing import Any, Optional

from fastapi import APIRouter, Body, Depends, HTTPException, status
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from shared.audit.system import system_audit
from shared.config.bootstrap import refresh_system_snapshot, system_snapshot_get
from shared.config.registry import SettingDef, default_for_key, get_def, surfaced_for_level
from shared.config.resolver import (
    list_pending_restart,
    read_system_values,
    set_setting,
)
from shared.config.settings import get_settings
from shared.db.session import get_system_db
from src.auth.middleware import CurrentUser, require_human_user, require_system_admin

router = APIRouter(prefix="/system/settings", tags=["system-settings"])


# ---------------------------------------------------------------------------
# Schemas
# ---------------------------------------------------------------------------

class SettingItem(BaseModel):
    key: str
    section: str
    type: str
    description: str
    restart_required: bool
    default: Any
    value: Any
    env_var: Optional[str] = None
    sensitive_display: bool = False
    label: Optional[str] = None
    ui_help: Optional[str] = None
    ui_group: Optional[str] = None
    ui_control: Optional[str] = None
    ui_choices: Optional[list] = None
    unit: Optional[str] = None


class SettingsListResponse(BaseModel):
    items: list[SettingItem]


class SettingWrite(BaseModel):
    value: Any


class RestartPendingItem(BaseModel):
    setting_key: str
    written_at: Optional[str]
    written_by: Optional[str]
    services: list[str]


class BootstrapItem(BaseModel):
    name: str
    value: str
    sensitive: bool
    description: str


def setting_item(definition: SettingDef, value: Any) -> SettingItem:
    return SettingItem(
        key=definition.key,
        section=definition.section,
        type=definition.type,
        description=definition.description,
        restart_required=definition.restart_required,
        default=definition.default,
        value=value,
        env_var=definition.env_var,
        sensitive_display=definition.sensitive_display,
        label=definition.label,
        ui_help=definition.ui_help,
        ui_group=definition.ui_group,
        ui_control=definition.ui_control,
        ui_choices=definition.ui_choices,
        unit=definition.unit,
    )


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------

class BrowserDefaults(BaseModel):
    endpointDefaults: dict[str, int]
    llmModelSuggestions: dict[str, list[str]]
    apiBaseOverrides: dict[str, str | None]
    pivotMaxCells: int
    pivotMaxRowDims: int
    pivotMaxColumnDims: int


@router.get("/browser-defaults")
async def browser_defaults(
    _user: CurrentUser = Depends(require_human_user),
) -> BrowserDefaults:
    """Only the browser's startup settings, never the administrative catalogue."""
    ports = default_for_key("frontend.endpoint_defaults")
    configured = system_snapshot_get("frontend.endpoint_defaults") or {}
    overrides = system_snapshot_get("frontend.api_base_overrides") or {}
    return BrowserDefaults(
        endpointDefaults={key: configured.get(key) or port for key, port in ports.items()},
        llmModelSuggestions=system_snapshot_get("llm.model_name_suggestions"),
        apiBaseOverrides={
            key: overrides.get(key) for key in default_for_key("frontend.api_base_overrides")
        },
        pivotMaxCells=system_snapshot_get("frontend.pivot_max_cells"),
        pivotMaxRowDims=system_snapshot_get("frontend.pivot_max_row_dims"),
        pivotMaxColumnDims=system_snapshot_get("frontend.pivot_max_column_dims"),
    )


@router.get("", response_model=SettingsListResponse)
async def list_system_settings(
    sys_db: AsyncSession = Depends(get_system_db),
    _admin: CurrentUser = Depends(require_system_admin),
) -> SettingsListResponse:
    """Return every surfaced system-level setting with its registry metadata and effective value.

    Legacy keys flagged ``surfaced=False`` (xmla.*, llm.* fallbacks, pocket/predictive
    system fallbacks, source_db.* / agg_target.* / spark.thrift_*) are intentionally
    excluded from the public listing — they live in the registry only so existing
    call-sites still resolve via fallback.
    """
    definitions = surfaced_for_level("system")
    stored = await read_system_values(sys_db, definitions)
    items = [
        setting_item(d, stored.get(d.key, default_for_key(d.key)))
        for d in definitions
    ]
    items.sort(key=lambda it: (it.ui_group or it.section, it.label or it.key))
    return SettingsListResponse(items=items)


@router.put("/{key}")
async def write_system_setting(
    key: str,
    body: SettingWrite = Body(...),
    sys_db: AsyncSession = Depends(get_system_db),
    admin: CurrentUser = Depends(require_system_admin),
) -> dict:
    """Write one system-level setting. Validates against the registry."""
    try:
        d = get_def(key, "system")
    except KeyError:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"unknown system setting: {key!r}",
        )
    if d.env_var:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"{key!r} is a read-only bootstrap setting (sourced from env)",
        )
    if not d.surfaced:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"{key!r} is not editable through the System Configuration UI",
        )
    actor = admin.email or admin.user_id

    async def audit_change(before: Any, after: Any) -> None:
        if d.sensitive_display:
            before = after = "[redacted]"
        default = default_for_key(key)
        await system_audit(
            sys_db, action="settings.update", severity="warn",
            actor_email=actor, target_type="system_setting", target_name=key,
            detail={
                "before": default if before is None else before,
                "after": default if after is None else after,
            },
            required=True,
        )

    try:
        await set_setting(
            key, body.value,
            actor=actor,
            system_session=sys_db,
            audit_change=audit_change,
        )
    except (ValueError, KeyError) as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        )

    # Re-read committed values for this process too. An overlapping write or
    # poll cannot publish a stale request payload over a newer committed value.
    await refresh_system_snapshot(live_only=True, session=sys_db)

    return {"status": "ok", "key": key, "restart_required": d.restart_required}


@router.get("/restart-pending", response_model=list[RestartPendingItem])
async def get_restart_pending(
    sys_db: AsyncSession = Depends(get_system_db),
    _admin: CurrentUser = Depends(require_system_admin),
) -> list[RestartPendingItem]:
    """List saved settings that a running service has not loaded yet, and the services to restart."""
    rows = await list_pending_restart(sys_db)
    return [RestartPendingItem(**r) for r in rows]


@router.get("/bootstrap", response_model=list[BootstrapItem])
async def get_bootstrap_view(
    _admin: CurrentUser = Depends(require_system_admin),
) -> list[BootstrapItem]:
    """Return the read-only bootstrap fields sourced from .env.

    Secrets are masked; non-secret fields are displayed verbatim so the
    operator can verify what's in effect without SSHing into the host.
    """
    s = get_settings()

    def mask(v: str) -> str:
        if not v:
            return "(empty)"
        return f"***** ({len(v)} chars)"

    items = [
        BootstrapItem(
            name="SYSTEM_DATABASE_URL",
            value=_redact_dsn(s.SYSTEM_DATABASE_URL),
            sensitive=True,
            description="System DB DSN. Stored credentials are masked in this view.",
        ),
        BootstrapItem(
            name="CREDENTIAL_ENCRYPTION_KEY",
            value=mask(s.CREDENTIAL_ENCRYPTION_KEY),
            sensitive=True,
            description="Fernet key used to encrypt source DB credentials at rest.",
        ),
        BootstrapItem(
            name="JWT_SECRET_KEY",
            value=mask(s.JWT_SECRET_KEY),
            sensitive=True,
            description="HMAC signing key for issued JWTs.",
        ),
        BootstrapItem(
            name="JWT_ALGORITHM",
            value=s.JWT_ALGORITHM,
            sensitive=False,
            description="JWT signing algorithm.",
        ),
        BootstrapItem(
            name="SYSTEM_ADMIN_EMAIL",
            value=s.SYSTEM_ADMIN_EMAIL,
            sensitive=False,
            description="Login email of the bootstrap system administrator.",
        ),
        BootstrapItem(
            name="SYSTEM_ADMIN_PASSWORD",
            value=mask(s.SYSTEM_ADMIN_PASSWORD),
            sensitive=True,
            description="Bootstrap system admin password (rotate via .env).",
        ),
        BootstrapItem(
            name="JDBC_PORT",
            value=str(s.JDBC_PORT),
            sensitive=False,
            description="PostgreSQL wire-protocol port for the gateway.",
        ),
        BootstrapItem(
            name="XMLA_PORT",
            value=str(s.XMLA_PORT),
            sensitive=False,
            description="XMLA/HTTP port for the gateway.",
        ),
        BootstrapItem(
            name="QUERY_ROUTER_URL",
            value=s.QUERY_ROUTER_URL,
            sensitive=False,
            description="Internal URL the gateway uses to reach the query router.",
        ),
        BootstrapItem(
            name="MODEL_SERVICE_URL",
            value=s.MODEL_SERVICE_URL,
            sensitive=False,
            description="Internal URL services use to reach model-service.",
        ),
        BootstrapItem(
            name="OPTIMIZER_URL",
            value=s.OPTIMIZER_URL,
            sensitive=False,
            description="Internal URL services use to reach the optimizer.",
        ),
        BootstrapItem(
            name="CORS_ORIGINS",
            value=s.CORS_ORIGINS,
            sensitive=False,
            description="Comma-separated CORS allow-list (read at startup).",
        ),
        BootstrapItem(
            name="SMTP_HOST",
            value=s.SMTP_HOST or "(empty)",
            sensitive=False,
            description="Mail server for alert e-mail. Empty turns e-mail off.",
        ),
        BootstrapItem(
            name="SMTP_PORT",
            value=str(s.SMTP_PORT),
            sensitive=False,
            description="Mail server port.",
        ),
        BootstrapItem(
            name="SMTP_USER",
            value=s.SMTP_USER or "(empty)",
            sensitive=False,
            description="Account used to sign in to the mail server.",
        ),
        BootstrapItem(
            name="SMTP_PASSWORD",
            value=mask(s.SMTP_PASSWORD),
            sensitive=True,
            description="Mail server password.",
        ),
        BootstrapItem(
            name="SMTP_FROM",
            value=s.SMTP_FROM,
            sensitive=False,
            description="Sender address of alert e-mail.",
        ),
        BootstrapItem(
            name="LDAP_ENABLED",
            value=str(s.LDAP_ENABLED).lower(),
            sensitive=False,
            description="Whether directory sign-in is on.",
        ),
        BootstrapItem(
            name="LDAP_URL",
            value=s.LDAP_URL or "(empty)",
            sensitive=False,
            description="Directory server used for sign-in.",
        ),
        BootstrapItem(
            name="LDAP_BIND_DN",
            value=s.LDAP_BIND_DN or "(empty)",
            sensitive=False,
            description="Account used to search the directory.",
        ),
        BootstrapItem(
            name="LDAP_BIND_PASSWORD",
            value=mask(s.LDAP_BIND_PASSWORD),
            sensitive=True,
            description="Password of the directory search account.",
        ),
        BootstrapItem(
            name="KRB5_KTNAME",
            value=s.KRB5_KTNAME or "(empty)",
            sensitive=False,
            description="Keytab for Windows sign-in to Excel connections. Empty turns it off.",
        ),
        BootstrapItem(
            name="RATE_LIMIT_STORAGE_URI",
            value=_redact_dsn(s.RATE_LIMIT_STORAGE_URI) or "(empty)",
            sensitive=True,
            description="Shared store for rate-limit counters. Empty keeps counters in each replica.",
        ),
    ]
    return items


def _redact_dsn(dsn: str) -> str:
    """Replace the password section of a DSN with stars."""
    if "://" not in dsn or "@" not in dsn:
        return dsn
    scheme, rest = dsn.split("://", 1)
    if "@" not in rest:
        return dsn
    creds, host_part = rest.rsplit("@", 1)
    if ":" in creds:
        user, _ = creds.split(":", 1)
        return f"{scheme}://{user}:*****@{host_part}"
    return dsn
