"""Per-user scratchpad measures — ephemeral calculated expressions."""
from __future__ import annotations

import logging
from typing import Annotated
from uuid import UUID

import httpx
import sqlglot
from sqlglot import exp
from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field, StringConstraints, field_validator
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from shared.auth.project_access import load_scoped_record
from shared.artifact_build_binding import ArtifactBuildBinding, binding_from_model, current_binding
from shared.config.settings import get_settings
from shared.connector_qualify import quote_identifier
from shared.db.models import ScratchpadMeasure
from shared.db.session import get_tenant_db
from shared.db.transaction_release import release_task_sessions
from shared.schemas.domains.dimensions_measures import normalize_measure_name
from shared.semantic.expression_functions import parse_scalar_expression
from shared.sqlglot_compat import UnsupportedByteLiteralError, refuse_authored_byte_literals
from src.auth.middleware import CurrentUser, forbid_embed_user, require_human_user
from src.auth.rbac import require_role
from src.api._field_surface import requested_query_scope
from src.api._scope import ensure_model_in_project
from src.api._validator_unavailable import router_refusal_text, validator_unavailable

_settings = get_settings()
_logger = logging.getLogger(__name__)

# The supported scratchpad data types. The UI offers exactly these; an unknown
# value would render a raw i18n key (``scratchpad.dataType.<value>``) in the
# panel, so the set is validated server-side as well (F-029-14).
SCRATCHPAD_DATA_TYPES = {"numeric", "string", "boolean", "date", "timestamp", "integer"}


def _validator_unavailable(reason: object) -> HTTPException:
    """Bug-8162: the 503 meaning "unknown — retry", not "your expression is wrong"."""
    return validator_unavailable("scratchpad measure", reason)


_QUERY_NODES = (exp.Select, exp.Subquery, exp.Union, exp.Intersect, exp.Except)


def _validate_expression(expr: str) -> None:
    """Validate that expression is a single scalar SQL expression via the shared owner."""
    if not expr or not expr.strip():
        raise HTTPException(status_code=400, detail="Expression cannot be empty")
    try:
        tokens = sqlglot.Dialect.get_or_raise("postgres").tokenize(expr)
    except sqlglot.errors.TokenError as exc:
        try:
            refuse_authored_byte_literals(unparsed_sql=expr)
        except UnsupportedByteLiteralError as byte_exc:
            raise HTTPException(status_code=400, detail=str(byte_exc)) from exc
        raise HTTPException(status_code=400, detail=f"Invalid expression: {exc}") from exc
    if not tokens:
        raise HTTPException(status_code=400, detail="Expression cannot be empty")
    if any(token.comments for token in tokens):
        raise HTTPException(
            status_code=400,
            detail="Expression must be a scalar expression; SQL comments are not allowed",
        )
    try:
        inner = parse_scalar_expression(expr, nothing_else=True)
    except UnsupportedByteLiteralError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(
            status_code=400,
            detail=f"Expression must be a single scalar expression: {exc}",
        ) from exc
    for node in inner.walk():
        if isinstance(node, _QUERY_NODES):
            raise HTTPException(
                status_code=400,
                detail="Expression must be a scalar expression; subqueries and "
                "set operations (UNION/INTERSECT/EXCEPT) are not allowed",
            )

def scratchpad_binding_sql(model_slug: str, expression: str) -> str:
    return f"SELECT ({expression}) AS _v FROM {quote_identifier('postgresql', model_slug)}"


async def _validate_expression_against_model(
    model_id: UUID,
    model_slug: str,
    expression: str,
    bearer: str | None,
    *,
    timeout_s: float = 30.0,
    persona_id: str | None = None,
    query_scope: dict | None = None,
) -> None:
    """Bug-7279: validate the scratchpad expression BINDS against the model.

    ``_validate_expression`` only proves the string is a single scalar SQL
    expression — it does not prove the columns/measures it references actually
    exist in the model. A structurally-valid-but-unbindable expression (a typo,
    a dropped column, an unknown function) used to be persisted silently and
    then, at render time, the pivot builder emitted ``NULL AS <alias>`` with the
    error buried in a SQL comment (Bug-7279 / frontend ``sql.ts``). The user saw
    a column of NULLs, never an error.

    Root cause: nothing rejected the expression at authoring time. This probes
    the query-router ``/validate`` with the SAME grouped-query shape the panel
    renders (``SELECT (<expr>) AS _v FROM "<slug>"``) so a rejected expression
    fails LOUD with a 400 here and is never persisted — it can therefore never
    render as a silent all-NULL column. Mirrors the pocket create/update
    validation contract (pockets.py ``_validate_via_router``).

    Bug-8162: fails CLOSED on router UNAVAILABILITY — a network error OR a 5xx
    from the router/proxy. This REVERSES the previous contract, which failed
    open on the reasoning that a create/update must not be blocked by a
    transient outage (a router deploy). That trade was decided the other way on
    2026-08-11 (``work/archive/2026-09-17-plan-cleanup/porting-remediation-lane-plan.md`` D-7) because it is not
    symmetric:

    * Failing open costs CORRECTNESS, silently and permanently. The unvalidated
      expression is persisted, the outage passes, nobody revisits it, and it
      renders as an all-NULL column — a wrong answer presented as a real one.
      That is the exact defect this validation exists to prevent, so failing
      open defeats the control at the one moment it is needed.
    * Failing closed costs AVAILABILITY, briefly and visibly. A modeller cannot
      save a scratchpad measure while the router is down; they see an error and
      retry. Authoring is not a serving path — no end user is blocked and no
      query fails.

    During a router outage this endpoint now REFUSES rather than admits. That
    is the intended behaviour, not a regression — do not "fix" it back.

    Refusing is not the same as blaming, so the two outcomes carry different
    statuses (the visibility condition of D-7):

    * a real verdict — a 4xx client-level rejection, or a 200 with ``ok=false``
      — is a **400**: your expression is wrong.
    * unavailability is a **503**: we could not reach the validator, the
      measure was NOT saved, and the expression has NOT been rejected. 503 is
      the standard "temporarily unable, retry" signal; a 400 here would assert
      the caller's input was faulty and tell a modeller their CORRECT
      expression is wrong.
    """
    probe_sql = scratchpad_binding_sql(model_slug, expression)
    url = f"{_settings.QUERY_ROUTER_URL}/api/v1/validate"
    # Bug-13236: the router waits on the source; end this task's read-only
    # metadata transactions first so they hold no locks meanwhile.
    await release_task_sessions()
    headers = {"Authorization": f"Bearer {bearer}"} if bearer else {}
    payload = {
        "model_id": str(model_id),
        "raw_query": probe_sql,
        "protocol": "jdbc",
        "dialect": "postgres",
    }
    payload.update({k: v for k, v in (query_scope or {}).items() if not k.startswith("_") and v})
    if persona_id:
        payload["persona_id"] = persona_id
    try:
        async with httpx.AsyncClient(timeout=timeout_s) as client:
            resp = await client.post(url, json=payload, headers=headers)
    except httpx.HTTPError as exc:
        # Bug-8162: router unreachable — the expression is UNKNOWN, not wrong.
        # Refuse the write (an unvalidated expression must never persist) and
        # say so with 503, never a 400.
        _logger.warning(
            "scratchpad expression model-validation refused (router "
            "unreachable) for model=%s: %s",
            model_id, exc,
        )
        raise _validator_unavailable(f"{type(exc).__name__}: {exc}") from exc

    if resp.status_code >= 500:
        # Bug-8162: a router/proxy 5xx is unavailability, not a verdict. Same
        # refusal, same 503 — never blame the user's expression for the router
        # being down.
        _logger.warning(
            "scratchpad expression model-validation refused (router HTTP %s) "
            "for model=%s",
            resp.status_code, model_id,
        )
        raise _validator_unavailable(f"router returned HTTP {resp.status_code}")

    if resp.status_code >= 400:
        # A 4xx from /validate is a client-level rejection of the probe query
        # (the expression did not validate against the model).
        detail = router_refusal_text(resp)
        raise HTTPException(
            status_code=400,
            detail=f"Expression is not valid for this model: {detail}",
        )
    if not resp.is_success:
        raise _validator_unavailable(f"router returned HTTP {resp.status_code}")
    try:
        result = resp.json()
    except ValueError as exc:
        raise _validator_unavailable("router did not return a readable binding verdict") from exc
    if isinstance(result, dict) and result.get("ok") is False:
        errors = result.get("errors") or []
        msg = "; ".join(map(str, errors)) if isinstance(errors, list) and errors else "expression rejected"
        raise HTTPException(
            status_code=400,
            detail=f"Expression is not valid for this model: {msg}",
        )

    if not isinstance(result, dict) or result.get("ok") is not True:
        raise _validator_unavailable("router did not return a current binding verdict")


router = APIRouter(
    prefix="/projects/{project_id}/models/{model_id}/scratchpad-measures",
    tags=["scratchpad-measures"],
)


def _validate_data_type(v: str) -> str:
    if v not in SCRATCHPAD_DATA_TYPES:
        raise ValueError(
            f"data_type must be one of {sorted(SCRATCHPAD_DATA_TYPES)}"
        )
    return v


ScratchpadFormat = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=255)]


class ScratchpadCreate(BaseModel):
    name: str
    display_name: str | None = Field(default=None, max_length=255)
    expression: str
    data_type: str = "numeric"
    format: ScratchpadFormat | None = None

    @field_validator("name")
    @classmethod
    def _check_name(cls, value: str) -> str:
        return normalize_measure_name(value)

    @field_validator("data_type")
    @classmethod
    def _check_data_type(cls, v: str) -> str:
        return _validate_data_type(v)


class ScratchpadUpdate(BaseModel):
    name: str | None = None
    display_name: str | None = Field(default=None, max_length=255)
    expression: str | None = None
    data_type: str | None = None
    format: ScratchpadFormat | None = None

    @field_validator("name")
    @classmethod
    def _check_name(cls, value: str | None) -> str:
        return normalize_measure_name(value)

    @field_validator("data_type")
    @classmethod
    def _check_data_type(cls, v: str | None) -> str | None:
        if v is not None:
            return _validate_data_type(v)
        return v


class ScratchpadResponse(BaseModel):
    id: UUID
    model_id: UUID
    name: str
    display_name: str | None
    expression: str
    data_type: str
    format: str | None
    created_by: str
    created_at: str
    updated_at: str


def _to_response(row: ScratchpadMeasure) -> ScratchpadResponse:
    return ScratchpadResponse(
        id=row.id,
        model_id=row.model_id,
        name=row.name,
        display_name=row.display_name,
        expression=row.expression,
        data_type=row.data_type,
        format=row.format,
        created_by=row.created_by,
        created_at=row.created_at.isoformat(),
        updated_at=row.updated_at.isoformat(),
    )


def _name_conflict(name: str) -> HTTPException:
    return HTTPException(
        status_code=409,
        detail=f"Scratchpad measure '{name}' already exists on this model",
    )


async def _commit_with_name_conflict(db, name: str) -> None:
    """Map the uniqueness race after the optimistic pre-check to HTTP 409."""
    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        raise _name_conflict(name)


async def _lock_validated_deployment(db, model_id: UUID, validated: ArtifactBuildBinding) -> None:
    # Publication writes the pointer before inspecting scratchpads. The share
    # lock orders this write with that inventory without locking draft edits.
    if await current_binding(db, model_id, share_lock=True) != validated:
        raise HTTPException(
            status_code=409,
            detail="The model was published while validating your scratchpad measure. Retry the edit.",
        )


@router.get("", response_model=list[ScratchpadResponse], dependencies=[require_role("viewer")])
async def list_scratchpad_measures(
    project_id: UUID,
    model_id: UUID,
    current_user: CurrentUser = Depends(require_human_user),
) -> list[ScratchpadResponse]:
    async for db in get_tenant_db(current_user.tenant_id):
        await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        user_id = current_user.email or current_user.user_id
        rows = (await db.execute(
            select(ScratchpadMeasure)
            .where(
                ScratchpadMeasure.model_id == model_id,
                ScratchpadMeasure.created_by == user_id,
            )
            .order_by(ScratchpadMeasure.name)
        )).scalars().all()
        return [_to_response(r) for r in rows]
    raise HTTPException(status_code=500, detail="DB session exhausted")


@router.post("", response_model=ScratchpadResponse, status_code=201, dependencies=[require_role("viewer")])
async def create_scratchpad_measure(
    project_id: UUID,
    model_id: UUID,
    body: ScratchpadCreate,
    current_user: CurrentUser = Depends(forbid_embed_user),
    persona_id: Annotated[UUID | None, Query()] = None,
    query_scope: Annotated[dict | None, Depends(requested_query_scope)] = None,
) -> ScratchpadResponse:
    scope_args = {"persona_id": str(persona_id) if persona_id else None, "query_scope": query_scope} if (persona_id or query_scope) else {}
    _validate_expression(body.expression)
    async for db in get_tenant_db(current_user.tenant_id):
        model = await ensure_model_in_project(
            db, project_id=project_id, model_id=model_id
        )
        validated = binding_from_model(model)
        # Bug-7279: reject an expression that does not bind against the model
        # BEFORE persisting, so it can never later render as a silent all-NULL
        # column in the pivot panel.
        await _validate_expression_against_model(
            model_id,
            (getattr(model, "slug", "") or ""),
            body.expression,
            current_user.raw_token,
            **scope_args,
        )
        await _lock_validated_deployment(db, model_id, validated)
        user_id = current_user.email or current_user.user_id
        # Pre-check the (model_id, created_by, name) uniqueness constraint and
        # return a clean 409 instead of letting the DB IntegrityError escape as
        # a 500 (F-029-07), mirroring parameters.py.
        existing = await db.execute(
            select(ScratchpadMeasure).where(
                ScratchpadMeasure.model_id == model_id,
                ScratchpadMeasure.created_by == user_id,
                ScratchpadMeasure.name == body.name,
            )
        )
        if existing.scalar_one_or_none():
            raise _name_conflict(body.name)
        row = ScratchpadMeasure(
            model_id=model_id,
            name=body.name,
            display_name=body.display_name,
            expression=body.expression,
            data_type=body.data_type,
            format=body.format,
            created_by=user_id,
        )
        db.add(row)
        await _commit_with_name_conflict(db, body.name)
        await db.refresh(row)
        return _to_response(row)
    raise HTTPException(status_code=500, detail="DB session exhausted")


@router.patch("/{measure_id}", response_model=ScratchpadResponse, dependencies=[require_role("viewer")])
async def update_scratchpad_measure(
    project_id: UUID,
    model_id: UUID,
    measure_id: UUID,
    body: ScratchpadUpdate,
    current_user: CurrentUser = Depends(forbid_embed_user),
    persona_id: Annotated[UUID | None, Query()] = None,
    query_scope: Annotated[dict | None, Depends(requested_query_scope)] = None,
) -> ScratchpadResponse:
    # Distinguish "field absent" from "field set to null": only fields the
    # caller actually supplied are applied, so an explicit null clears an
    # optional column (display_name / format) rather than being silently
    # skipped (F-029-11).
    scope_args = {"persona_id": str(persona_id) if persona_id else None, "query_scope": query_scope} if (persona_id or query_scope) else {}
    supplied = body.model_dump(exclude_unset=True)
    async for db in get_tenant_db(current_user.tenant_id):
        model = await ensure_model_in_project(
            db, project_id=project_id, model_id=model_id
        )
        validated = binding_from_model(model)
        row = await load_scoped_record(db, ScratchpadMeasure, measure_id, model_id=model_id)
        if not row:
            raise HTTPException(status_code=404, detail="Scratchpad measure not found")
        user_id = current_user.email or current_user.user_id
        if row.created_by != user_id:
            raise HTTPException(status_code=403, detail="Not your scratchpad measure")
        expression = supplied.get("expression")
        if expression is not None or scope_args:
            expression = expression if expression is not None else row.expression
            _validate_expression(expression)
            await _validate_expression_against_model(
                model_id, (getattr(model, "slug", "") or ""), expression,
                current_user.raw_token, **scope_args,
            )
        await _lock_validated_deployment(db, model_id, validated)
        current = await load_scoped_record(db, ScratchpadMeasure, measure_id, populate_existing=True, with_for_update=True, model_id=model_id)
        if current is None:
            raise HTTPException(status_code=404, detail="Scratchpad measure not found")
        if current.created_by != user_id:
            raise HTTPException(status_code=403, detail="Not your scratchpad measure")
        if scope_args and supplied.get("expression") is None and current.expression != expression:
            raise HTTPException(status_code=409, detail="The scratchpad expression changed. Retry the edit.")
        row = current
        if "name" in supplied and supplied["name"] is not None:
            new_name = supplied["name"]
            if new_name != row.name:
                existing = await db.execute(
                    select(ScratchpadMeasure).where(
                        ScratchpadMeasure.model_id == model_id,
                        ScratchpadMeasure.created_by == user_id,
                        ScratchpadMeasure.name == new_name,
                        ScratchpadMeasure.id != measure_id,
                    )
                )
                if existing.scalar_one_or_none():
                    raise _name_conflict(new_name)
                row.name = new_name
        if "display_name" in supplied:
            row.display_name = supplied["display_name"]
        if "expression" in supplied and supplied["expression"] is not None:
            row.expression = supplied["expression"]
        if "data_type" in supplied and supplied["data_type"] is not None:
            row.data_type = supplied["data_type"]
        if "format" in supplied:
            row.format = supplied["format"]
        await _commit_with_name_conflict(db, row.name)
        await db.refresh(row)
        return _to_response(row)
    raise HTTPException(status_code=500, detail="DB session exhausted")


@router.delete("/{measure_id}", status_code=204, dependencies=[require_role("viewer")])
async def delete_scratchpad_measure(
    project_id: UUID,
    model_id: UUID,
    measure_id: UUID,
    current_user: CurrentUser = Depends(forbid_embed_user),
) -> None:
    async for db in get_tenant_db(current_user.tenant_id):
        await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        await current_binding(db, model_id, share_lock=True)
        row = await load_scoped_record(db, ScratchpadMeasure, measure_id, with_for_update=True, model_id=model_id)
        if not row:
            raise HTTPException(status_code=404, detail="Scratchpad measure not found")
        user_id = current_user.email or current_user.user_id
        if row.created_by != user_id:
            raise HTTPException(status_code=403, detail="Not your scratchpad measure")
        await db.delete(row)
        await db.commit()
        return
    raise HTTPException(status_code=500, detail="DB session exhausted")
