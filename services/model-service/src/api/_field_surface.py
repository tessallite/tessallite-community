"""Caller-scoped model field identities from the query router's star bind."""

from __future__ import annotations

import httpx
from fastapi import HTTPException, Depends, Query
from uuid import UUID

from shared.config.bootstrap import system_snapshot_get
from shared.config.settings import get_settings
from shared.auth.service_principal import KPI_EVALUATOR_ROLE, SCOPE_PUBLIC_GLOSSARY_SURFACE, create_service_access_token
from shared.schemas.domains.governance_advanced import NAMED_SET_DEPLOYMENT_CONFLICT_DETAIL
from src.auth.middleware import CurrentUser, get_current_user
from src.auth.rbac import caller_has_role
from src.deployed_metadata import (
    DeployedFamily,
    DeployedMetadataInvalidError,
    deployed_family,
    deployed_metadata_conflict,
)


def draft_catalogue_requested(
    current_user: CurrentUser,
    *,
    persona_id: UUID | None,
    deployed_only: bool,
    query_scope: dict | None,
) -> bool:
    """Only a request without a serving scope can use authoring authority."""
    return not (deployed_only or persona_id or getattr(current_user, "persona_id", None) or query_scope)


async def catalogue_surface(
    db,
    current_user: CurrentUser,
    project_id: UUID,
    model_id: UUID,
    *,
    persona_id: UUID | None = None,
    deployed_only: bool = False,
    query_scope: dict | None = None,
) -> dict | None:
    """Only unscoped authoring reads may use the draft catalogue."""
    if query_scope:
        return query_scope["_field_surface"]
    if draft_catalogue_requested(
        current_user, persona_id=persona_id, deployed_only=deployed_only, query_scope=query_scope,
    ) and await caller_has_role(
        db, current_user, project_id, "modeler", model_id=model_id,
    ):
        return None
    return require_target_surface(
        await bound_field_surface(
            str(model_id), current_user, persona_id=str(persona_id) if persona_id else None,
        ),
        model_id=str(model_id),
    )


async def catalogue_snapshot(
    db, model_id: UUID, family: str, surface: dict,
) -> DeployedFamily:
    """Read definitions from the deployment that the router bound."""
    return await deployed_family(
        db, model_id=model_id, family=family, expected_version_id=surface["deployed_version_id"],
    )


async def requested_query_scope(
    model_id: UUID,
    persona_id: UUID | None = Query(default=None),
    fact_group_id: UUID | None = Query(default=None),
    model_persona: list[str] | None = Query(default=None),
    model_fact_group: list[str] | None = Query(default=None),
    expected_deployed_version_id: UUID | None = Query(default=None),
    current_user: CurrentUser = Depends(get_current_user),
) -> dict:
    """Optional bridge context; validate through the existing surface owner."""
    if not (fact_group_id or model_fact_group or model_persona or expected_deployed_version_id):
        return {}
    surface = require_target_surface(await bound_field_surface(
        str(model_id), current_user, persona_id=str(persona_id) if persona_id else None,
        fact_group_id=str(fact_group_id) if fact_group_id else None,
        model_personas=model_persona, model_fact_groups=model_fact_group,
        expected_deployed_version_id=str(expected_deployed_version_id) if expected_deployed_version_id else None,
    ), model_id=str(model_id), version_id=str(expected_deployed_version_id) if expected_deployed_version_id else None)
    return {
        "fact_group_id": surface["fact_group_id"],
        "model_personas": parse_model_choices(model_persona),
        "model_fact_groups": parse_model_choices(model_fact_group),
        "_field_surface": surface,
    }


def parse_model_choices(values: list[str] | None) -> dict[str, str]:
    result: dict[str, str] = {}
    for value in values or []:
        model, sep, choice = value.partition(":")
        key, choice = model.strip().casefold(), choice.strip()
        if not sep or not key or not choice or (key in result and result[key] != choice):
            raise HTTPException(status_code=422, detail="Invalid or conflicting per-model choice")
        result[key] = choice
    return result


async def bound_field_surface(
    model_id: str,
    current_user: CurrentUser,
    *,
    persona_id: str | None,
    fact_group_id: str | None = None,
    model_personas: list[str] | None = None,
    model_fact_groups: list[str] | None = None,
    expected_deployed_version_id: str | None = None,
    include_target_availability: bool = False,
    include_glossary_descriptions: bool = False,
    include_composite_operands: bool = False,
) -> dict:
    """Forward caller context to the single bound-surface owner, fail closed."""
    params: list[tuple[str, str]] = []
    if persona_id:
        params.append(("persona_id", persona_id))
    if fact_group_id is not None:
        params.append(("fact_group_id", fact_group_id))
    params.extend(("model_persona", value) for value in model_personas or [])
    params.extend(("model_fact_group", value) for value in model_fact_groups or [])
    if expected_deployed_version_id:
        params.append(("expected_deployed_version_id", expected_deployed_version_id))
    if include_target_availability:
        params.append(("include_target_availability", "true"))
    if include_glossary_descriptions:
        params.append(("include_glossary_descriptions", "true"))
    if include_composite_operands:
        params.append(("include_composite_operands", "true"))
    return await _get_router_surface(
        f"/models/{model_id}/field-surface", current_user.raw_token, params,
    )


async def public_glossary_field_surface(
    model_id: UUID, tenant_id: str, persona_id: UUID, version_id: str,
) -> dict:
    token = create_service_access_token(
        principal="public-glossary", tenant_id=tenant_id, role=KPI_EVALUATOR_ROLE,
        scopes=[SCOPE_PUBLIC_GLOSSARY_SURFACE],
    )
    payload = await _get_router_surface(
        f"/models/{model_id}/public-glossary-surface", token,
        [("expected_persona_id", str(persona_id)), ("expected_deployed_version_id", version_id)],
    )
    return require_target_surface(payload, model_id=str(model_id), version_id=version_id)


async def _get_router_surface(path: str, token: str, params: list[tuple[str, str]]) -> dict:
    url = f"{get_settings().QUERY_ROUTER_URL}/api/v1{path}"
    timeout = system_snapshot_get("metadata.field_surface_timeout_seconds")
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            response = await client.get(
                url,
                headers={"Authorization": f"Bearer {token}"},
                params=params,
            )
        if response.status_code == 409:
            try:
                conflict = response.json()
            except ValueError:
                conflict = None
            detail = conflict.get("detail") if isinstance(conflict, dict) else None
            if detail == NAMED_SET_DEPLOYMENT_CONFLICT_DETAIL:
                raise HTTPException(status_code=409, detail=NAMED_SET_DEPLOYMENT_CONFLICT_DETAIL)
            if isinstance(detail, dict) and detail.get("error_code") == DeployedMetadataInvalidError.error_code:
                raise deployed_metadata_conflict()
        if response.status_code >= 400:
            status_code = response.status_code if response.status_code < 500 else 503
            raise HTTPException(status_code=status_code, detail="Governed field surface unavailable")
        payload = response.json()
        if not isinstance(payload, dict):
            raise ValueError("invalid field surface")
        return payload
    except HTTPException:
        raise
    except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
        raise HTTPException(status_code=503, detail="Governed field surface unavailable") from exc


async def bound_field_ids(
    model_id: str,
    current_user: CurrentUser,
    *,
    persona_id: str | None,
    family: str,
    fact_group_id: str | None = None,
    model_personas: list[str] | None = None,
    model_fact_groups: list[str] | None = None,
) -> set[UUID]:
    """Return one field family; refuse to serve a list without a router verdict."""
    payload = await bound_field_surface(
        model_id, current_user, persona_id=persona_id,
        fact_group_id=fact_group_id, model_personas=model_personas, model_fact_groups=model_fact_groups,
    )
    try:
        ids = payload[family]
        if not isinstance(ids, list) or not all(isinstance(value, str) for value in ids):
            raise ValueError("invalid field identity list")
        return {UUID(value) for value in ids}
    except HTTPException:
        raise
    except (ValueError, KeyError, TypeError) as exc:
        raise HTTPException(
            status_code=503, detail="Governed field surface unavailable",
        ) from exc


def require_target_surface(payload: dict, *, model_id: str, version_id: str | None = None) -> dict:
    """Do not turn a missing/malformed/version-stale verdict into broad access."""
    try:
        if payload["model_id"] != model_id or not payload["deployed_version_id"]:
            raise ValueError("wrong model or missing deployment")
        UUID(payload["deployed_version_id"])
        for key in ("persona_id", "fact_group_id"):
            if payload[key] is not None:
                UUID(payload[key])
        if version_id is not None and payload["deployed_version_id"] != version_id:
            raise HTTPException(status_code=409, detail="Deployed model changed; reload its field surface")
        for family in ("measures", "dimensions", "hierarchies", "columns", "user_defined_attributes"):
            if not isinstance(payload[family], list):
                raise ValueError("missing bound family")
            for field_id in payload[family]:
                UUID(field_id)
        if "filter_dimensions" in payload:
            if not isinstance(payload["filter_dimensions"], list):
                raise ValueError("invalid explicit-filter identities")
            for field_id in payload["filter_dimensions"]:
                UUID(field_id)
        if "composite_operand_models" in payload:
            dependencies = payload["composite_operand_models"]
            if not isinstance(dependencies, dict):
                raise ValueError("invalid composite operand models")
            for measure_id, operand_ids in dependencies.items():
                UUID(measure_id)
                if not isinstance(operand_ids, list):
                    raise ValueError("missing composite operand models")
                for operand_id in operand_ids:
                    UUID(operand_id)
        if not isinstance(payload["targets"], list):
            raise ValueError("missing target verdicts")
        seen: set[tuple[str, str]] = set()
        for target in payload["targets"]:
            UUID(target["id"])
            if target["kind"] not in {"table", "column", "user_defined_attribute", "dimension", "measure", "hierarchy", "hierarchy_level"}:
                raise ValueError("unknown target kind")
            if target["status"] not in {"available", "partial", "unavailable", "unknown"}:
                raise ValueError("unknown target verdict")
            key = (target["kind"], target["id"])
            if key in seen:
                raise ValueError("duplicate target identity")
            seen.add(key)
            if target.get("table_id") is not None:
                UUID(target["table_id"])
        return payload
    except HTTPException:
        raise
    except (KeyError, ValueError, TypeError, AttributeError) as exc:
        raise HTTPException(status_code=503, detail="Governed target surface unavailable") from exc


def shared_field_rows(surface: dict | None, snapshot: dict | None = None) -> list[dict]:
    """The fields shared by fact groups that the router admitted for this caller.

    They are declared for the project and bound per fact group, so they are not
    among the model's own dimension rows. Only the label is read from the
    deployed declaration; the router's surface decides which fields exist here.
    """
    labels = {str(row["id"]): row.get("display_name")
              for row in (snapshot or {}).get("conformed_dimensions") or []}
    return [
        {"id": field["id"], "name": field["name"],
         "display_name": labels.get(field["id"]) or field["name"],
         "data_type": field.get("data_type"), "time_grain": field.get("time_grain"),
         "is_time_dim": field.get("is_time_dim") is True}
        for field in ((surface or {}).get("grouping") or {}).get("conformed_dimensions") or []
    ]


def group_dimensions_by_measure(payload: dict) -> dict[UUID, set[UUID]]:
    """Read the router's proved co-use surface; no metadata inference here."""
    try:
        grouping = payload["grouping"]
        if grouping["mode"] not in {"single", "multiple", "chosen", "unavailable"}:
            raise ValueError("invalid group mode")
        if not isinstance(grouping["fact_groups"], list):
            raise ValueError("missing group verdicts")
        shared: dict[UUID, list[tuple[UUID, UUID]]] = {}
        for field in grouping.get("conformed_dimensions") or []:
            for binding in field["bindings"]:
                shared.setdefault(UUID(binding["fact_group_id"]), []).append(
                    (UUID(binding["dimension"]["id"]), UUID(field["id"])))
        result: dict[UUID, set[UUID]] = {}
        for group in grouping["fact_groups"]:
            UUID(group["id"])
            if not isinstance(group["name"], str) or not group["name"]:
                raise ValueError("missing group name")
            families = {}
            for family in ("measures", "dimensions"):
                fields = group[family]
                if not isinstance(fields, list):
                    raise ValueError("missing group fields")
                families[family] = {UUID(field["id"]) for field in fields}
            if not families["measures"]:
                raise ValueError("group without a usable measure")
            # A measure proved only together with a dimension pairs with the
            # dimensions it was proved with, never the whole group.
            # Only an absent map means "none"; any present non-map value fails.
            contextual = group.get("contextual_measure_dimensions", {})
            if not isinstance(contextual, dict) or not all(
                    isinstance(values, list) for values in contextual.values()):
                raise ValueError("invalid contextual co-use")
            restricted = {UUID(measure): {UUID(value) for value in values}
                          for measure, values in contextual.items()}
            for measure in families["measures"]:
                paired = (restricted[measure] & families["dimensions"] if measure in restricted
                          else families["dimensions"])
                # A shared field stands for the dimension it is bound to in this group.
                result.setdefault(measure, set()).update(paired, (
                    field_id for dimension_id, field_id in shared.get(UUID(group["id"]), ())
                    if dimension_id in paired))
        return result
    except (KeyError, ValueError, TypeError, AttributeError) as exc:
        raise HTTPException(status_code=503, detail="Governed group surface unavailable") from exc
