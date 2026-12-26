"""
ProjectConnection CRUD + test-connection endpoint.

Credentials are encrypted with Fernet before storage and never returned in responses.

Role requirements: all mutations and connection testing require admin role.
"""
from __future__ import annotations

import logging
import json
import os
import re
from contextlib import AsyncExitStack, aclosing
from dataclasses import replace
from typing import Any
from uuid import UUID

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from shared.source_executor import (
    cost_cap_for_browser,
    normalize_connection_cost_cap,
    seed_new_connection_cost_cap,
)
from shared.connection_time_zone import time_zone_of
from src.auth.forwarding import forward_token as _extract_bearer
from shared.aggregate_connection import model_ids_for_source_connection
from shared.artifact_target_binding import (
    connection_routing_fingerprint,
    freeze_source_execution_connection,
    invalidate_artifacts_for_connection,
)
from shared.physical_cleanup import PhysicalCleanupIdentityError
from shared.audit.logger import audit_required
from shared.auth.project_access import load_scoped_record
from shared.auth import authority_fence
from shared.config.source_db import BigQueryProjectResolutionError, resolve_connection_bq_project
from shared.config.settings import get_settings
from shared.db.models import DataSource, DataTarget, Model, ProjectConnection
from shared.schemas.domains.tenants_projects import (
    credential_preview,
    redact_config_bag,
)

from shared.security.credential_crypto import decrypt_json, encrypt_json
from shared.db.session import calendar_storage_guard_db, get_tenant_db
from shared.schemas.pydantic_models import (
    ConnectionCreate,
    ConnectionResponse,
    ConnectionTestRequest,
    ConnectionUpdate,
    ProfileTablesRequest,
)
from src.auth.middleware import CurrentUser, forbid_embed_user
from src.auth.rbac import require_role
from src.licensing_guard import enforce_demo_source_locked
from src.api.calendar import validate_calendar_connection_update
from src.api.versions import _evict_query_router_cache

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/projects/{project_id}/connections", tags=["connections"])

# Historical private name for the shared config-bag redactor. The logic moved to
# ``shared.schemas.domains.tenants_projects`` (Bug-8259) so the LLM-provider
# config bag echoes through the exact same barrier as the connection one; the
# alias keeps this module's call site and its test unchanged.
_redact_credential_preview_value = redact_config_bag

# Google Cloud project ID syntax, including legacy domain-scoped projects.
_BIGQUERY_PROJECT_ID = re.compile(
    r"(?:(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+"
    r"[a-z](?:[a-z0-9-]{0,61}[a-z0-9])?:)?"
    r"[a-z][a-z0-9-]{4,28}[a-z0-9]"
)


def _cost_cap_config(
    connector: str, config: dict | None, *, creating: bool = False,
) -> dict:
    """Keep cap parsing in its owner and expose its errors at the HTTP boundary."""
    normalizer = seed_new_connection_cost_cap if creating else normalize_connection_cost_cap
    try:
        return normalizer(connector, config)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=[{
            "loc": ["body", "config", "bq_max_bytes_billed"],
            "msg": str(exc),
            "type": "value_error",
        }]) from exc


def _encrypt(data: dict) -> bytes:
    # Rotation-aware: encrypts under the current key, decrypts under current
    # or any previous key during a rotation window (F-014-03).
    return encrypt_json(data)


def _decrypt(data: bytes) -> dict:
    return decrypt_json(data)


# F-014-17: sentinel that explicitly clears a stored credential field. The edit
# dialog treats a blank field as "keep stored value" (so users need not retype
# the password), which meant there was no way to *remove* a secret — e.g.
# switching a Spark connection from LDAP to NOSASL left the old password in the
# encrypted blob forever. Sending this sentinel as a field value removes the key.
CREDENTIAL_CLEAR_SENTINEL = "__CLEAR__"

# Bug-7162: the same "blank means keep" rule also makes a legitimately EMPTY
# value unreachable. The credentials blob carries non-secret coordinates too
# (``database``, ``schema``, ``user``, ``role``, ...), so an admin who needs to
# blank one — e.g. drop an explicit Snowflake role so the account default
# applies — has no way to say so: ``""`` is read as "unchanged" and
# :data:`CREDENTIAL_CLEAR_SENTINEL` removes the key entirely, which is a
# different state to a connector that distinguishes "present but empty" from
# "absent". This sentinel sets the key to the empty string explicitly.
CREDENTIAL_EMPTY_SENTINEL = "__EMPTY__"


def _merge_credentials(existing: dict, new_creds: dict) -> dict:
    """Merge ``new_creds`` over ``existing`` for an edit/test.

    Rules (F-014-17 + Bug-7162):
    - A blank/``None`` value means "keep the stored value" (lets the edit
      dialog omit unchanged secrets).
    - The :data:`CREDENTIAL_CLEAR_SENTINEL` value explicitly removes the key.
    - The :data:`CREDENTIAL_EMPTY_SENTINEL` value explicitly sets the key to
      the empty string.
    - Any other value overwrites the stored one.
    """
    merged = dict(existing)
    for key, val in (new_creds or {}).items():
        if val == CREDENTIAL_CLEAR_SENTINEL:
            merged.pop(key, None)
        elif val == CREDENTIAL_EMPTY_SENTINEL:
            merged[key] = ""
        elif val not in (None, ""):
            merged[key] = val
    return merged


def _credentials_preview(enc: bytes | None) -> dict:
    """Decrypt and return ONLY the allowlisted non-secret connection
    coordinates so the edit dialog can pre-fill host, port, database,
    username, ... (Bug-6215).

    This is an allowlist, not a denylist: see
    ``shared.schemas.domains.tenants_projects.credential_preview``. A
    key-name denylist cannot cover a private key carried as the VALUE of an
    innocuous key (a PEM blob or a service-account JSON string), which is
    exactly the BigQuery shape that made this a leak.

    Bug-7158: when decryption fails (corrupted blob, key rotation without
    re-encryption), log a warning so operators can find the affected
    connection in logs. The ``return {}`` fallback is kept so one
    misconfigured connection does not break the connection list endpoint.
    """
    if not enc:
        return {}
    try:
        raw = _decrypt(enc)
    except Exception:
        logger.warning(
            "Bug-7158: credential blob decryption failed -- returning "
            "empty preview. The encrypted_credentials blob may be "
            "corrupted or encrypted under a rotated-out key.",
            exc_info=True,
        )
        return {}
    return credential_preview(raw)


def _reject_unsafe_service_account_key(connector: str | None, creds: dict | None) -> None:
    """Refuse to store a BigQuery key file whose sign-in addresses are not Google's.

    Source database addresses are not judged here: a connection is tried as given.
    """
    from shared.schemas.connection_type import normalize_connection_type
    from shared.security.service_account_key import (
        ServiceAccountKeyError,
        assert_service_account_endpoints_allowed,
        parse_service_account_info,
    )

    if (normalize_connection_type((connector or "").lower()) or "") != "bigquery":
        return
    try:
        sa_info = parse_service_account_info(creds, allow_empty=True)
    except ValueError as exc:
        raise HTTPException(
            status_code=422,
            detail=f"The service-account key is not valid JSON: {exc}",
        ) from exc
    if sa_info is None:
        return
    try:
        assert_service_account_endpoints_allowed(sa_info)
    except ServiceAccountKeyError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


def _require_service_account_key(connector: str | None, creds: dict | None) -> None:
    """Require the structure of a BigQuery service-account key, not just a value.

    Checked on create and credential edits against the merged result. Explicit
    key removal uses the existing credentials-required state instead.
    """
    from shared.schemas.connection_type import normalize_connection_type

    if (normalize_connection_type((connector or "").lower()) or "") != "bigquery":
        return
    from shared.security.service_account_key import parse_service_account_info

    try:
        sa_info = parse_service_account_info(creds or {})
    except ValueError as exc:
        raise HTTPException(
            status_code=422, detail="The service-account key is not valid JSON.",
        ) from exc
    if not isinstance(sa_info, dict) or sa_info.get("type") != "service_account" or any(
        not isinstance(sa_info.get(field), str) or not sa_info[field].strip()
        for field in ("private_key", "client_email", "token_uri")
    ):
        raise HTTPException(
            status_code=422,
            detail=(
                "A BigQuery connection needs a service-account key file with "
                "type service_account, private_key, client_email and token_uri."
            ),
        )


def _drop_unused_auth_secrets(connector: str | None, creds: dict) -> dict:
    """Remove a Spark username/password once the connection no longer uses LDAP.

    Bug-11713: the edit dialog hides these fields for NOSASL, so the merge must
    drop them; otherwise the obsolete secret stays in the encrypted blob.
    """
    from shared.schemas.connection_type import normalize_connection_type

    if normalize_connection_type((connector or "").lower()) != "hadoop_spark":
        return creds
    if creds.get("auth_method") in (None, "", "LDAP"):
        return creds
    return {k: v for k, v in creds.items() if k not in ("username", "password")}


def _stored_credentials(c: ProjectConnection, *, type_changing: bool) -> dict:
    """Decrypted stored credentials, the "before" state of an edit.

    A type change replaces the credentials, so it never needed the old blob;
    an undecryptable one then counts as empty rather than blocking the repair.
    """
    if not c.encrypted_credentials:
        return {}
    try:
        return _decrypt(c.encrypted_credentials)
    except Exception:
        if not type_changing:
            raise
        return {}


def _public_bigquery_project_id(value: Any) -> str | None:
    """Disclose a resolved project only when it passes the credential preview
    policy and is a well-formed Google Cloud project ID; otherwise None."""
    project = credential_preview({"project_id": value}).get("project_id")
    if not isinstance(project, str):
        return None
    project = project.strip()
    return project if _BIGQUERY_PROJECT_ID.fullmatch(project) else None


def _to_response(c: ProjectConnection) -> ConnectionResponse:
    resp = ConnectionResponse.model_validate(c)
    # F-014-01 (Bug-7983): the write path now rejects secret-like keys in
    # ``config`` (schema validator ``_validate_non_sensitive_config``), but a
    # pre-existing row created before that gate could still carry a plaintext
    # secret in JSONB. Strip sensitive keys from ``config`` on every read so no
    # such value is ever echoed back to a caller (including modelers who can
    # list connections). This is the response-side belt to the write-side gate.
    from shared.connection_behaviour import (
        PROFILE_CONFIG_KEY,
        arithmetic_needs_connection_test,
        average_needs_connection_test,
        profile_of,
        warnings_for,
    )

    stored_config = dict(c.config or {})
    measured = stored_config.pop(PROFILE_CONFIG_KEY, None)
    resp.config = cost_cap_for_browser(_redact_credential_preview_value(stored_config))
    try:
        resp.bigquery_project_id = _public_bigquery_project_id(resolve_connection_bq_project(c))
    except BigQueryProjectResolutionError:
        # Keep the connection editable when its stored identity is unreadable.
        # Consumers that need proof of project scope must refuse a null identity.
        resp.bigquery_project_id = None
    resp.behaviour_measured_at = (
        measured.get("measured_at") if isinstance(measured, dict) and profile_of(c) else None
    )
    resp.behaviour_warnings = warnings_for(
        profile_of(c), average_stale=average_needs_connection_test(c),
        arithmetic_stale=arithmetic_needs_connection_test(c),
    )
    resp.credentials_preview = _credentials_preview(c.encrypted_credentials)
    from shared.source_executor import connection_credentials_missing
    resp.credentials_required = connection_credentials_missing(c)
    return resp


async def _get_connection_dependents(
    db: AsyncSession, connection_id: UUID, *, project_id: UUID
) -> tuple[bool, list[str]]:
    """Whether any model uses this connection via DataSource or DataTarget, and
    the display names of those in ``project_id``.

    An imported source or target of another project can use the connection. It
    blocks the delete, but its model is not named to this project's admin.

    Bug-7161: the previous implementation ran two separate queries for
    DataSource and DataTarget, creating a TOCTOU race where a concurrent
    source/target creation between the two checks could allow a delete to
    proceed despite a live dependent. Now both are fetched in a single
    UNION ALL query.
    """
    from sqlalchemy import union_all

    combined = union_all(
        select(DataSource.model_id).where(
            DataSource.project_connection_id == connection_id
        ),
        select(DataTarget.model_id).where(
            DataTarget.project_connection_id == connection_id
        ),
    ).subquery()

    model_ids = (
        await db.execute(select(combined.c.model_id))
    ).scalars().all()
    model_ids_set = set(model_ids)

    if not model_ids_set:
        return False, []

    names = (
        await db.execute(
            select(Model.display_name).where(
                Model.id.in_(model_ids_set), Model.project_id == project_id,
            )
        )
    ).scalars().all()
    return True, list(names)


async def _run_connection_test(
    connector: str,
    creds: dict,
    config: dict,
    *,
    bearer: str,
    project_id: UUID,
) -> dict:
    """Draft / merged Test Connection via the query-router (F-014-04)."""
    result = await _connection_introspect_via_router(
        "test-draft",
        {
            "project_id": str(project_id),
            "connection_type": connector,
            "credentials": creds,
            "config": config or {},
        },
        bearer,
        timeout_s=130.0,
    )
    if isinstance(result, dict):
        return result
    return {"ok": False, "detail": "Unexpected test response"}


def tables_from_discover_payload(raw: list | dict | None) -> list[dict]:
    """Unwrap ``{tables, truncated}`` or a legacy list from discover-tables."""
    if isinstance(raw, dict):
        tables = raw.get("tables") or []
        return [t for t in tables if isinstance(t, dict)]
    if isinstance(raw, list):
        return [t for t in raw if isinstance(t, dict)]
    return []


def _check_time_zone(connector: str | None, config: dict | None) -> None:
    """Constitution 4.18: the optional time zone must be one the database can set."""
    from shared.connection_time_zone import validate_time_zone

    try:
        validate_time_zone(connector, config)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


def _without_profile(config: dict | None) -> dict:
    """A client never sets the measured profile (constitution 4.17)."""
    from shared.connection_behaviour import strip_profile

    return strip_profile(config)


async def _measure_behaviour(db: AsyncSession, conn: ProjectConnection, request: Request) -> str:
    """Probe ``conn`` through the query router, store its behaviour profile and
    return the outcome: measured, incomplete or not measured.

    Constitution 4.17. Measured when a connection is created, tested, or
    added to a model as a source (including re-pointing a source to it); an
    edit that can change the database's behaviour clears the profile and the
    saved connection is then measured again. A probe that cannot run leaves the
    stored profile as it is: never measured stays unknown, and unknown never
    matches another connection, so it costs acceleration, never a wrong answer.
    A measurement that ran out of time is stored with the answers it has.
    """
    from shared.connection_behaviour import (
        MEASURE_SECONDS, NOT_MEASURED, PROFILE_CONFIG_KEY, measurement_outcome,
    )

    # The probes take time; an edit committed meanwhile must win. Measure the
    # state read now and store only if it is still the state afterwards.
    await _reload_connection(db, conn)
    measured_state = _behaviour_state(conn)
    try:
        result = await _connection_introspect_via_router(
            "behaviour",
            {"connection_id": str(conn.id), "project_id": str(conn.project_id)},
            _extract_bearer(request),
            # The router ends the measurement itself; this leaves it time to
            # close the source session and answer.
            timeout_s=MEASURE_SECONDS + 30,
        )
    except Exception as exc:  # the connection itself is saved either way
        logger.warning("Behaviour probe failed for connection %s: %s", conn.id, exc)
        return NOT_MEASURED
    profile = result.get("profile") if isinstance(result, dict) else None
    if not isinstance(profile, dict):
        return NOT_MEASURED
    await _reload_connection(db, conn, with_for_update=True)
    if _behaviour_state(conn) != measured_state:
        logger.info("Connection %s changed while it was measured; profile not stored", conn.id)
        # The rollback releases the lock and expires ``conn``; read the newer
        # saved state so a caller returns what is stored.
        await db.rollback()
        await _reload_connection(db, conn)
        return NOT_MEASURED
    conn.config = {**_without_profile(conn.config), PROFILE_CONFIG_KEY: profile}
    await db.commit()
    await _reload_connection(db, conn)
    return measurement_outcome(profile["results"])


async def _reload_connection(db: AsyncSession, conn: ProjectConnection, **kwargs: Any) -> None:
    """Load ``conn``'s saved state; 404 when it was deleted meanwhile."""
    from sqlalchemy.exc import InvalidRequestError

    try:
        await db.refresh(conn, **kwargs)
    except InvalidRequestError:
        await db.rollback()
        raise HTTPException(status_code=404, detail="Connection not found") from None


def _behaviour_state(conn: ProjectConnection) -> tuple:
    """Routing identity deliberately ignores password rotations. Probes cannot."""
    return (
        connection_routing_fingerprint(conn),
        conn.encrypted_credentials,
        json.dumps(_without_profile(conn.config), sort_keys=True, default=str),
    )


@router.post(
    "",
    response_model=ConnectionResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[require_role("admin")],
)
async def create_connection(
    project_id: UUID,
    body: ConnectionCreate,
    current_user: CurrentUser = Depends(forbid_embed_user),
    request: Request = None,
) -> ConnectionResponse:
    await enforce_demo_source_locked(current_user.tenant_id)
    _reject_unsafe_service_account_key(body.connection_type, body.credentials)
    _check_time_zone(body.connection_type, body.config)
    if body.credentials:
        # Bug-11598: no credentials at all is shown as "credentials required";
        # a partial BigQuery set would be shown as configured.
        _require_service_account_key(body.connection_type, body.credentials)
    config = _cost_cap_config(body.connection_type, _without_profile(body.config), creating=True)
    async for db in get_tenant_db(current_user.tenant_id):
        encrypted = _encrypt(_drop_unused_auth_secrets(body.connection_type, body.credentials))
        conn = ProjectConnection(
            project_id=project_id,
            display_name=body.display_name,
            connection_type=body.connection_type,
            encrypted_credentials=encrypted,
            config=config,
        )
        db.add(conn)
        await db.flush()
        # F-022-01/F-022-02: creating a source/target connection is a protected
        # mutation; fail closed so it cannot commit without a durable record.
        await audit_required(
            db, action="connection.create", severity="warn",
            actor_email=current_user.email,
            target_type="connection", target_id=conn.id,
            target_name=conn.display_name,
            detail={"connection_type": conn.connection_type},
        )
        await db.commit()
        await db.refresh(conn)
        from shared.source_executor import connection_credentials_missing

        if request is not None and not connection_credentials_missing(conn):
            await _measure_behaviour(db, conn, request)
        return _to_response(conn)


@router.get("", response_model=list[ConnectionResponse])
async def list_connections(
    project_id: UUID,
    current_user: CurrentUser = Depends(forbid_embed_user),
    _: None = require_role("modeler"),
) -> list[ConnectionResponse]:
    async for db in get_tenant_db(current_user.tenant_id):
        result = await db.execute(
            select(ProjectConnection)
            .where(ProjectConnection.project_id == project_id)
            .order_by(ProjectConnection.display_name)
        )
        return [_to_response(c) for c in result.scalars().all()]


@router.get(
    "/{connection_id}",
    response_model=ConnectionResponse,
    dependencies=[require_role("modeler")],
)
async def get_connection(
    project_id: UUID,
    connection_id: UUID,
    current_user: CurrentUser = Depends(forbid_embed_user),
) -> ConnectionResponse:
    async for db in get_tenant_db(current_user.tenant_id):
        c = await load_scoped_record(
            db, ProjectConnection, connection_id, project_id=project_id
        )
        if c is None:
            raise HTTPException(status_code=404, detail="Connection not found")
        return _to_response(c)


@router.patch(
    "/{connection_id}",
    response_model=ConnectionResponse,
    dependencies=[require_role("admin")],
)
async def update_connection(
    project_id: UUID,
    connection_id: UUID,
    body: ConnectionUpdate,
    current_user: CurrentUser = Depends(forbid_embed_user),
    request: Request = None,
) -> ConnectionResponse:
    await enforce_demo_source_locked(current_user.tenant_id)
    data = body.model_dump(exclude_unset=True)
    route_fields = data.keys() & {"connection_type", "credentials", "config"}
    async with AsyncExitStack() as stack:
        if route_fields:
            # Keep the deployed snapshots and source storage stable until the
            # new route commits. Both Generate and publication use this fence.
            fence = await stack.enter_async_context(calendar_storage_guard_db())
            await authority_fence.lock_calendar_storage(fence, tenant_id=current_user.tenant_id)
        sessions = await stack.enter_async_context(aclosing(get_tenant_db(current_user.tenant_id)))
        db = await anext(sessions)
        c = await load_scoped_record(
            db, ProjectConnection, connection_id, project_id=project_id
        )
        if c is None:
            raise HTTPException(status_code=404, detail="Connection not found")
        if route_fields:
            c = await db.get(
                ProjectConnection, connection_id,
                with_for_update={"key_share": True}, populate_existing=True,
            )
            if c is None or c.project_id != project_id:
                raise HTTPException(status_code=404, detail="Connection not found")
        previous_connection = freeze_source_execution_connection(c)
        # Bug-8473 / Bug-8602: capture the connection's ROUTING identity before
        # the edit. Every aggregate and pocket built through a target on this
        # connection holds rows from the database it addressed at build time;
        # changing where it points (host / port / database / project / dataset —
        # anything but a pure secret) re-points every one of those caches at a
        # different database, where a same-named table would be served instead.
        # Under row-level security that returns rows the principal's policy was
        # never evaluated against. The SAME edit also moves the database every
        # artifact whose model reads FROM this connection was materialised from,
        # which for a cross-database aggregate involves no DataTarget at all.
        _routing_before = connection_routing_fingerprint(c)
        _zone_before = time_zone_of(c.config)
        # F-022-01: capture reconstructive before/after for the audit record.
        # Credential values are secret and never recorded; we only note WHETHER
        # they changed. Non-secret scalar fields carry their prior and new value
        # so a compliance officer can reconstruct exactly what an admin altered.
        _audit_before: dict[str, Any] = {
            "connection_type": c.connection_type,
            "display_name": c.display_name,
        }
        _submitted_fields = sorted(data.keys())
        _credentials_changed = "credentials" in data
        # F-014-10: switching connector type (e.g. postgresql → snowflake)
        # must replace credentials, not merge — otherwise stale keys from the
        # old connector (host, port, ...) are permanently retained in the
        # encrypted blob and the new connection carries dead fields.
        type_changing = (
            "connection_type" in data
            and data["connection_type"] is not None
            and data["connection_type"] != c.connection_type
        )
        effective_connector = data.get("connection_type") or c.connection_type
        stored_creds = _stored_credentials(c, type_changing=type_changing)
        # Everything below is validated on the merged post-edit state before
        # any field of ``c`` is changed.
        merged_creds: dict = {}
        if _credentials_changed:
            merged_creds = _drop_unused_auth_secrets(
                effective_connector,
                _merge_credentials(
                    {} if type_changing else stored_creds,
                    data.pop("credentials") or {},
                ),
            )
            final_creds = merged_creds
        else:
            final_creds = {} if type_changing else stored_creds
        _config_changed = "config" in data
        final_config = _without_profile(data.pop("config")) if _config_changed else (c.config or {})
        if _config_changed:
            final_config = _cost_cap_config(effective_connector, final_config)
        _check_time_zone(effective_connector, final_config)
        removing_key = any(
            (body.credentials or {}).get(field) in (CREDENTIAL_CLEAR_SENTINEL, CREDENTIAL_EMPTY_SENTINEL)
            for field in ("service_account_json", "private_key")
        )
        if _credentials_changed and merged_creds and (
            not removing_key or merged_creds.get("service_account_json") or merged_creds.get("private_key")
        ):
            _require_service_account_key(effective_connector, merged_creds)
        encrypted_credentials = c.encrypted_credentials
        if _credentials_changed or type_changing:
            # A type change without new credentials drops the stale blob so
            # the old connector's secrets are not retained.
            encrypted_credentials = _encrypt(final_creds)
        _profile_cleared = bool(
            _credentials_changed or type_changing
            or (_config_changed and _without_profile(final_config) != _without_profile(c.config))
        )
        if _profile_cleared:
            # Constitution 4.17: the database may now behave differently, so
            # its measured profile no longer applies; it is measured again
            # once the edit has committed (below).
            final_config = _without_profile(final_config)
        else:
            final_config = c.config or {}
        _configures_placeholder = bool(
            _credentials_changed and merged_creds and final_config.get("unconfigured")
        )
        if _configures_placeholder:
            # Bug-10551: entering credentials is what configures an import
            # placeholder; otherwise it stays refused after the key is saved.
            final_config = {
                k: v for k, v in final_config.items()
                if k not in ("unconfigured", "import_placeholder")
            }
        proposed_connection = replace(
            previous_connection,
            connection_type=data.get("connection_type", c.connection_type),
            config=final_config,
            encrypted_credentials=encrypted_credentials,
        )
        # Checked after the merge: the merged credentials are what is stored.
        _reject_unsafe_service_account_key(
            proposed_connection.connection_type,
            _decrypt(encrypted_credentials) if encrypted_credentials else {},
        )
        # Bug-8473 / Bug-8602: if the connection now addresses a different
        # database, take every artifact built through it — written TO it OR read
        # FROM it — out of the serving pool, in THIS transaction so the two can
        # never be observed apart. ``invalidate_artifacts_for_connection`` owns
        # both directions deliberately: this is the only invalidation call a
        # connection edit makes, so a second entry point for the source side
        # would be a gap waiting to be forgotten.
        _moved_model_ids: list[Any] = []
        _zone_changed = time_zone_of(final_config) != _zone_before
        if _zone_changed or connection_routing_fingerprint(proposed_connection) != _routing_before:
            await validate_calendar_connection_update(
                db, previous_connection=previous_connection,
                connection=proposed_connection, current_user=current_user,
            )
            reason = (
                "The connection's time zone changed, so dates and periods in "
                "this cache were cut in the old time zone and it must be "
                "rebuilt before it can serve again."
            ) if _zone_changed else (
                "The connection's database location changed, so this cache "
                "was built against a different database and must be "
                "rebuilt before it can serve again."
            )
            try:
                await invalidate_artifacts_for_connection(
                    db, c.id, reason=reason, storage_edit=True,
                )
            except PhysicalCleanupIdentityError as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc
            _moved_model_ids = await model_ids_for_source_connection(c.id, db)
        if _credentials_changed or type_changing:
            c.encrypted_credentials = encrypted_credentials
        if final_config != (c.config or {}):
            c.config = final_config
        for key, val in data.items():
            setattr(c, key, val)
        # F-022-01/F-022-02: connection changes are a sensitive control-plane
        # mutation. Emit a reconstructive, fail-closed audit record before the
        # commit so the mutation cannot succeed while its evidence is lost.
        await audit_required(
            db, action="connection.update", severity="warn",
            actor_email=current_user.email,
            target_type="connection", target_id=c.id,
            target_name=c.display_name,
            detail={
                "fields": _submitted_fields,
                "credentials_changed": _credentials_changed,
                "connector_type_changed": type_changing,
                "before": _audit_before,
                "after": {
                    "connection_type": c.connection_type,
                    "display_name": c.display_name,
                },
            },
        )
        await db.commit()
        await db.refresh(c)
    # Bug-10474: the query-router's ordinary result cache is keyed without
    # any source identity, so a result read from the OLD database would keep
    # serving until its TTL. Evict each model reading from this connection
    # after the commit (the same owner endpoint deploy and row-security use).
    # ``deploy_epoch`` is deliberately NOT bumped: it is the deploy identity
    # and moving it withholds every served KPI until re-evaluation.
    for model_id in _moved_model_ids:
        await _evict_query_router_cache(model_id, current_user.tenant_id)
    if _profile_cleared and request is not None:
        # The edit cleared the profile (for example a password rotation).
        # Measure the saved connection again, as a test does, so acceleration
        # does not stay off until someone presses Test.
        from shared.source_executor import connection_credentials_missing

        async for db in get_tenant_db(current_user.tenant_id):
            saved = await db.get(ProjectConnection, connection_id)
            if saved is not None and not connection_credentials_missing(saved):
                await _measure_behaviour(db, saved, request)
                return _to_response(saved)
    return _to_response(c)


@router.delete(
    "/{connection_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[require_role("admin")],
)
async def delete_connection(
    project_id: UUID,
    connection_id: UUID,
    confirm: bool = False,
    current_user: CurrentUser = Depends(forbid_embed_user),
) -> None:
    await enforce_demo_source_locked(current_user.tenant_id)
    async for db in get_tenant_db(current_user.tenant_id):
        c = await load_scoped_record(
            db, ProjectConnection, connection_id, project_id=project_id
        )
        if c is None:
            raise HTTPException(status_code=404, detail="Connection not found")

        in_use, dependents = await _get_connection_dependents(
            db, connection_id, project_id=project_id
        )
        if in_use:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={
                    "message": (
                        "Cannot delete connection: it is used by one or more models. "
                        "Remove all sources and targets referencing this connection first."
                    ),
                    "dependent_models": dependents,
                },
            )

        # Bug-7529: require explicit confirmation for destructive deletes.
        # Deleting a connection permanently removes its encrypted credentials
        # and audit evidence associated with the connection identity.
        if not confirm:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={
                    "message": (
                        "Deleting a connection permanently removes its stored "
                        "credentials and cannot be undone. Pass ?confirm=true "
                        "to proceed."
                    ),
                    "connection_name": c.display_name,
                    "connection_type": c.connection_type,
                },
            )

        conn_name = c.display_name
        # F-022-01/F-022-02: destructive connection removal is protected —
        # fail closed so the delete cannot commit without durable evidence.
        await audit_required(
            db, action="connection.delete", severity="critical",
            actor_email=current_user.email,
            target_type="connection", target_id=connection_id,
            target_name=conn_name,
            detail={"connection_type": c.connection_type},
        )
        await db.delete(c)
        await db.commit()


@router.post(
    "/{connection_id}/test",
    status_code=status.HTTP_200_OK,
    dependencies=[require_role("admin")],
)
async def test_connection(
    request: Request,
    project_id: UUID,
    connection_id: UUID,
    current_user: CurrentUser = Depends(forbid_embed_user),
) -> dict:
    """
    Test that the stored credentials can open a real connection.
    Supports every connector in ``shared.source_introspection._TEST_DISPATCH``
    (the one list of testable connection types). Legacy rows whose
    connection_type is still 'jdbc' are transparently routed to the
    hadoop_spark branch via normalize_connection_type.

    F-014-04: the actual source dial happens in the query-router, not here.
    """
    await enforce_demo_source_locked(current_user.tenant_id)
    bearer = _extract_bearer(request)
    async for db in get_tenant_db(current_user.tenant_id):
        c = await load_scoped_record(
            db, ProjectConnection, connection_id, project_id=project_id
        )
        if c is None:
            raise HTTPException(status_code=404, detail="Connection not found")
        result = await _connection_introspect_via_router(
            "test",
            {
                "connection_id": str(connection_id),
                "project_id": str(project_id),
            },
            bearer,
            timeout_s=130.0,
        )
        if isinstance(result, dict):
            if result.get("ok"):
                # Constitution 4.17: a successful test measures the behaviour
                # and says whether that finished, so the screen can show it.
                return {**result, "behaviour": await _measure_behaviour(db, c, request)}
            return result
        return {"ok": False, "detail": "Unexpected test response"}
    return {"ok": False, "detail": "No tenant session"}


_settings = get_settings()


def enforce_profile_batch_limit(requested: int) -> None:
    """Bug-6214: bound the batch so profiling cannot fan out into an unbounded
    set of full-table cardinality scans against the source database."""
    max_tables = _profile_max_tables()
    if max_tables > 0 and requested > max_tables:
        # Bug-9289: the message previously referenced COUNT(*)/COUNT(DISTINCT)
        # which is only accurate for PostgreSQL; BigQuery uses APPROX and
        # __TABLES__. Use a connector-agnostic description.
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=(
                f"Profile request exceeds the maximum of {max_tables} tables "
                f"per call ({requested} requested). Each table triggers "
                f"cardinality and row-count probes against the source "
                f"database; split the request into smaller batches."
            ),
        )


def _profile_max_tables() -> int:
    """Maximum tables accepted in a single profile request (Bug-6214).

    Each table triggers a cardinality probe against the customer's source
    database (exact COUNT on PostgreSQL; APPROX + ``__TABLES__`` on BigQuery),
    so an unbounded batch multiplies into a runaway workload. Bound the batch
    size; override with the ``PROFILE_MAX_TABLES`` env var. A value <= 0
    disables the cap. Read per-call so the env var can be tuned without a restart.
    """
    try:
        return int(os.getenv("PROFILE_MAX_TABLES", "25"))
    except (TypeError, ValueError):
        return 25


async def _connection_introspect_via_router(
    path: str,
    body: dict,
    bearer: str,
    *,
    timeout_s: float = 60.0,
) -> list | dict:
    """Call a query-router ``/introspect/connection/*`` endpoint.

    Bug-6213: centralises discover/profile source access through the
    query-router so the model-service never opens a direct connection to
    the customer's source database.
    """
    url = f"{_settings.QUERY_ROUTER_URL}/api/v1/introspect/connection/{path}"
    # Bug-13236: the router waits on the source; end this task's read-only
    # metadata transactions first so they hold no locks meanwhile.
    await release_task_sessions()
    headers = {"Authorization": f"Bearer {bearer}"}
    async with httpx.AsyncClient(timeout=timeout_s) as client:
        resp = await client.post(url, json=body, headers=headers)
        if resp.status_code >= 400:
            try:
                payload = resp.json()
                detail = (
                    payload.get("detail")
                    if isinstance(payload, dict)
                    else resp.text
                )
            except Exception:
                detail = resp.text or f"Introspect returned HTTP {resp.status_code}"
            raise HTTPException(status_code=resp.status_code, detail=detail)
        return resp.json()


@router.post(
    "/test",
    status_code=status.HTTP_200_OK,
    dependencies=[require_role("admin")],
)
async def test_connection_payload(
    request: Request,
    project_id: UUID,
    body: ConnectionTestRequest,
    current_user: CurrentUser = Depends(forbid_embed_user),
) -> dict:
    await enforce_demo_source_locked(current_user.tenant_id)
    bearer = _extract_bearer(request)
    connector = body.connection_type.lower()
    return await _run_connection_test(
        connector, body.credentials, body.config or {},
        bearer=bearer, project_id=project_id,
    )


@router.post(
    "/{connection_id}/test_edit",
    status_code=status.HTTP_200_OK,
    dependencies=[require_role("admin")],
)
async def test_connection_merged(
    request: Request,
    project_id: UUID,
    connection_id: UUID,
    body: ConnectionUpdate,
    current_user: CurrentUser = Depends(forbid_embed_user),
) -> dict:
    """Test the stored connection with the edit dialog's partial overrides
    merged in. Empty/missing fields fall back to stored values -- lets the
    user test edits without re-typing the password.

    Bug-7176: when ``body.connection_type`` is provided and differs from
    the stored type, the test must use the *new* connector (matching
    ``update_connection``'s type-change semantics) and replace credentials
    rather than merging, so the tester exercises the same state that save
    would persist.
    """
    await enforce_demo_source_locked(current_user.tenant_id)
    bearer = _extract_bearer(request)
    async for db in get_tenant_db(current_user.tenant_id):
        c = await load_scoped_record(
            db, ProjectConnection, connection_id, project_id=project_id
        )
        if c is None:
            raise HTTPException(status_code=404, detail="Connection not found")
        data = body.model_dump(exclude_unset=True)
        # Bug-7176: determine effective connector type.
        type_changing = (
            "connection_type" in data
            and data["connection_type"] is not None
            and data["connection_type"] != c.connection_type
        )
        effective_connector = (
            data["connection_type"].lower()
            if type_changing
            else c.connection_type.lower()
        )
        # Bug-7176: on type change, do not merge old credentials.
        stored_creds = _stored_credentials(c, type_changing=type_changing)
        existing_creds = {} if type_changing else stored_creds
        creds = _drop_unused_auth_secrets(
            effective_connector,
            _merge_credentials(existing_creds, data.get("credentials") or {}),
        )
        config = (data.get("config") or {}) if "config" in data else (c.config or {})
        if "config" in data:
            config = _cost_cap_config(effective_connector, config)
        removing_key = any(
            (body.credentials or {}).get(field) in (CREDENTIAL_CLEAR_SENTINEL, CREDENTIAL_EMPTY_SENTINEL)
            for field in ("service_account_json", "private_key")
        )
        if creds and (not removing_key or creds.get("service_account_json") or creds.get("private_key")):
            _require_service_account_key(effective_connector, creds)
        return await _run_connection_test(
            effective_connector, creds, config or {},
            bearer=bearer, project_id=project_id,
        )


@router.get(
    "/{connection_id}/tables",
    status_code=status.HTTP_200_OK,
    dependencies=[require_role("modeler")],
)
async def discover_tables(
    request: Request,
    project_id: UUID,
    connection_id: UUID,
    schema_filter: str | None = None,
    table_filter: str | None = None,
    current_user: CurrentUser = Depends(forbid_embed_user),
) -> dict:
    """
    Introspect the remote database and return available tables.

    Returns ``{"tables": [{"schema", "table", "type"}], "truncated": bool}``.
    Truncation is a flag, never a fake selectable table (F-014-05).
    Optional schema_filter and exact table_filter apply before the listing limit.

    Bug-6213: routed through the query-router's connection-introspect endpoint
    so all source-database access is centralised (gateway-only-data-access
    invariant).
    """
    bearer = _extract_bearer(request)

    async for db in get_tenant_db(current_user.tenant_id):
        c = await load_scoped_record(
            db, ProjectConnection, connection_id, project_id=project_id
        )
        if c is None:
            raise HTTPException(status_code=404, detail="Connection not found")
        raw = await _connection_introspect_via_router(
            "discover-tables",
            {
                "connection_id": str(connection_id),
                "project_id": str(project_id),
                "schema_filter": schema_filter,
                "table_filter": table_filter,
            },
            bearer,
        )
        from shared.source_introspection import normalize_discover_payload
        return normalize_discover_payload(raw)
    return {"tables": [], "truncated": False}


@router.get(
    "/{connection_id}/columns",
    status_code=status.HTTP_200_OK,
    dependencies=[require_role("modeler")],
)
async def discover_columns(
    request: Request,
    project_id: UUID,
    connection_id: UUID,
    schema: str,
    table: str,
    current_user: CurrentUser = Depends(forbid_embed_user),
) -> list[dict]:
    """
    Return column names and data types for a single table.

    Query params: ``schema`` and ``table`` (both required).
    Returns: [{"column_name": "...", "data_type": "...", "is_nullable": true/false}]

    Bug-6213: routed through the query-router's connection-introspect endpoint
    so all source-database access is centralised (gateway-only-data-access
    invariant).
    """
    bearer = _extract_bearer(request)

    async for db in get_tenant_db(current_user.tenant_id):
        c = await load_scoped_record(
            db, ProjectConnection, connection_id, project_id=project_id
        )
        if c is None:
            raise HTTPException(status_code=404, detail="Connection not found")
        return await _connection_introspect_via_router(
            "discover-columns",
            {
                "connection_id": str(connection_id),
                "project_id": str(project_id),
                "schema": schema,
                "table": table,
            },
            bearer,
        )
    return []


# ---------------------------------------------------------------------------
# Profile tables — classify as fact/dimension and suggest measures/dims
# Uses: declared data types, declared keys, and actual cardinality from the DB
# ---------------------------------------------------------------------------

# F-014-02: classify on canonical type *family*, not connector-native spelling.
# PostgreSQL says ``integer``/``timestamp without time zone``, BigQuery says
# ``int64``/``datetime``, Snowflake ``number``/``timestamp_ntz``, SQL Server
# ``nvarchar``/``bit``, Spark ``double``/``string``. A literal-spelling set only
# recognised the PostgreSQL names, so measures and time dimensions were silently
# lost on the other four connectors. ``shared.type_family.type_family`` maps every
# spelling to ``numeric``/``datetime``/``boolean``/``text``/``other``.
from shared.type_family import (
    BOOLEAN as _FAM_BOOLEAN,
    DATETIME as _FAM_DATETIME,
    NUMERIC as _FAM_NUMERIC,
    TEXT as _FAM_TEXT,
    type_family,
)
from shared.semantic.table_analyzer import is_fact_detail_field
from shared.db.transaction_release import release_task_sessions

# Bug-10643 (owner rule 2026-10-01: "we do not use lexical or column name to
# decide what it is"): profiling no longer reads table or column NAMES. A key
# column is one the source declares as PRIMARY KEY or FOREIGN KEY (stamped by
# ``shared.source_introspection.profile_table``); everything else comes from
# the declared data type, row count and cardinality. Every suggestion is shown
# in the Sources panel review step, where the modeller confirms or changes the
# table type, each column's role and each measure's aggregation.


def _is_declared_key(col: dict) -> bool:
    """True when the source declares *col* as a primary or foreign key."""
    return bool(col.get("is_primary_key")) or bool(col.get("is_foreign_key"))


def _classify_table(
    table_name: str,
    columns: list[dict],
    row_count: int | None,
) -> str:
    """
    Classify a table as 'fact', 'dim_aggregate', or 'dim_detail'.

    - **fact**: transactional/event data with measures.
    - **dim_aggregate**: low/moderate cardinality dimension safe for GROUP BY,
      charts, dashboards, and KPI slicing.
    - **dim_detail**: very high row count *and* very high cardinality dimension,
      mainly for lookup, filtering, drill-through, and detailed analysis — not
      suitable for standard dashboard aggregation.

    Signals used (Bug-10643: never the table or column name):
    1. Row count / cardinality (high row count -> likely fact)
    2. Column composition: numeric ratio, declared foreign-key density,
       date presence
    3. Column cardinality ratios (high-cardinality numerics -> measures)

    ``table_name`` is kept in the signature for callers and logging only.
    """
    # Score components are tracked separately so that a fact verdict driven
    # *only* by raw row count (with no compositional fact evidence) can be
    # re-examined for the dim_detail case — see F-014-09.
    row_count_score = 0.0
    composition_score = 0.0

    # --- Signal 2: Row count ---
    # Tables with > 1000 rows are expected to be fact tables
    # Dimension tables are typically small (< 1000 rows)
    if row_count is not None:
        if row_count > 100_000:
            row_count_score += 3.0
        elif row_count > 10_000:
            row_count_score += 2.5
        elif row_count > 1_000:
            row_count_score += 2.0
        elif row_count < 100:
            row_count_score -= 2.0
        elif row_count <= 1_000:
            row_count_score -= 1.0

    # --- Signal 3: Column composition ---
    total = max(len(columns), 1)
    numeric_cols = [c for c in columns if type_family(c["data_type"]) == _FAM_NUMERIC]
    date_cols = [c for c in columns if type_family(c["data_type"]) == _FAM_DATETIME]
    fk_cols = [c for c in columns if c.get("is_foreign_key")]

    # High ratio of numeric columns -> fact
    numeric_ratio = len(numeric_cols) / total
    if numeric_ratio >= 0.3:
        composition_score += 1.5
    elif numeric_ratio <= 0.1:
        composition_score -= 0.5

    # Presence of timestamp/date columns -> fact (events have timestamps)
    if len(date_cols) >= 2:
        composition_score += 1.0
    elif len(date_cols) == 0:
        composition_score -= 0.5

    # Many declared FK columns -> fact (joins to dimensions)
    fk_ratio = len(fk_cols) / total
    if fk_ratio >= 0.2:
        composition_score += 1.0

    # Few columns overall -> dimension (lookup tables are narrow)
    if total <= 5:
        composition_score -= 1.0
    elif total >= 20:
        composition_score += 0.5

    # --- Signal 4: Column cardinality ---
    # Non-FK numeric columns with high cardinality -> continuous measures -> fact
    for c in columns:
        card = c.get("approx_distinct")
        if card is None or row_count is None:
            continue
        fam = type_family(c["data_type"])
        if fam == _FAM_NUMERIC and not _is_declared_key(c):
            card_ratio = card / max(row_count, 1)
            if card_ratio > 0.5:
                composition_score += 0.3
        elif fam == _FAM_TEXT:
            card_ratio = card / max(row_count, 1)
            if card_ratio < 0.01 and card < 100:
                composition_score -= 0.2

    score = row_count_score + composition_score

    if score > 0:
        # F-014-09: the dim_detail concept ("large lookup/reference tables
        # e.g. customer, product catalog") describes exactly the tables that
        # earn the large row-count bonus. A 50k-row all-text high-cardinality
        # ``customers`` table would score positive purely on row count and be
        # mislabelled fact. When the positive verdict is *not* backed by
        # composition evidence (net <= 0), re-check the dim_detail
        # cardinality condition before committing to fact.
        if composition_score <= 0:
            detail = _maybe_dim_detail(columns, row_count)
            if detail is not None:
                return detail
        return "fact"

    # --- Dimension sub-classification ---
    detail = _maybe_dim_detail(columns, row_count)
    return detail if detail is not None else "dim_aggregate"


def _maybe_dim_detail(columns: list[dict], row_count: int | None) -> str | None:
    """Return ``"dim_detail"`` for a large, high-cardinality dimension, else None.

    Detail dimensions: high row count AND most columns have high cardinality.
    These are large lookup/reference tables (e.g. customer, product catalog)
    not suitable for GROUP BY in dashboards.
    """
    if row_count is None or row_count <= 10_000:
        return None
    # Compute average cardinality ratio across non-key, non-date columns.
    card_ratios = []
    for c in columns:
        ad = c.get("approx_distinct")
        if ad is None:
            continue
        if _is_declared_key(c) or type_family(c["data_type"]) == _FAM_DATETIME:
            continue
        card_ratios.append(ad / max(row_count, 1))
    avg_card = sum(card_ratios) / max(len(card_ratios), 1) if card_ratios else 0
    # If the average cardinality ratio is high (most values are unique),
    # this is a detail dimension, not an aggregate dimension.
    if avg_card > 0.3:
        return "dim_detail"
    return None


def _suggest_role(
    col_name: str,
    data_type: str,
    table_class: str,
    approx_distinct: int | None,
    row_count: int | None,
    *,
    is_key: bool = False,
) -> str:
    """
    Suggest 'measure', 'dimension', 'time_dimension', or 'ignore' for a column,
    using the declared data type, the source's declared keys (``is_key``) and
    cardinality. Bug-10643: the column name is never read.

    Bug-9981: a high-cardinality text/identifier detail field of a fact table is
    returned as 'ignore' (kept as a column, not proposed as a dimension). The
    rule is owned by ``shared.semantic.table_analyzer.is_fact_detail_field``.
    """
    fam = type_family(data_type)
    fact_detail = is_fact_detail_field(table_class, approx_distinct, row_count)

    # Date/timestamp → always time dimension
    if fam == _FAM_DATETIME:
        return "time_dimension"

    # Boolean → always dimension (flag)
    if fam == _FAM_BOOLEAN:
        return "dimension"

    # Declared PK / FK columns → always dimension regardless of type
    if is_key:
        return "ignore" if fact_detail else "dimension"

    # Numeric columns: use table class + cardinality to decide
    if fam == _FAM_NUMERIC:
        # In a fact table, use cardinality to decide
        if table_class == "fact":
            if approx_distinct is not None and row_count is not None and row_count > 0:
                card_ratio = approx_distinct / row_count
                # Low cardinality numeric (few distinct values) → likely a
                # categorical code or flag, not a measure
                if card_ratio < 0.01 and approx_distinct <= 50:
                    return "dimension"
            # Default: numeric in a fact table → measure
            return "measure"
        # Cardinality cannot turn a dimension attribute into a measure.
        return "dimension"

    # Text columns: use cardinality
    if fam == _FAM_TEXT:
        return "ignore" if fact_detail else "dimension"

    # Fallback (other / unknown families → dimension is the safe default)
    return "dimension"


def _suggest_agg(col_name: str, data_type: str) -> str:
    """Default aggregation for a proposed measure: always ``sum``.

    Bug-10643: the aggregation used to be guessed from name substrings
    (``rate``, ``score``, ``index``...), so ``corporate_revenue`` became an
    AVERAGE and every total built on it was wrong. Neither the data type nor
    the source catalogue declares how a column aggregates, so profiling
    proposes the neutral product default and the modeller confirms or changes
    it per measure in the Sources panel review step.
    """
    return "sum"


def _apply_role_suggestions(
    columns: list[dict], classification: str, row_count: int | None,
) -> None:
    """Mutate *columns* in-place: add suggested_role, suggested_agg, cardinality_ratio."""
    for col in columns:
        role = _suggest_role(
            col["column_name"],
            col["data_type"],
            classification,
            col.get("approx_distinct"),
            row_count,
            is_key=_is_declared_key(col),
        )
        col["suggested_role"] = role
        col["suggested_agg"] = (
            _suggest_agg(col["column_name"], col["data_type"])
            if role == "measure"
            else None
        )
        ad = col.get("approx_distinct")
        col["cardinality_ratio"] = (
            round(ad / max(row_count, 1), 4)
            if ad is not None and row_count is not None
            else None
        )


@router.post(
    "/{connection_id}/profile",
    status_code=status.HTTP_200_OK,
    # F-014-01: profiling runs a cardinality probe against the
    # customer's source database — gate at modeler, matching discover_tables
    # and discover_columns.
    dependencies=[require_role("modeler")],
)
async def profile_tables(
    request: Request,
    project_id: UUID,
    connection_id: UUID,
    body: ProfileTablesRequest,
    current_user: CurrentUser = Depends(forbid_embed_user),
) -> list[dict]:
    """
    Profile a list of tables: classify each as fact/dimension and suggest
    column roles (measure, dimension, time_dimension).

    Uses declared data types, declared primary/foreign keys and actual
    cardinality from the DB; never table or column names (Bug-10643).

    Body: {"tables": [{"schema": "...", "table": "..."}]}
    Returns: [{schema, table, classification, row_count (int or null), columns: [{column_name,
               data_type, is_nullable, approx_distinct, cardinality_ratio, cardinality_skip_reason (optional),
               suggested_role, suggested_agg}]}]

    Bug-6213: raw column/row-count data is fetched via the query-router's
    connection-introspect endpoint (gateway-only-data-access invariant).
    Classification and role suggestions are applied locally — they are
    business logic, not source-database access.
    """
    bearer = _extract_bearer(request)

    # F-014-14: ``body`` is now a typed ``ProfileTablesRequest``. A malformed
    # entry (missing ``table``) is rejected by FastAPI with a 422 before this
    # handler runs, rather than surfacing a bare ``KeyError`` as a misleading
    # 502.
    requested = body.tables
    if not requested:
        return []
    enforce_profile_batch_limit(len(requested))

    async for db in get_tenant_db(current_user.tenant_id):
        c = await load_scoped_record(
            db, ProjectConnection, connection_id, project_id=project_id
        )
        if c is None:
            raise HTTPException(status_code=404, detail="Connection not found")

        # Fetch raw profile data from the query-router.
        raw_profiles = await _connection_introspect_via_router(
            "profile",
            {
                "connection_id": str(connection_id),
                "project_id": str(project_id),
                "tables": [
                    {"schema": tbl.schema_ or "public", "table": tbl.table}
                    for tbl in requested
                ],
            },
            bearer,
            timeout_s=120.0,
        )

        return classify_profiles(raw_profiles)

    return []


def classify_profiles(raw_profiles: list[dict]) -> list[dict]:
    """Apply classification / role suggestion (business logic) to raw router profiles."""
    from shared.semantic.kpi_formatter import value_str_if_needed
    from shared.source_introspection import _to_int_or_none
    results: list[dict] = []
    for entry in raw_profiles:
        table_name = entry["table"]
        columns = entry["columns"]
        row_count = _to_int_or_none(entry.get("row_count"))
        classification = _classify_table(table_name, columns, row_count)
        _apply_role_suggestions(columns, classification, row_count)
        cardinality_available = bool(columns) and all(
            col.get("approx_distinct") is not None for col in columns
        )
        # Bug-11514: a JSON number above 2**53 loses digits in the browser;
        # the exact count travels beside it as a decimal string.
        for col in columns:
            col["approx_distinct_str"] = value_str_if_needed(col.get("approx_distinct"))
        result = {
            "schema": entry["schema"],
            "table": table_name,
            "classification": classification,
            "row_count": row_count,
            "row_count_str": value_str_if_needed(row_count),
            "cardinality_available": cardinality_available,
            "columns": columns,
        }
        if "model_table_id" in entry:
            result["model_table_id"] = entry["model_table_id"]
        results.append(result)
    return results
