"""F-RC-01 serving-field coverage for the frozen aggregate inventory.

The process-global inventory is consumed by the aggregate matcher, aggregate
rewriter, derived-grain adapter, and router generation/dialect guards. This
guard proves the session-free projection carries every field those readers
require, including the active refresh generation.
"""
from __future__ import annotations

import ast
import dataclasses
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from shared.artifact_target_binding import (
    has_current_function_semantics,
    record_current_function_semantics,
)
from shared.db.models import AggregateDefinition, DataTarget, ProjectConnection
from src.routing.aggregate_generation_guard import (
    AggregateGenerationChangedError,
    aggregate_generation_of,
    assert_admitted_generation,
)
from src.routing.cross_connection_parity import artifact_connections
from src.semantic.binder import AggregateInventoryDefinition, _freeze_aggregate_definition
from shared.saved_result_as_of import read_proven_as_of_watermark
from shared.saved_result_legality import FreshnessMode, RequestedFreshness, evaluate_requested_freshness


def _aggregate_row() -> SimpleNamespace:
    return SimpleNamespace(
        id="aggregate-1",
        model_id="model-1",
        target_id="target-1",
        physical_table_name="agg_sales",
        target_schema="analytics",
        status="active",
        grain=["region"],
        grain_physical_cols=None,
        grain_keys=[
            {
                "key_id": "dim-region",
                "kind": "PHYSICAL_COLUMN",
                "physical_column": "region",
            }
        ],
        attribute_edges=[
            {"attribute_key": "attr-country", "relationship_id": "rel-1"}
        ],
        passenger_columns=[
            {"attribute_key": "attr-country", "physical_column": "country_name"}
        ],
        active_refresh_run_id="refresh-run-1",
        built_for_version_id=None,
        built_for_epoch=None,
        is_stale=False,
        invalid_reason=None,
        last_refreshed_at=None,
        persona_id=None,
        columns=[],
        refresh_policy=None,
    )


async def test_f_rc_01_projection_preserves_router_serving_identifiers():
    """The projection preserves every serving reader's required field."""
    aggregate = _freeze_aggregate_definition(_aggregate_row())
    assert aggregate.target_id == "target-1"
    assert aggregate.model_id == "model-1"
    assert aggregate.active_refresh_run_id == "refresh-run-1"
    assert aggregate.grain_keys[0]["physical_column"] == "region"
    assert aggregate.attribute_edges[0]["relationship_id"] == "rel-1"
    assert aggregate.passenger_columns[0]["physical_column"] == "country_name"

    target = SimpleNamespace(project_connection_id="connection-1")
    connection = SimpleNamespace(connection_type="bigquery")
    db = AsyncMock()

    async def get(model, key):
        if model is DataTarget:
            assert key == "target-1"
            return target
        if model is ProjectConnection:
            assert key == "connection-1"
            return connection
        raise AssertionError(f"unexpected lookup: {model!r}, {key!r}")

    db.get.side_effect = get
    with patch(
        "shared.aggregate_connection.resolve_source_connection",
        new=AsyncMock(
            return_value=SimpleNamespace(connection_type="postgresql"),
        ),
    ) as resolve_source:
        source, storing = await artifact_connections(aggregate, db)

    assert storing.connection_type == "bigquery"
    assert source.connection_type == "postgresql"
    resolve_source.assert_awaited_once_with("model-1", db)


def test_projection_carries_the_build_marker_and_every_defaulted_read():
    """A read with a default hides a field the projection lacks (Bug-19594)."""
    row = _aggregate_row()
    row.built_for_storage_binding = {}
    assert not has_current_function_semantics(_freeze_aggregate_definition(row).built_for_storage_binding)
    record_current_function_semantics(row)
    assert has_current_function_semantics(_freeze_aggregate_definition(row).built_for_storage_binding)

    source = Path(__file__).resolve().parents[1] / "src"
    stored = set(AggregateDefinition.__mapper__.attrs.keys())
    read = {
        node.args[1].value
        for path in (*(source / "routing").glob("*.py"), source / "rewrite" / "aggregate.py")
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        if isinstance(node, ast.Call) and getattr(node.func, "id", "") == "getattr"
        and getattr(node.args[0], "id", "") in {"artifact", "aggregate", "agg", "agg_def"}
        and isinstance(node.args[1], ast.Constant)
    }
    assert "built_for_storage_binding" in read
    assert read & stored <= {field.name for field in dataclasses.fields(AggregateInventoryDefinition)}


def test_f_rc_01_cached_projection_revalidates_active_refresh_generation():
    """The cached projection supplies the same generation guard as live ORM data."""
    cached = _freeze_aggregate_definition(_aggregate_row())
    admitted = aggregate_generation_of(cached)
    assert admitted.active_refresh_run_id == "refresh-run-1"

    assert_admitted_generation(
        admitted,
        admitted,
        kind="aggregate",
        artifact_id=cached.id,
        error_cls=AggregateGenerationChangedError,
    )

    refreshed = SimpleNamespace(
        status=cached.status,
        active_refresh_run_id="refresh-run-2",
        physical_table_name=cached.physical_table_name,
        target_schema=cached.target_schema,
        target_id=cached.target_id,
    )
    with pytest.raises(AggregateGenerationChangedError):
        assert_admitted_generation(
            aggregate_generation_of(refreshed),
            admitted,
            kind="aggregate",
            artifact_id=cached.id,
            error_cls=AggregateGenerationChangedError,
        )


@pytest.mark.parametrize("proof_offset", [0, 1, None])
def test_frozen_inventory_preserves_historical_freshness_admission(proof_offset):
    now = datetime(2026, 10, 12, tzinfo=timezone.utc)
    as_of = datetime(2026, 9, 30, tzinfo=timezone.utc)
    row = _aggregate_row()
    row.status, row.last_refreshed_at = "fresh", now
    row.proven_as_of_watermark = (
        (as_of + timedelta(days=proof_offset)).isoformat() if proof_offset is not None else None
    )
    cached = _freeze_aggregate_definition(row)
    verdict = evaluate_requested_freshness(
        requested=RequestedFreshness(mode=FreshnessMode.AS_OF, as_of=as_of),
        last_refreshed_at=cached.last_refreshed_at, now=now, status_servable=cached.status == "fresh",
        proven_as_of_watermark=read_proven_as_of_watermark(cached),
    )
    assert verdict.ok is (proof_offset == 0)
