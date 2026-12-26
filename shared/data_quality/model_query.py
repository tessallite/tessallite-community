"""Data-quality queries over the published Technical persona model surface."""
from __future__ import annotations

from dataclasses import dataclass
from http import HTTPStatus
from typing import Any

import httpx
from sqlalchemy import select

from shared.config.settings import get_settings
from shared.connector_qualify import quote_identifier
from shared.db.models import Dimension, Measure, Model, ModelColumn, ModelTable, UserDefinedAttribute
from shared.deploy_resolver_core import index_snapshot_rows, load_deployed_snapshot
from shared.middleware.internal_bypass import internal_request_headers
from shared.security.execute_contract import RowSecurityDeniedError, execute_response_denied_all
from shared.security.persona_resolver import load_technical_persona, persona_includes_hidden

_TARGET_FAMILIES = {"dimension": "dimensions", "measure": "measures", "column": "columns"}


class CheckUnavailable(ValueError):
    """A model-check refusal whose text is safe to display."""


async def target_data_type(rule, db) -> str | None:
    """Resolve declared field metadata in its owning model without source SQL."""
    family = _TARGET_FAMILIES.get(rule.target_type)
    if family is None:
        raise ValueError("Rule target could not be resolved")
    model = await db.get(Model, rule.model_id)
    if model is not None and getattr(model, "deployed_version_id", None) is not None:
        try:
            snapshot = await load_deployed_snapshot(db, model, family=family, error_cls=ValueError)
        except ValueError:
            # The addition records an incomplete model check below. Configuration
            # still receives its type-independent validation before any write.
            return None
        target = index_snapshot_rows(snapshot, family).get(str(rule.target_id))
        if target is not None:
            return snapshot_target_data_type(rule.target_type, target, snapshot)
    if rule.target_type == "column":
        column = (await db.execute(select(ModelColumn).join(ModelTable).where(
            ModelColumn.id == rule.target_id, ModelTable.model_id == rule.model_id,
        ))).scalar_one_or_none()
        dimensions = (await db.execute(select(Dimension).where(
            Dimension.model_id == rule.model_id, Dimension.source_column_id == rule.target_id,
        ))).scalars().all()
        _column_model_field({"id": str(rule.target_id)}, {"dimensions": [
            {"name": dimension.name, "source_column_id": str(dimension.source_column_id),
             "calc_expression": dimension.calc_expression,
             "user_defined_attribute_id": dimension.user_defined_attribute_id}
            for dimension in dimensions
        ]})
        return column.data_type if column else None
    owner = {"dimension": Dimension, "measure": Measure}.get(rule.target_type)
    if owner is None:
        raise ValueError("Rule target could not be resolved")
    target = (await db.execute(select(owner).where(
        owner.id == rule.target_id, owner.model_id == rule.model_id,
    ))).scalar_one_or_none()
    if target is None:
        raise ValueError("Rule target could not be resolved in this model")
    if rule.target_type == "measure":
        return target.data_type
    if target.user_defined_attribute_id is not None:
        attribute = (await db.execute(select(UserDefinedAttribute).where(
            UserDefinedAttribute.id == target.user_defined_attribute_id,
            UserDefinedAttribute.model_id == rule.model_id,
        ))).scalar_one_or_none()
        if attribute is None:
            raise ValueError("Rule target attribute could not be resolved in this model")
        return attribute.output_data_type
    if target.source_column_id is not None and not target.calc_expression:
        column = await db.get(ModelColumn, target.source_column_id)
        return column.data_type if column else None
    return None


def _column_model_field(target: dict, snapshot: dict) -> dict:
    """A physical column needs one unambiguous, row-valued model dimension."""
    dimensions = [row for row in snapshot.get("dimensions") or []
                  if str(row.get("source_column_id")) == str(target["id"])
                  and not row.get("calc_expression") and not row.get("user_defined_attribute_id")]
    if len(dimensions) != 1:
        raise CheckUnavailable("Column rules require one queryable dimension backed by that column. "
                               "Select a dimension or measure explicitly.")
    return dimensions[0]


def snapshot_target_data_type(target_type: str, target: dict, snapshot: dict) -> str | None:
    """The model field's output type, including aggregation on measures."""
    if target_type == "column":
        _column_model_field(target, snapshot)
    if target_type == "measure":
        return target.get("data_type")
    if target.get("user_defined_attribute_id"):
        attribute = index_snapshot_rows(snapshot, "user_defined_attributes").get(str(target["user_defined_attribute_id"]))
        return attribute.get("output_data_type") if attribute else None
    if target.get("source_column_id") and not target.get("calc_expression"):
        column = index_snapshot_rows(snapshot, "columns").get(str(target["source_column_id"]))
        return column.get("data_type") if column else None
    return target.get("data_type")


@dataclass(frozen=True)
class ModelQueryTarget:
    relation: str
    expected_deployments: dict[str, dict[str, Any]]
    persona_id: str
    data_type: str | None
    # Quoted model and target field names a custom SQL rule's placeholders take.
    model_ref: str
    field_ref: str


async def load_query_target(rule, db) -> ModelQueryTarget:
    """Pin the target definition and use the model's actual Technical persona."""
    family = _TARGET_FAMILIES.get(rule.target_type)
    if family is None:
        raise CheckUnavailable("Rule target could not be resolved")
    model = await db.get(Model, rule.model_id)
    if model is None:
        raise CheckUnavailable("Rule model could not be resolved")
    try:
        snapshot = await load_deployed_snapshot(db, model, family=family, error_cls=ValueError)
    except ValueError as exc:
        raise CheckUnavailable("The deployed model definition could not be loaded.") from exc
    if snapshot is None:
        raise CheckUnavailable("Deploy the model before checking its query results.")
    target = index_snapshot_rows(snapshot, family).get(str(rule.target_id))
    if target is None:
        raise CheckUnavailable("Rule target is unavailable in the deployed model.")
    technical = await load_technical_persona(db, model.id)
    if technical is None or not persona_includes_hidden(technical):
        raise CheckUnavailable("The model's Technical persona is unavailable.")
    field = _column_model_field(target, snapshot) if rule.target_type == "column" else target
    name = field.get("name")
    if not isinstance(name, str) or not name:
        raise CheckUnavailable("Deployed rule target has no queryable name.")
    data_type = snapshot_target_data_type(rule.target_type, target, snapshot)
    # The empty grouping set requests the measure's normal total. The router's
    # existing completed-model-query owner keeps the quality predicate outside it.
    grouping = " GROUP BY ()" if rule.target_type == "measure" else ""
    model_ref = quote_identifier("postgresql", model.slug)
    field_ref = quote_identifier("postgresql", name)
    relation = f"(SELECT {field_ref} AS dq_value FROM {model_ref}{grouping}) AS dq_model"
    return ModelQueryTarget(relation, {str(model.id): {
        "model_id": str(model.id), "deployed_version_id": str(model.deployed_version_id),
        "deploy_epoch": model.deploy_epoch,
    }}, str(technical.id), data_type, model_ref=model_ref, field_ref=field_ref)


async def execute_model_check(model_id: str, sql: str, bearer: str, target: ModelQueryTarget) -> list[dict]:
    """Use the normal binder, persona, security, rewrite and execution owners."""
    async with httpx.AsyncClient(timeout=30.0) as client:
        response = await client.post(
            f"{get_settings().QUERY_ROUTER_URL}/api/v1/execute",
            headers={"Authorization": f"Bearer {bearer}", **internal_request_headers()},
            json={"model_id": model_id, "raw_query": sql, "dialect": "postgres",
                  "client_kind": "maintenance", "force_route": "source",
                  "persona_id": target.persona_id,
                  "expected_deployments": target.expected_deployments},
        )
        response.raise_for_status()
        payload = response.json()
        # A deny-all answers COUNT(*) with 0: never report that as a clean check.
        if execute_response_denied_all(payload):
            raise RowSecurityDeniedError("Row security denied every row of the data-quality check")
        return payload["rows"]


def model_check_http_failure_reason(response: httpx.Response) -> str | None:
    """Translate the execute endpoint's refusal into a safe check explanation."""
    status = response.status_code
    if status in (HTTPStatus.CONFLICT, HTTPStatus.UNPROCESSABLE_ENTITY):
        try:
            payload = response.json()
        except ValueError:
            payload = None
        detail = payload.get("detail") if isinstance(payload, dict) else None
        error_type = detail.get("error_type") if isinstance(detail, dict) else None
        if status == HTTPStatus.CONFLICT and error_type == "deployment_changed":
            return "The model deployment changed during the check. Wait for deployment to finish before adding the rule again."
        if status == HTTPStatus.UNPROCESSABLE_ENTITY and error_type == "row_security_misconfigured":
            return "The query service could not apply row security. Review the model's row security configuration."

    if status == HTTPStatus.CONFLICT:
        return "The model deployment was not ready for the check. Verify that the model is deployed."
    if status in (HTTPStatus.BAD_REQUEST, HTTPStatus.UNPROCESSABLE_ENTITY):
        return "The query service rejected the check query. Review the rule against the deployed model."
    if status in (HTTPStatus.UNAUTHORIZED, HTTPStatus.FORBIDDEN):
        return "The query service did not authorize the check. Ask an administrator to review query access."
    if status in (HTTPStatus.REQUEST_TIMEOUT, HTTPStatus.GATEWAY_TIMEOUT):
        return "The query service timed out while checking the rule. Try again when the service is responsive."
    if status in (HTTPStatus.BAD_GATEWAY, HTTPStatus.SERVICE_UNAVAILABLE):
        return "The query service could not run the check. Verify that the service and model deployment are available."
    if status == HTTPStatus.INTERNAL_SERVER_ERROR:
        return "The query service failed while checking the rule. Ask an administrator to review the query service logs."
    return None
