"""Model parameter CRUD routes.

Named parameters on models resolved at query time.
Sources: model default, JDBC session variable, persona default filter.
Types: string, number, multi_value, date_range, boolean.

Role requirements:
  GET     -> viewer+
  POST    -> modeler+
  PUT     -> modeler+
  DELETE  -> modeler+
"""
from __future__ import annotations

from decimal import Decimal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, field_serializer, field_validator
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from shared.auth.project_access import load_scoped_record
from shared.db.models import ModelParameter, NamedQuery, NamedSet
from shared.db.session import get_tenant_db
from shared.named_object_names import reference_spellings
from shared.semantic.kpi_formatter import needs_string_serialization
from shared.semantic.parameter_values import (
    ParameterError, coerce_parameter_value, enforce_allowed_values,
)
from src.auth.middleware import CurrentUser, forbid_embed_user
from src.parameter_names import validate_parameter_name
from src.auth.rbac import require_role
from src.api._scope import ensure_model_in_project
from src.api._model_lock import acquire_model_definition_lock
from src.api._parameter_usage import assert_parameter_unused
from src.api.named_sets import _canonical_ns_identity
from src.deployed_metadata import DeployedMetadataInvalidError, deployed_family

router = APIRouter(
    prefix="/projects/{project_id}/models/{model_id}/parameters",
    tags=["parameters"],
)

VALID_TYPES = {"string", "number", "multi_value", "date_range", "boolean"}
ParameterValue = dict | str | int | float | bool | list | None


def _number_on_wire(value):
    # Preserve the decimal spelling used by the shared resolver. A browser
    # cannot replay an unsafe integer, and may serialize a float as an integer.
    if isinstance(value, float) or (
        type(value) is int and needs_string_serialization(value)
    ):
        return str(value)
    return value


class ParameterCreate(BaseModel):
    name: str
    display_name: str | None = None
    param_type: str
    default_value: ParameterValue = None
    allowed_values: list | None = None
    description: str | None = None

    @field_validator("param_type")
    @classmethod
    def validate_type(cls, v: str) -> str:
        return _validate_param_type(v)

    @field_validator("name")
    @classmethod
    def validate_name(cls, v: str) -> str:
        return validate_parameter_name(v)


def _validate_param_type(value: str) -> str:
    if value not in VALID_TYPES:
        raise ValueError(f"param_type must be one of {sorted(VALID_TYPES)}")
    return value


def _coerce_default_value(
    param_type: str, default_value: ParameterValue, *, name: str = "default_value",
) -> ParameterValue | Decimal:
    if default_value is None:
        return None
    expected_shapes = {
        "string": str,
        "date_range": dict,
        "multi_value": list,
    }
    shape = expected_shapes.get(param_type)
    if shape is not None and not isinstance(default_value, shape):
        raise HTTPException(
            status_code=422,
            detail=f"default_value must be a {shape.__name__} for a {param_type!r} parameter",
        )
    try:
        return coerce_parameter_value(param_type, default_value, name)
    except ParameterError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


def _validate_parameter_values(
    name: str, param_type: str, default_value: ParameterValue, allowed_values: list | None,
) -> ParameterValue:
    if allowed_values and param_type == "date_range":
        raise HTTPException(status_code=422, detail="allowed_values is not supported for date_range parameters")
    try:
        if param_type in {"number", "boolean"}:
            for entry in allowed_values or ():
                coerce_parameter_value(param_type, entry, name)
        value = _coerce_default_value(param_type, default_value, name=name)
        if value is not None:
            enforce_allowed_values(param_type, value, allowed_values, name)
    except ParameterError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    # JSON stores an exact decimal as text. Previously stored JSON numbers still
    # pass the same resolver and retain the value callers supplied.
    if isinstance(value, Decimal):
        return default_value if isinstance(default_value, float) else str(value)
    return value


async def _assert_parameter_name_available(
    db, model_id: UUID, name: str, *, exclude_id: UUID | None = None,
) -> None:
    canonical = _canonical_ns_identity(name)
    names = select(ModelParameter.id).where(
        ModelParameter.model_id == model_id,
        func.lower(func.ltrim(ModelParameter.name, "@")) == canonical,
    )
    if exclude_id is not None:
        names = names.where(ModelParameter.id != exclude_id)
    if (await db.execute(names.limit(1))).scalar_one_or_none() is not None:
        raise HTTPException(
            status_code=409, detail=f"Parameter '{name}' already exists on this model (ignoring letter case)",
        )

    for entity, label in ((NamedSet, "named list"), (NamedQuery, "Named Query")):
        row = (await db.execute(
            select(entity.id, entity.name).where(
                entity.model_id == model_id, func.lower(entity.name).in_(reference_spellings(name)),
            ).limit(1)
        )).first()
        if row is not None:
            _, existing_name = row
            raise HTTPException(
                status_code=409,
                detail=(
                    f"A {label} called '{existing_name}' already exists in this model. Parameters, "
                    "named lists and Named Queries share the @ namespace and must have "
                    "unique names (case-insensitive)."
                ),
            )


class ParameterUpdate(BaseModel):
    name: str | None = None
    display_name: str | None = None
    param_type: str | None = None
    default_value: ParameterValue = None
    allowed_values: list | None = None
    description: str | None = None

    @field_validator("param_type")
    @classmethod
    def validate_type(cls, v: str | None) -> str:
        if v is None:
            raise ValueError("param_type cannot be null")
        return _validate_param_type(v)

    @field_validator("name")
    @classmethod
    def validate_name(cls, v: str | None) -> str:
        if v is None:
            raise ValueError("Parameter name cannot be null")
        return validate_parameter_name(v)


class ParameterResponse(BaseModel):
    id: str
    model_id: str
    name: str
    display_name: str | None = None
    param_type: str
    default_value: ParameterValue = None
    allowed_values: list | None = None
    description: str | None = None
    created_at: str | None = None
    updated_at: str | None = None

    model_config = {"from_attributes": True}

    @field_serializer("default_value")
    def serialize_default(self, value):
        return _number_on_wire(value) if self.param_type == "number" else value

    @field_serializer("allowed_values")
    def serialize_allowed(self, values):
        if self.param_type == "number" and values is not None:
            return [_number_on_wire(value) for value in values]
        return values


def _to_response(p: ModelParameter) -> ParameterResponse:
    return ParameterResponse(
        id=str(p.id),
        model_id=str(p.model_id),
        name=p.name,
        display_name=p.display_name,
        param_type=p.param_type,
        default_value=p.default_value,
        allowed_values=p.allowed_values,
        description=p.description,
        created_at=p.created_at.isoformat() if p.created_at else None,
        updated_at=p.updated_at.isoformat() if p.updated_at else None,
    )


@router.get("", response_model=list[ParameterResponse], dependencies=[require_role("viewer")])
async def list_parameters(
    project_id: UUID,
    model_id: UUID,
    current_user: CurrentUser = Depends(forbid_embed_user),
    supplied_names: list[str] | None = Query(default=None),
    expected_deployed_version_id: UUID | None = Query(default=None),
) -> list[ParameterResponse]:
    async for db in get_tenant_db(current_user.tenant_id):
        model = await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        if expected_deployed_version_id is not None or (supplied_names and model.deployed_version_id):
            family = await deployed_family(
                db, model_id=model_id, family="model_parameters",
                expected_version_id=(
                    str(expected_deployed_version_id) if expected_deployed_version_id is not None else None
                ),
            )
            try:
                parameters = [
                    ParameterResponse.model_validate(row)
                    for row in family.snapshot.get("model_parameters") or ()
                ]
                if len(parameters) != len(family.rows) or any(
                    p.model_id != str(model.id) for p in parameters
                ):
                    raise ValueError("Invalid model parameter identities")
            except ValueError as exc:
                raise HTTPException(status_code=409, detail={
                    "code": DeployedMetadataInvalidError.error_code,
                    "message": "The deployed model has an invalid parameter definition.",
                }) from exc
            parameters.sort(key=lambda parameter: parameter.name)
        else:
            result = await db.execute(
                select(ModelParameter)
                .where(ModelParameter.model_id == model_id)
                .order_by(ModelParameter.name)
            )
            parameters = [_to_response(p) for p in result.scalars().all()]
        if supplied_names:
            declared = {str(p.name).lstrip("@").strip().lower() for p in parameters}
            supplied = {name.lstrip("@").strip().lower() for name in supplied_names}
            unknown = sorted(supplied - declared)
            if unknown:
                raise HTTPException(status_code=422, detail={
                    "error_type": "undeclared_model_parameter",
                    "message": "Unknown model parameter(s): " + ", ".join(unknown)
                    + ". Only parameters declared on the model may be supplied.",
                })
        return parameters


@router.post(
    "",
    response_model=ParameterResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[require_role("modeler")],
)
async def create_parameter(
    project_id: UUID,
    model_id: UUID,
    body: ParameterCreate,
    current_user: CurrentUser = Depends(forbid_embed_user),
) -> ParameterResponse:
    async for db in get_tenant_db(current_user.tenant_id):
        # Bug-7982 R6 finding 7: ownership check BEFORE the lock, so an
        # unauthorized model_id is rejected without contending for the
        # cluster-wide advisory lock. Bug-7982 finding 3: ModelParameter is
        # snapshot-owned (truncate-reinserted on revert) and its values feed
        # resolved query results, so it must serialise with deploy/revert/Save.
        await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        await acquire_model_definition_lock(db, model_id)  # Bug-7982 cross-family lock
        coerced_default = _validate_parameter_values(
            body.name, body.param_type, body.default_value, body.allowed_values,
        )
        await _assert_parameter_name_available(db, model_id, body.name)
        param = ModelParameter(
            model_id=model_id,
            name=body.name,
            display_name=body.display_name,
            param_type=body.param_type,
            default_value=coerced_default,
            allowed_values=body.allowed_values,
            description=body.description,
        )
        db.add(param)
        # The model lock serializes the namespace check with model authors.
        # Keep the database uniqueness check as a backstop.
        try:
            await db.commit()
        except IntegrityError:
            await db.rollback()
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Parameter '{body.name}' already exists on this model",
            )
        await db.refresh(param)
        return _to_response(param)


@router.put(
    "/{param_id}",
    response_model=ParameterResponse,
    dependencies=[require_role("modeler")],
)
async def update_parameter(
    project_id: UUID,
    model_id: UUID,
    param_id: UUID,
    body: ParameterUpdate,
    current_user: CurrentUser = Depends(forbid_embed_user),
) -> ParameterResponse:
    async for db in get_tenant_db(current_user.tenant_id):
        await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        await acquire_model_definition_lock(db, model_id)  # Bug-7982 cross-family lock
        param = await load_scoped_record(db, ModelParameter, param_id, model_id=model_id)
        if param is None:
            raise HTTPException(status_code=404, detail="Parameter not found")
        updates = body.model_dump(exclude_unset=True)
        new_name = updates.get("name", param.name)
        if new_name != param.name:
            await _assert_parameter_name_available(db, model_id, new_name, exclude_id=param.id)
            await assert_parameter_unused(db, param, current_user, action="rename")
        if {"param_type", "default_value", "allowed_values"} & updates.keys():
            coerced_default = _validate_parameter_values(
                new_name, updates.get("param_type", param.param_type),
                updates.get("default_value", param.default_value),
                updates.get("allowed_values", param.allowed_values),
            )
            if {"param_type", "default_value"} & updates.keys():
                updates["default_value"] = coerced_default
        for key, value in updates.items():
            setattr(param, key, value)
        await db.commit()
        await db.refresh(param)
        return _to_response(param)


@router.delete(
    "/{param_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[require_role("modeler")],
)
async def delete_parameter(
    project_id: UUID,
    model_id: UUID,
    param_id: UUID,
    current_user: CurrentUser = Depends(forbid_embed_user),
) -> None:
    async for db in get_tenant_db(current_user.tenant_id):
        await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        await acquire_model_definition_lock(db, model_id)  # Bug-7982 cross-family lock
        param = await load_scoped_record(db, ModelParameter, param_id, model_id=model_id)
        if param is None:
            raise HTTPException(status_code=404, detail="Parameter not found")
        await assert_parameter_unused(db, param, current_user, action="delete")
        await db.delete(param)
        await db.commit()
