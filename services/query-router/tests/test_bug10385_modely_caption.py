"""Bug-10385: modely's ordinary grouped caption query crosses FactGroup selection."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest

from shared.db.models import DataSource, Model
from src.api import routes

from src.ir.logical_query import BoundQuery, RouteDecision
from src.receipts import build_execution_receipt_draft
from src.semantic.snapshot_resolver import DeployedShape

import src.api.query_observation as qr_query_observation
import src.api.query_parameters as qr_query_parameters
import src.api.query_result_freshness as qr_query_result_freshness
import src.api.query_trace as qr_query_trace
import src.semantic.snapshot_resolver as qr_snapshot_resolver


@pytest.mark.asyncio
async def test_modely_single_fact_caption_execute_returns_key_caption_and_receipt():
    """The response's origin evidence names the connector execution used (Bug-19245)."""
    model_id, project_id, version_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    persona = SimpleNamespace(id=uuid.uuid4(), model_id=model_id, default_filters={})
    fact_id, group_id = uuid.uuid4(), uuid.uuid4()
    key_id, display_id, amount_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    dimension_id, measure_id = uuid.uuid4(), uuid.uuid4()
    model = SimpleNamespace(
        id=model_id, project_id=project_id, deployed_version_id=version_id,
        slug="modely", display_name="modely",
    )
    dimension = SimpleNamespace(
        id=dimension_id, name="product_code", source_column_id=key_id,
        display_column_id=None, user_defined_attribute_id=None,
        calc_expression=None,
    )
    measure = SimpleNamespace(
        id=measure_id, name="tax_amount", source_column_id=amount_id,
        measure_type="standard", default_agg="sum", expression=None,
    )
    shape = DeployedShape(
        measures=[measure], dimensions=[dimension],
        hidden_column_ids=set(), physical_columns_all={"product_code", "tax_amount"},
        physical_columns_visible={"product_code", "tax_amount"},
        columns_by_id={
            str(column_id): {
                "id": str(column_id), "model_table_id": str(fact_id),
                "column_name": name,
            }
            for column_id, name in (
                (key_id, "product_code"), (display_id, "product_name"),
                (amount_id, "tax_amount"),
            )
        },
        tables_by_id={str(fact_id): {"id": str(fact_id), "table_type": "fact"}},
        fact_groups=[{
            "id": str(group_id),
            "table_bindings": [{"model_table_id": str(fact_id)}],
        }],
        # Bug-10627: the caption is the display attribute of the hierarchy
        # level product_code keys, not a flat display column.
        hierarchy_rows=[{
            "id": str(uuid.uuid4()), "name": "Product",
            "levels": [{
                "id": str(uuid.uuid4()), "name": "Code", "ordinal": 0,
                "key_attribute_id": str(key_id),
                "key_attribute_source": "physical_column",
                "attributes": [{
                    "attribute_id": str(display_id),
                    "attribute_source": "physical_column", "role": "display",
                }],
            }],
        }],
    )
    body = routes.ExecuteRequest(
        model_id=str(model_id),
        raw_query="SELECT product_code, SUM(tax_amount) FROM modely GROUP BY product_code",
        protocol="jdbc", force_route="source",
        caption_dimensions=["product_code"],
    )
    db = AsyncMock()
    db.execute.return_value.scalar_one_or_none = Mock(return_value=persona)

    async def get_row(cls, ident):
        if cls is Model and str(ident) == str(model_id):
            return model
        return None

    db.get.side_effect = get_row
    bound_queries = []

    async def bind(logical, *_args, **_kwargs):
        bound = BoundQuery(
            logical_query=logical, model=model,
            resolved_measures=[measure], resolved_dimensions=[dimension],
            resolved_filters=[],
            resolved_dimensions_by_name={"product_code": dimension},
            resolved_filter_dimensions_by_name={"product_code": dimension},
            deployed_shape=shape,
            persona_display_surface=frozenset({str(display_id)}),
            dim_type_by_name={"product_code": "TEXT"},
        )
        bound_queries.append(bound)
        return bound

    receipt_payloads = []
    decision = RouteDecision(route_type="source", rewritten_query="SELECT ...", reason="source")
    stale_source = DataSource(
        id=uuid.uuid4(), model_id=model_id, project_connection_id=uuid.uuid4(),
        source_type="bigquery",
    )

    async def execute(*, bound, decision, **_kwargs):
        columns = ["product_code", "sum", "product_code__caption"]
        rows = [{"product_code": "P1", "sum": 12, "product_code__caption": "Product One"}]
        receipt_payloads.append(build_execution_receipt_draft(
            bound=bound, decision=decision, tenant_id="tenant-1",
            user_identity="analyst@example.com", elapsed_ms=1,
            rows_returned=1, bytes_processed=16, columns=columns,
        ).validate())
        decision.receipt_id = str(uuid.uuid4())
        decision.executed_source_kind = "postgresql"
        return rows, 16, columns, stale_source, 1, decision

    with (
        patch.object(qr_query_parameters, "_bind_query_parameters", new=AsyncMock()),
        patch.object(qr_snapshot_resolver, "scalar_total_has_composite", new=AsyncMock(return_value=False)),
        patch("src.semantic.snapshot_resolver.resolve_deployed_shape", new=AsyncMock(return_value=shape)),
        patch('src.security.persona_gate.bind_query_with_persona_surface', new=AsyncMock(side_effect=bind)),
        patch('src.api.field_compatibility._evaluate_bound_field_compatibility', new=AsyncMock(return_value=None)),
        patch('src.api.governed_query._route_prepared_query', new=AsyncMock(return_value=decision)),
        patch.object(qr_query_observation, "execute_with_observation", new=AsyncMock(side_effect=execute)),
        patch.object(qr_query_trace, "_build_trace", new=AsyncMock(return_value=routes.PipelineTrace())),
        patch.object(qr_query_result_freshness, "_result_freshness", new=AsyncMock(return_value=None)),
    ):
        response = await routes._handle_execute(
            body, db, "analyst@example.com", persona_id=str(persona.id), tenant_id="tenant-1",
        )

    assert len(bound_queries) == 1  # ordinary path, not a composition child
    assert bound_queries[0].logical_query.composed_fact_group_id == str(group_id)
    assert response.rows == [{
        "product_code": "P1", "sum": 12, "product_code__caption": "Product One",
    }]
    assert response.columns == ["product_code", "sum", "product_code__caption"]
    # F2: the real Execute response producer publishes only the direct key's
    # bound type, so HTTP preview consumers can restore scalar identity.
    assert response.model_dump(mode="json")["column_types"] == {"product_code": "TEXT"}
    assert response.receipt_id
    assert receipt_payloads[0]["binding"]["caption_projections"] == [{
        "dimension_id": str(dimension_id),
        "name": "product_code__caption",
        "display_column_id": str(display_id),
    }]
    assert response.receipt_origin["source_observations"] == [{
        "source_id": str(stale_source.id),
        "kind": "postgresql",
        "project_connection_id": str(stale_source.project_connection_id),
    }]
