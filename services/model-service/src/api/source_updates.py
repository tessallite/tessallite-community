"""Tenant-admin credential management and dedicated source-update intake."""
from __future__ import annotations

import hashlib
import logging
import re
import secrets
from datetime import datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Path, Request, Response
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationError, field_validator
from sqlalchemy import func, select
from sqlalchemy.exc import SQLAlchemyError

from shared.audit.logger import audit_required
from shared.auth.middleware import is_human_tenant_admin
from shared.db.models import SourceUpdateToken
from shared.db.session import TenantDisabledError, get_tenant_db, require_active_tenant
from shared.source_updates import InvalidSourceUpdateTable, record_source_update
from src.auth.middleware import CurrentUser, require_human_user

logger = logging.getLogger(__name__)
router = APIRouter(tags=["source-updates"])
bearer = HTTPBearer(auto_error=False, scheme_name="SourceUpdateToken")
MAX_EVENT_BYTES = 256 * 1024
TOKEN_PATTERN = re.compile(r"tsu_[A-Za-z0-9_-]{43}")
TenantSlug = Annotated[str, Path(pattern=r"^[a-z0-9_-]+$", max_length=64)]
TableName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=512)]


class TokenCreate(BaseModel):
    label: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=255)]


class TokenInfo(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    label: str
    created_at: datetime
    revoked_at: datetime | None


class TokenCreated(TokenInfo):
    token: str


class SourceUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    connection_id: UUID
    tables: list[TableName] = Field(min_length=1, max_length=100)

    @field_validator("tables")
    @classmethod
    def whole_table_names(cls, tables: list[str]) -> list[str]:
        for table in tables:
            if any(
                char in "*;\r\n\0" for char in table
            ):
                raise ValueError("Provide the physical name of a whole table.")
        return list(dict.fromkeys(tables))


class SourceUpdateAccepted(BaseModel):
    models: int
    aggregates: int
    pockets: int
    named_queries: int


def _token_digest(token: str) -> str:
    return hashlib.sha256(token.encode("ascii")).hexdigest()


async def _read_event(request: Request) -> SourceUpdate:
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > MAX_EVENT_BYTES:
            raise HTTPException(413, "Source update request is too large")
        body.extend(chunk)
    try:
        return SourceUpdate.model_validate_json(body)
    except ValidationError:
        raise HTTPException(422, "Provide a connection ID and one to 100 whole source tables") from None


def _unauthorized() -> HTTPException:
    return HTTPException(401, "Invalid source update token", headers={"WWW-Authenticate": "Bearer"})


async def require_source_update_admin(user: Annotated[CurrentUser, Depends(require_human_user)]) -> CurrentUser:
    if not is_human_tenant_admin(user):
        raise HTTPException(403, "Tenant admin access required")
    return user


SourceUpdateAdmin = Annotated[CurrentUser, Depends(require_source_update_admin)]


@router.get("/source-update-tokens", response_model=list[TokenInfo])
async def list_tokens(admin: SourceUpdateAdmin) -> list[TokenInfo]:
    async for db in get_tenant_db(admin.tenant_id):
        rows = await db.scalars(select(SourceUpdateToken).order_by(SourceUpdateToken.created_at.desc()))
        return [TokenInfo.model_validate(row) for row in rows]


@router.post("/source-update-tokens", response_model=TokenCreated, status_code=201)
async def create_token(
    body: TokenCreate, response: Response, admin: SourceUpdateAdmin,
) -> TokenCreated:
    plaintext = "tsu_" + secrets.token_urlsafe(32)
    async for db in get_tenant_db(admin.tenant_id):
        token = SourceUpdateToken(token_hash=_token_digest(plaintext), label=body.label)
        db.add(token)
        await db.flush()
        await audit_required(
            db, action="source_update_token.issue", severity="warn",
            actor_email=admin.email, target_type="source_update_token",
            target_id=token.id, target_name=token.label,
        )
        result = TokenCreated(**TokenInfo.model_validate(token).model_dump(), token=plaintext)
        await db.commit()
        response.headers["Cache-Control"] = "no-store"
        return result


@router.delete("/source-update-tokens/{token_id}", status_code=204)
async def revoke_token(token_id: UUID, admin: SourceUpdateAdmin) -> None:
    async for db in get_tenant_db(admin.tenant_id):
        token = await db.scalar(
            select(SourceUpdateToken).where(SourceUpdateToken.id == token_id).with_for_update()
        )
        if token is None:
            raise HTTPException(404, "Source update token not found")
        if token.revoked_at is None:
            token.revoked_at = await db.scalar(select(func.clock_timestamp()))
            await audit_required(
                db, action="source_update_token.revoke", severity="warn",
                actor_email=admin.email, target_type="source_update_token",
                target_id=token.id, target_name=token.label,
            )
            await db.commit()
        return


@router.post(
    "/source-updates/{tenant_slug}", status_code=202, response_model=SourceUpdateAccepted,
    openapi_extra={"requestBody": {"required": True, "content": {
        "application/json": {"schema": SourceUpdate.model_json_schema()},
    }}},
)
async def send_source_update(
    tenant_slug: TenantSlug, request: Request,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)],
) -> SourceUpdateAccepted:
    plaintext = credentials.credentials if credentials else ""
    if not TOKEN_PATTERN.fullmatch(plaintext):
        raise _unauthorized()
    try:
        await require_active_tenant(tenant_slug)
    except TenantDisabledError:
        raise _unauthorized() from None

    body = None
    input_error = None
    try:
        body = await _read_event(request)
    except HTTPException as exc:
        input_error = exc

    async for db in get_tenant_db(tenant_slug):
        # A revocation orders before or after this entire event. The token is
        # never exchanged for a user, JWT, service principal or query session.
        token = await db.scalar(
            select(SourceUpdateToken).where(SourceUpdateToken.token_hash == _token_digest(plaintext))
            .with_for_update()
        )
        if token is None:
            raise _unauthorized()

        error = None
        detail = {}
        affected = None
        if token.revoked_at is not None:
            error = _unauthorized()
        elif body is None:
            error = input_error
        else:
            try:
                detail = {"connection_id": str(body.connection_id), "tables": body.tables}
                async with db.begin_nested():
                    affected = await record_source_update(db, body.connection_id, body.tables)
                if affected is None:
                    raise HTTPException(404, "Source connection not found")
                detail["affected"] = affected
            except HTTPException as exc:
                error = exc
            except InvalidSourceUpdateTable as exc:
                error = HTTPException(422, str(exc))
            except (SQLAlchemyError, ValueError):
                logger.exception("Could not record source update for tenant %s", tenant_slug)
                error = HTTPException(503, "Could not record the source update. Retry the event.")
        await audit_required(
            db, action="source_update_token.use", severity="warn",
            target_type="source_update_token", target_id=token.id, target_name=token.label,
            detail={**detail, "status": error.status_code if error else 202},
        )
        await db.commit()
        if error is not None:
            raise error
        return SourceUpdateAccepted(**{key: len(ids) for key, ids in affected.items()})
