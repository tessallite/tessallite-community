"""Model service maintenance for the hosted random Modely fixture."""
from __future__ import annotations

import json
import logging
from pathlib import Path
import re
from typing import Any

from fastapi import HTTPException
from sqlalchemy import select

from shared.db.models import (
    AggregateDefinition, DataSource, Model, PocketDefinition, Project, ProjectConnection,
)
from shared.db.model_lock import acquire_model_definition_lock
from shared.error_sanitizer import client_safe_error, client_status_code
from shared.schemas.connection_type import normalize_connection_type

logger = logging.getLogger(__name__)

TARGET = json.loads(Path(__file__).with_suffix(".json").read_text(encoding="utf-8"))
CALENDAR_REPAIR_PATH = Path(__file__).with_name("repair_calendar.sql")


class ReseedError(ValueError):
    """A required fixture invariant was violated."""


def _fixture_contract(snapshot: dict) -> dict[str, object]:
    fact_tables = [
        row for row in (snapshot.get("tables", []) or [])
        if row.get("table_type") == "fact"
    ]
    if len(fact_tables) != 1:
        raise ReseedError(
            f"expected one canonical Modely fact table, found {len(fact_tables)}"
        )
    fact = fact_tables[0]
    fact_id = str(fact.get("id") or "")
    source_id = str(fact.get("source_id") or "")
    fact_relation = str(fact.get("physical_name") or "")
    if not fact_id or not source_id or not fact_relation:
        raise ReseedError("canonical Modely fact table is incomplete")

    date_columns = [
        row for row in (snapshot.get("columns", []) or [])
        if str(row.get("model_table_id") or "") == fact_id
        and row.get("column_name") == "business_date"
        and str(row.get("data_type") or "").lower() == "date"
    ]
    if len(date_columns) != 1:
        raise ReseedError(
            "canonical Modely fact must contain one date-typed business_date column"
        )

    sources = [
        row for row in (snapshot.get("data_sources", []) or [])
        if str(row.get("id") or "") == source_id
    ]
    if len(sources) != 1:
        raise ReseedError(
            f"expected one canonical source for fact source {source_id!r}, "
            f"found {len(sources)}"
        )
    source = sources[0]
    if normalize_connection_type(source.get("source_type") or "") != "postgresql":
        raise ReseedError("hosted Modely fixture reconciliation requires PostgreSQL")

    required_relations = sorted({
        str(row.get("physical_name") or "")
        for row in (snapshot.get("tables", []) or [])
        if str(row.get("source_id") or "") == source_id
        and row.get("physical_name")
    })
    calendar_relations = [
        name for name in required_relations if name.rsplit(".", 1)[-1] == "calendar"
    ]
    if len(calendar_relations) != 1:
        raise ReseedError(
            "canonical Modely fixture must contain one physical calendar relation"
        )

    return {
        "project_connection_id": str(source.get("project_connection_id") or ""),
        "fact_relation": fact_relation,
        "date_column": "business_date",
        "calendar_relation": calendar_relations[0],
        "required_relations": required_relations,
    }


def _fixture_verification_sql(contract: dict[str, object]) -> str:
    from shared.connector_qualify import (
        quote_identifier,
        quote_literal,
        quote_table_ref,
    )

    connector = "postgresql"
    fact = quote_table_ref(connector, str(contract["fact_relation"]))
    calendar = quote_table_ref(connector, str(contract["calendar_relation"]))
    date_column = quote_identifier(connector, str(contract["date_column"]))
    relation_values = ",\n        ".join(
        f"({quote_literal(connector, str(name))})"
        for name in contract["required_relations"]
    )
    return f"""
WITH required_relations(relation_name) AS (
    VALUES {relation_values}
),
bounds AS (
    SELECT
        min({date_column})::DATE AS first_fact_date,
        max({date_column})::DATE AS last_fact_date,
        count(*)::BIGINT AS fact_row_count
    FROM {fact}
),
missing_relations AS (
    SELECT COALESCE(
        array_agg(relation_name ORDER BY relation_name)
            FILTER (WHERE to_regclass(relation_name) IS NULL),
        ARRAY[]::TEXT[]
    ) AS names
    FROM required_relations
)
SELECT
    bounds.first_fact_date::TEXT AS first_fact_date,
    bounds.last_fact_date::TEXT AS last_fact_date,
    bounds.fact_row_count,
    (bounds.last_fact_date - bounds.first_fact_date + 1)::BIGINT
        AS required_calendar_rows,
    (
        SELECT count(*)::BIGINT
        FROM {calendar} AS calendar_row
        WHERE calendar_row.date_key
              BETWEEN bounds.first_fact_date AND bounds.last_fact_date
    ) AS calendar_rows_in_range,
    (
        SELECT count(*)::BIGINT
        FROM generate_series(
            bounds.first_fact_date,
            bounds.last_fact_date,
            INTERVAL '1 day'
        ) AS required_date(date_key)
        LEFT JOIN {calendar} AS calendar_row
          ON calendar_row.date_key = required_date.date_key::DATE
        WHERE calendar_row.date_key IS NULL
    ) AS missing_calendar_rows,
    missing_relations.names AS missing_relations
FROM bounds
CROSS JOIN missing_relations
""".strip()


def _validated_fixture_evidence(row: dict[str, Any] | None) -> dict[str, object]:
    if row is None:
        raise ReseedError("fixture verification returned no result")
    first_date = row.get("first_fact_date")
    last_date = row.get("last_fact_date")
    required_rows = int(row.get("required_calendar_rows") or 0)
    calendar_rows = int(row.get("calendar_rows_in_range") or 0)
    missing_dates = int(row.get("missing_calendar_rows") or 0)
    missing_relations = list(row.get("missing_relations") or [])
    if not first_date or not last_date or required_rows <= 0:
        raise ReseedError("fixture verification found an empty or invalid fact date range")
    if missing_relations:
        raise ReseedError(
            "Modely fixture is missing required relation(s): "
            + ", ".join(str(name) for name in missing_relations)
        )
    if calendar_rows != required_rows or missing_dates:
        raise ReseedError(
            "Modely calendar does not cover the current fact date range: "
            f"required={required_rows}, present={calendar_rows}, "
            f"missing={missing_dates}"
        )
    return {
        "first_fact_date": str(first_date),
        "last_fact_date": str(last_date),
        "fact_row_count": int(row.get("fact_row_count") or 0),
        "required_calendar_rows": required_rows,
        "calendar_rows_in_range": calendar_rows,
        "missing_calendar_rows": missing_dates,
        "missing_relations": [],
        "hardcoded_expected_value": False,
    }


async def _reconcile_source_fixture(
    db: Any,
    source_connection: Any,
    contract: dict[str, object],
) -> dict[str, object]:
    from shared.source_executor import open_source_connection

    repair_sql = CALENDAR_REPAIR_PATH.read_text(encoding="utf-8")
    verify_sql = _fixture_verification_sql(contract)
    async with open_source_connection(
        source_connection,
        purpose="hosted_modely_fixture_reconcile",
        tenant_session=db,
        tenant_slug=TARGET["tenant"],
        transactional=True,
    ) as source:
        async with source.transaction():
            await source.execute(repair_sql)
            evidence = await source.fetch_one(verify_sql)
            return _validated_fixture_evidence(evidence)


def definition_hash(snapshot):
    from src.governance_exporter import _snapshot_content_hash

    # Only the export clock changes on a second read of the same draft.
    return _snapshot_content_hash({k: v for k, v in snapshot.items() if k != "exported_at"})


async def _locked_target(db, project_id, model_id, body, tenant):
    if tenant != TARGET["tenant"] or body.deploy_immediately:
        raise HTTPException(403, "Only hosted draft maintenance is supported")
    await acquire_model_definition_lock(db, model_id)
    model = await db.scalar(
        select(Model).join(Project, Project.id == Model.project_id).where(
            Project.id == project_id, Project.slug == TARGET["project"],
            Model.id == model_id, Model.slug == TARGET["model"],
        ).execution_options(populate_existing=True)
    )
    if model is None:
        raise HTTPException(404, "Hosted model not found in this project")
    if not body.fixture_only:
        from shared.model_snapshot.serialiser import snapshot_model

        if not body.backup_definition_hash:
            raise HTTPException(400, "Full replacement requires a model backup definition hash")
        for artifact in (AggregateDefinition, PocketDefinition):
            if await db.scalar(select(artifact.id).where(artifact.model_id == model_id).limit(1)):
                raise HTTPException(409, "Remove aggregates and pockets through their APIs before reseeding")

        current = await snapshot_model(model_id, db, include_aggregates=True)
        if definition_hash(current) != body.backup_definition_hash:
            raise HTTPException(409, "Model definition changed. Take a new backup before replacing it.")

    snapshot = body.bundle.snapshot
    if (not isinstance(snapshot.get("model"), dict) or snapshot["model"].get("slug") != model.slug
            or body.target_slug != model.slug):
        raise HTTPException(400, "Expected the hosted Modely snapshot")
    connections = list((await db.scalars(
        select(ProjectConnection).join(DataSource, DataSource.project_connection_id == ProjectConnection.id)
        .where(ProjectConnection.project_id == project_id, DataSource.model_id == model_id)
    )).unique())
    if len(connections) != 1 or normalize_connection_type(connections[0].connection_type) != "postgresql":
        raise HTTPException(409, "Expected one bound PostgreSQL source")
    source = connections[0]
    if not isinstance(snapshot.get("data_sources"), list) or not snapshot["data_sources"]:
        raise HTTPException(400, "Expected a hosted source")
    if any(not isinstance(row, dict) or body.connection_mapping.get(str(row.get("project_connection_id"))) != str(source.id)
           for row in snapshot["data_sources"]):
        raise HTTPException(409, "Hosted source binding has changed")
    return model, source


async def prepare_reseed(db, project_id, model_id, body, tenant):
    """Re-read under lock after source DDL, before the caller imports."""
    args = db, project_id, model_id, body, tenant
    _, source = await _locked_target(*args)
    snapshot = body.bundle.snapshot
    try:
        contract = _fixture_contract(snapshot)
    except (AttributeError, TypeError, ReseedError) as exc:
        raise HTTPException(400, "Invalid Modely fixture definition") from exc
    if (contract["fact_relation"] != TARGET["fact"]
            or contract["calendar_relation"] != TARGET["calendar"]
            or not all(re.fullmatch(r"demo_data[.][a-zA-Z0-9_]+", name)
                       for name in contract["required_relations"])):
        raise HTTPException(400, "Unexpected Modely fixture relations")
    # The source has its own transaction. Never hold a definition lock across it.
    db.expunge(source)
    await db.rollback()
    try:
        evidence = await _reconcile_source_fixture(db, source, contract)
    except ReseedError as exc:
        raise HTTPException(409, str(exc)) from exc
    except Exception as exc:
        logger.exception("Modely fixture maintenance failed on the source")
        raise HTTPException(client_status_code(exc), client_safe_error(exc)) from exc
    model, _ = await _locked_target(*args)
    return model, evidence
