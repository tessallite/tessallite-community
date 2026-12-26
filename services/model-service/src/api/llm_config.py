"""LLM Provider Configuration CRUD + test endpoints — project-scoped.

Post 2026-04 admin-config restructure: ``LLMProviderConfig`` is a
project-scoped entity (FK ``project_id``). The endpoint moved from the
tenant-level ``/settings/llm`` to ``/api/v1/projects/{project_id}/llm-configs``.
The ``is_active`` "tenant default" concept is gone — the project's
agent and judge assignments are stored in ProjectAgentConfig.

Endpoints:

  GET    /api/v1/projects/{project_id}/llm-configs
  POST   /api/v1/projects/{project_id}/llm-configs
  PUT    /api/v1/projects/{project_id}/llm-configs/{config_id}
  DELETE /api/v1/projects/{project_id}/llm-configs/{config_id}
  POST   /api/v1/projects/{project_id}/llm-configs/{config_id}/test

RBAC: ``require_role('admin')`` for write paths, ``require_role('viewer')``
for read paths. Both saved and ad-hoc tests require project admin.
"""
from __future__ import annotations

from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from shared.auth.project_access import load_scoped_record
from shared.config.bootstrap import system_snapshot_get
from shared.config.settings import get_settings
from shared.db.models import LLMProviderConfig, Project
from shared.db.session import get_tenant_db
# Shared service-account-auth policy (single source of truth across the CRUD
# guard, the import neutraliser, and the Google adapter). Aliased to the
# historical private name used across this module + its tests.
from shared.audit.agent import audit_management
from shared.llm.adapter import validate_provider_options
from shared.llm.sa_auth import canonical_provider
from shared.llm.base_url_validator import validate_llm_base_url
from shared.llm.sa_auth import (
    service_account_auth_allowed,
    uses_service_account_auth as _uses_service_account_auth,
)
from shared.schemas.domains.tenants_projects import redact_config_bag
from shared.schemas.pydantic_models import (
    LLMConnectionTestRequest,
    LLMConnectionTestResponse,
    LLMProviderConfigCreate,
    LLMProviderConfigResponse,
    LLMProviderConfigUpdate,
)
from src.auth.middleware import CurrentUser, forbid_embed_user
from src.auth.rbac import require_role

settings = get_settings()
router = APIRouter(
    prefix="/projects/{project_id}/llm-configs",
    tags=["llm-config"],
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

async def _project_config(db, project_id: UUID, config_id: UUID, *, lock=False):
    # Serialize credential checks with destination changes by other editors.
    record = await load_scoped_record(
        db, LLMProviderConfig, config_id, project_id=project_id, with_for_update=lock
    )
    if record is None:
        raise HTTPException(status_code=404, detail="LLM config not found")
    return record


def _uses_operator_key(config: dict | None) -> bool:
    return (config or {}).get("use_operator") is True


def _can_retain_key(record, provider, base_url, config) -> bool:
    return (
        canonical_provider(record.provider) == canonical_provider(provider)
        and record.base_url == base_url
        and not _uses_service_account_auth(record.provider, record.config)
        and not _uses_service_account_auth(provider, config)
        and not _uses_operator_key(record.config)
        and not _uses_operator_key(config)
    )


def _encrypt_api_key(raw: str | None) -> bytes | None:
    if not raw or not raw.strip():
        return None
    # Rotation-aware: encrypts under the current key (the first rotation key).
    from shared.security.credential_crypto import encrypt_str
    return encrypt_str(raw)


def _require_saved_key(record: LLMProviderConfig) -> str:
    from shared.llm.adapter import decrypt_api_key

    try:
        key = decrypt_api_key(record.encrypted_api_key)
    except ValueError:
        key = None
    if not key or not key.strip():
        raise HTTPException(status_code=400, detail="Saved API key unavailable. Enter a replacement.")
    return key


def _guard_service_account_auth(provider: str | None, config: dict | None) -> None:
    """Reject non-API-key (service-account/OAuth) LLM auth unless an operator has
    explicitly enabled it via ``LLM_ALLOW_SERVICE_ACCOUNT_AUTH``. Keeps spend on a
    bring-your-own API key by default so a project admin cannot point the agent at
    the deployment's cloud credentials (cost-leak hardening)."""
    if _uses_service_account_auth(provider, config) and not service_account_auth_allowed():
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=(
                "Service-account / OAuth LLM auth (e.g. google_mode='vertex_ai') is "
                "disabled on this deployment. Use a bring-your-own API key instead, "
                "or set LLM_ALLOW_SERVICE_ACCOUNT_AUTH=true to allow cloud-credential "
                "billing."
            ),
        )


def _guard_options(provider, url, options, has_key):
    try:
        validate_provider_options(provider, url, options, has_key=has_key)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


def _guard_base_url(base_url: str | None) -> None:
    """Reject a ``base_url`` that is not on the SSRF allowlist (Bug-7108).

    Translates the shared ``validate_llm_base_url`` ``ValueError`` into a 400
    HTTPException so the persistence layer never stores a disallowed URL.
    """
    try:
        validate_llm_base_url(base_url)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        ) from exc


async def _ensure_project(db, project_id: UUID) -> Project:
    project = await db.get(Project, project_id)
    if project is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Project {project_id} not found",
        )
    return project


def _to_response(record: LLMProviderConfig) -> LLMProviderConfigResponse:
    resp = LLMProviderConfigResponse.model_validate(record)
    resp.provider = canonical_provider(record.provider)
    resp.has_api_key = record.encrypted_api_key is not None
    # Bug-8259: ``config`` is plaintext JSONB and this response is readable by
    # every project VIEWER, while writing it needs only project admin. The
    # write path now rejects secret-like keys, but a row written before that
    # gate — or by any non-API writer — could still carry one. Strip on every
    # read, using the same barrier the connection config echo uses. The LLM
    # edit dialog rebuilds ``config`` from a closed set of named form fields
    # (anthropic_api_version, google_mode/project/location), so redaction here
    # cannot round-trip a placeholder back into storage.
    resp.config = redact_config_bag(record.config or {})
    return resp


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------

@router.get(
    "",
    response_model=list[LLMProviderConfigResponse],
    dependencies=[require_role("viewer")],
)
async def list_llm_configs(
    project_id: UUID,
    current_user: CurrentUser = Depends(forbid_embed_user),
) -> list[LLMProviderConfigResponse]:
    async for db in get_tenant_db(current_user.tenant_id):
        await _ensure_project(db, project_id)
        result = await db.execute(
            select(LLMProviderConfig)
            .where(LLMProviderConfig.project_id == project_id)
            .order_by(LLMProviderConfig.created_at)
        )
        return [_to_response(c) for c in result.scalars().all()]
    raise HTTPException(status_code=500, detail="DB session exhausted")



_DUPLICATE_NAME_CONSTRAINT = "uq_llm_config_project_display_name"


async def _commit_config(db, record=None, user=None, action=None, *, fields=()) -> None:
    """Bug-11401: a display name already used in the project is a conflict
    (409) the user can fix, not a server error."""
    try:
        if record is not None:
            await db.flush()
            await audit_management(db, user, record.project_id, action, record.id,
                                   fields=sorted(fields), provider=record.provider,
                                   use_operator=_uses_operator_key(record.config))
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        if _DUPLICATE_NAME_CONSTRAINT in str(getattr(exc, "orig", exc)):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="An LLM configuration with this name already exists in this project.",
            ) from None
        raise


@router.post(
    "",
    response_model=LLMProviderConfigResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[require_role("admin")],
)
async def create_llm_config(
    project_id: UUID,
    body: LLMProviderConfigCreate,
    current_user: CurrentUser = Depends(forbid_embed_user),
) -> LLMProviderConfigResponse:
    _guard_service_account_auth(body.provider, body.config)
    _guard_base_url(body.base_url)
    vertex = _uses_service_account_auth(body.provider, body.config)
    use_operator = _uses_operator_key(body.config)
    has_key = bool(body.api_key.strip())
    _guard_options(body.provider, body.base_url, body.config, has_key)
    if not vertex and not use_operator and not has_key:
        raise HTTPException(status_code=400, detail="Enter an API key.")
    async for db in get_tenant_db(current_user.tenant_id):
        await _ensure_project(db, project_id)
        record = LLMProviderConfig(
            project_id=project_id,
            provider=canonical_provider(body.provider),
            display_name=body.display_name,
            base_url=body.base_url,
            encrypted_api_key=None if (vertex or use_operator) else _encrypt_api_key(body.api_key),
            model_name=body.model_name,
            max_tokens=body.max_tokens,
            temperature=body.temperature,
            timeout_seconds=body.timeout_seconds,
            config=body.config or {},
        )
        db.add(record)
        await _commit_config(db, record, current_user, "llm_config.create")
        await db.refresh(record)
        return _to_response(record)
    raise HTTPException(status_code=500, detail="DB session exhausted")


@router.put(
    "/{config_id}",
    response_model=LLMProviderConfigResponse,
    dependencies=[require_role("admin")],
)
async def update_llm_config(
    project_id: UUID,
    config_id: UUID,
    body: LLMProviderConfigUpdate,
    current_user: CurrentUser = Depends(forbid_embed_user),
) -> LLMProviderConfigResponse:
    async for db in get_tenant_db(current_user.tenant_id):
        await _ensure_project(db, project_id)
        record = await _project_config(db, project_id, config_id, lock=True)
        updates = body.model_dump(exclude_unset=True)
        if any(value is None and key not in {"api_key", "base_url", "max_tokens"} for key, value in updates.items()):
            raise HTTPException(status_code=400, detail="Only the base URL, API key and output limit can be cleared.")
        # Guard on the EFFECTIVE post-update provider/config so an update can't
        # switch an existing row to service-account/OAuth auth either.
        provider = updates.get("provider", record.provider)
        config = updates.get("config", record.config)
        if not provider:
            raise HTTPException(status_code=400, detail="Provider is required")
        _guard_service_account_auth(provider, config)
        if canonical_provider(provider) != canonical_provider(record.provider):
            # A replacement key must not be routed to the previous provider.
            updates.setdefault("base_url", None)
        # Bug-7108: validate base_url against the SSRF allowlist before
        # persisting. Check the effective post-update value: if the caller
        # sends base_url, validate that; otherwise the existing value is
        # already stored (it was validated at create-time or pre-dates the
        # guard — we do NOT retroactively reject untouched rows).
        if "base_url" in updates:
            _guard_base_url(updates["base_url"])
        key = updates.pop("api_key", None)
        vertex = _uses_service_account_auth(provider, config)
        use_operator = _uses_operator_key(config)
        effective_base_url = updates.get("base_url", record.base_url)
        if vertex:
            record.encrypted_api_key = None
        elif use_operator:
            _guard_options(provider, effective_base_url, config, bool(key and key.strip()))
            record.encrypted_api_key = None
        elif key and key.strip():
            record.encrypted_api_key = _encrypt_api_key(key)
        elif not _can_retain_key(record, provider, effective_base_url, config):
            raise HTTPException(status_code=400, detail="Enter an API key for the new provider or address.")
        elif "api_key" in body.model_fields_set:
            raise HTTPException(status_code=400, detail="Enter an API key or omit it to keep the saved key.")
        else:
            _require_saved_key(record)
        for k, v in updates.items():
            setattr(record, k, v)
        record.provider = canonical_provider(record.provider)
        _guard_options(record.provider, record.base_url, record.config, bool(record.encrypted_api_key))
        await _commit_config(db, record, current_user, "llm_config.update", fields=body.model_fields_set)
        await db.refresh(record)
        return _to_response(record)
    raise HTTPException(status_code=500, detail="DB session exhausted")


@router.delete(
    "/{config_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[require_role("admin")],
)
async def delete_llm_config(
    project_id: UUID,
    config_id: UUID,
    current_user: CurrentUser = Depends(forbid_embed_user),
) -> None:
    async for db in get_tenant_db(current_user.tenant_id):
        await _ensure_project(db, project_id)
        record = await _project_config(db, project_id, config_id, lock=True)
        await db.delete(record)
        await _commit_config(db, record, current_user, "llm_config.delete")


@router.post(
    "/{config_id}/test",
    response_model=LLMConnectionTestResponse,
    dependencies=[require_role("admin")],
)
async def test_llm_config(
    project_id: UUID,
    config_id: UUID,
    current_user: CurrentUser = Depends(forbid_embed_user),
) -> LLMConnectionTestResponse:
    """Proxy the connection test to the optimizer service, which owns the LLM adapters."""
    async for db in get_tenant_db(current_user.tenant_id):
        await _ensure_project(db, project_id)
        await _project_config(db, project_id, config_id)
        await audit_management(db, current_user, project_id, "llm_config.test", config_id)
        await db.commit()
        return await _proxy_test(current_user, project_id, f"{config_id}/test")
    raise HTTPException(status_code=500, detail="DB session exhausted")


@router.post(
    "/test-adhoc",
    response_model=LLMConnectionTestResponse,
    dependencies=[require_role("admin")],
)
async def test_llm_config_adhoc(
    project_id: UUID,
    body: LLMConnectionTestRequest,
    current_user: CurrentUser = Depends(forbid_embed_user),
) -> LLMConnectionTestResponse:
    """Test an LLM provider configuration without saving it first."""
    _guard_service_account_auth(body.provider, body.config)
    _guard_base_url(body.base_url)
    vertex = _uses_service_account_auth(body.provider, body.config)
    use_operator = _uses_operator_key(body.config)
    has_key = bool(body.api_key.strip())
    _guard_options(body.provider, body.base_url, body.config, has_key)
    if body.stored_config_id is None and not has_key and not vertex and not use_operator:
        raise HTTPException(status_code=400, detail="Enter an API key.")
    payload = body.model_dump(exclude={"stored_config_id"})
    if vertex or use_operator:
        payload["api_key"] = ""
    async for db in get_tenant_db(current_user.tenant_id):
        await _ensure_project(db, project_id)
        if body.stored_config_id is not None:
            record = await _project_config(db, project_id, body.stored_config_id)
            if body.api_key or not _can_retain_key(record, body.provider, body.base_url, body.config):
                raise HTTPException(status_code=400, detail="Cannot reuse this configuration's API key.")
            payload["api_key"] = _require_saved_key(record)
        await audit_management(db, current_user, project_id, "llm_config.test_adhoc")
        await db.commit()
        break
    else:
        raise HTTPException(status_code=500, detail="DB session exhausted")

    return await _proxy_test(current_user, project_id, "test-adhoc", payload)


async def _proxy_test(current_user: CurrentUser, project_id: UUID, path: str, payload=None) -> LLMConnectionTestResponse:
    import httpx
    try:
        headers = {}
        if current_user.raw_token:
            headers["Authorization"] = f"Bearer {current_user.raw_token}"
        # Allow one transport window beyond the optimizer's entire test.
        window = float(system_snapshot_get("control.llm_config_timeout"))
        async with httpx.AsyncClient(timeout=httpx.Timeout(window, read=window + window)) as client:
            resp = await client.post(
                f"{settings.OPTIMIZER_URL}/api/v1/optimize/llm/{path}",
                params={"project_id": str(project_id)},
                headers=headers, json=payload,
            )
        if resp.status_code == 404:
            raise HTTPException(status_code=404, detail="LLM config not found")
        if resp.status_code in (401, 403):
            raise HTTPException(
                status_code=403,
                detail="LLM connection tests require project administrator access",
            )
        if not resp.is_success:
            raise HTTPException(
                status_code=502,
                detail=f"Optimizer returned {resp.status_code}",
            )
        data = resp.json()
        return LLMConnectionTestResponse(
            success=data.get("ok", False),
            message=data.get("error") or "Connection successful",
            latency_ms=data.get("latency_ms"),
        )
    except HTTPException:
        raise
    except httpx.ReadTimeout:
        return LLMConnectionTestResponse(
            success=False, message="Provider test timed out waiting for the optimizer result.",
            latency_ms=None,
        )
    except Exception:
        raise HTTPException(status_code=502, detail="Could not reach optimizer service") from None
