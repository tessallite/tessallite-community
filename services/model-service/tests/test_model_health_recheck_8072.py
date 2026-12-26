from __future__ import annotations

import types
import uuid
from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from shared.schema_drift.source_check import SourceCheckResult

from .conftest import (
    TEST_MODEL_ID,
    TEST_PROJECT_ID,
    async_gen_from,
    make_mock_db,
)

pytestmark = pytest.mark.unit


_FINDING_MEASURE = uuid.UUID("11111111-1111-1111-1111-111111111111")


@pytest.mark.asyncio
async def test_recheck_composes_recorded_hierarchy_pocket_and_drift_signals(client):
    """Bug-8072: Re-check must report all persisted health domains while
    stating truthfully that it did not introspect the live source."""
    report = types.SimpleNamespace(
        invalid_dimensions=[("d1", "missing column")],
        invalid_measures=[],
        invalid_aggregates=[("a1", "stale")],
        newly_valid_dimensions=[],
        newly_valid_measures=["m1"],
        newly_valid_aggregates=[],
        fact_group_error="canonical fact sales must have exactly one FactGroup owner; found 0.",
        invalid_shared_calculations=[],
    )
    latest_drift = datetime(2026, 8, 1, 12, 30, tzinfo=timezone.utc)

    recorded = MagicMock()
    recorded.one.return_value = (2, 1, 3, latest_drift)
    no_rows = MagicMock()
    no_rows.scalars.return_value.all.return_value = []

    db = make_mock_db()
    db.add = MagicMock()
    db.execute = AsyncMock(side_effect=[recorded, no_rows, no_rows])

    with (
        patch("src.api.alerts.get_tenant_db", async_gen_from(db)),
        patch("src.api.alerts.ensure_model_in_project", new=AsyncMock()),
        patch("src.api.alerts.revalidate_model", new=AsyncMock(return_value=report)),
        # Bug-8484 (L17) added queue_model_source_check as a new collaborator of
        # revalidate_model_endpoint. It runs a live source probe (its own
        # db.execute calls) that this Bug-8072 recorded-signals test must not
        # exercise against the positional db.execute mock — leaving it unpatched
        # consumed the side_effect entries and misaligned the recorded 4-tuple
        # unpack. Patch it like the other collaborators; an empty result matches
        # the asserted live_source_checked outcome.
        patch("src.api.alerts.queue_model_source_check", new=AsyncMock(return_value=SourceCheckResult())),
        # Bug-8147 (L17) also added an audit() call to this endpoint, which
        # itself issues a db.execute — another consumer of the positional mock.
        # It is an audit-trail side effect, not this test's subject, so patch it.
        patch("src.api.alerts.audit", new=AsyncMock()),
        # Bug-10929: the default-date check is another collaborator with its own
        # db.execute calls; its rules are proven against real Postgres in
        # tests/integration/test_default_date_dimension_db.py. Here it returns
        # one finding so the endpoint is shown to pass it through.
        patch(
            "src.api.alerts.default_date_findings",
            new=AsyncMock(return_value=[(_FINDING_MEASURE, "balance", "needs a date")]),
        ),
    ):
        response = await client.post(
            f"/api/v1/projects/{TEST_PROJECT_ID}/models/{TEST_MODEL_ID}/revalidate"
        )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["invalid_dimension_count"] == 1
    assert body["invalid_aggregate_count"] == 1
    assert body["invalid_fact_group_count"] == 1
    assert body["newly_valid_measure_count"] == 1
    assert body["unresolved_hierarchy_issue_count"] == 2
    assert body["failed_pocket_count"] == 1
    assert body["unacknowledged_schema_drift_count"] == 3
    assert body["latest_recorded_schema_drift_at"] == "2026-08-01T12:30:00Z"
    assert body["live_source_checked"] is False
    assert body["default_date_findings"] == [{
        "measure_id": str(_FINDING_MEASURE),
        "measure_name": "balance",
        "reason": "needs a date",
    }]


@pytest.mark.asyncio
async def test_recheck_returns_zeroes_when_no_recorded_signals_exist(client):
    report = types.SimpleNamespace(
        invalid_dimensions=[], invalid_measures=[], invalid_aggregates=[],
        newly_valid_dimensions=[], newly_valid_measures=[],
        newly_valid_aggregates=[], fact_group_error=None,
        invalid_shared_calculations=[],
    )
    recorded = MagicMock()
    recorded.one.return_value = (0, 0, 0, None)
    no_rows = MagicMock()
    no_rows.scalars.return_value.all.return_value = []

    db = make_mock_db()
    db.add = MagicMock()
    db.execute = AsyncMock(side_effect=[recorded, no_rows, no_rows])

    with (
        patch("src.api.alerts.get_tenant_db", async_gen_from(db)),
        patch("src.api.alerts.ensure_model_in_project", new=AsyncMock()),
        patch("src.api.alerts.revalidate_model", new=AsyncMock(return_value=report)),
        # Bug-8484 (L17) added queue_model_source_check as a new collaborator of
        # revalidate_model_endpoint. It runs a live source probe (its own
        # db.execute calls) that this Bug-8072 recorded-signals test must not
        # exercise against the positional db.execute mock — leaving it unpatched
        # consumed the side_effect entries and misaligned the recorded 4-tuple
        # unpack. Patch it like the other collaborators; an empty result matches
        # the asserted live_source_checked outcome.
        patch("src.api.alerts.queue_model_source_check", new=AsyncMock(return_value=SourceCheckResult())),
        # Bug-8147 (L17) also added an audit() call to this endpoint, which
        # itself issues a db.execute — another consumer of the positional mock.
        # It is an audit-trail side effect, not this test's subject, so patch it.
        patch("src.api.alerts.audit", new=AsyncMock()),
        # Bug-10929: the default-date check has its own db.execute calls and
        # is not this test's subject.
        patch("src.api.alerts.default_date_findings", new=AsyncMock(return_value=[])),
    ):
        response = await client.post(
            f"/api/v1/projects/{TEST_PROJECT_ID}/models/{TEST_MODEL_ID}/revalidate"
        )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["unresolved_hierarchy_issue_count"] == 0
    assert body["failed_pocket_count"] == 0
    assert body["unacknowledged_schema_drift_count"] == 0
    assert body["invalid_fact_group_count"] == 0
    assert body["latest_recorded_schema_drift_at"] is None
    assert body["default_date_findings"] == []


@pytest.mark.asyncio
@pytest.mark.parametrize("expression,expects_warning", [
    (None, True),
    ('("order_id")', True),
    ("CASE WHEN order_id > 0 THEN amount ELSE 0 END", False),
])
async def test_recheck_warns_when_a_measure_aggregates_a_declared_key(client, expression, expects_warning):
    """Bug-17781: Model Health distinguishes key values from condition operands."""
    report = types.SimpleNamespace(
        invalid_dimensions=[], invalid_measures=[], invalid_aggregates=[],
        newly_valid_dimensions=[], newly_valid_measures=[], newly_valid_aggregates=[],
        fact_group_error=None,
        invalid_shared_calculations=[],
    )
    recorded = MagicMock()
    recorded.one.return_value = (0, 0, 0, None)

    table_id = "11111111-1111-1111-1111-111111111111"
    col_id = "22222222-2222-2222-2222-222222222222"

    model_col = types.SimpleNamespace(
        id=col_id, model_table_id=table_id, column_name="order_id", data_type="numeric",
        is_primary_key=True,
    )
    amount = types.SimpleNamespace(id=uuid.uuid4(), model_table_id=table_id, column_name="amount")
    fact_table = types.SimpleNamespace(id=table_id, columns=[model_col, amount])
    tables_res = MagicMock()
    tables_res.scalars.return_value.all.return_value = [fact_table]

    measure = types.SimpleNamespace(source_column_id=col_id, name="key_total")
    measures_res = MagicMock()
    measures_res.scalars.return_value.all.return_value = [measure]

    db = make_mock_db()
    db.add = MagicMock()
    # Bug-10645: declared join keys are read once measures resolve to a fact table.
    joins_res = MagicMock()
    joins_res.all.return_value = []
    results = [recorded, tables_res, measures_res]
    if expression is not None:
        uda = types.SimpleNamespace(id=uuid.uuid4(), table_id=table_id, name="value", expression=expression)
        measure.source_column_id = None
        measure.user_defined_attribute_id = uda.id
        attributes = MagicMock()
        attributes.scalars.return_value.all.return_value = [uda]
        results.append(attributes)
    if expects_warning:
        results.append(joins_res)
    db.execute = AsyncMock(side_effect=results)

    with (
        patch("src.api.alerts.get_tenant_db", async_gen_from(db)),
        patch("src.api.alerts.ensure_model_in_project", new=AsyncMock()),
        patch("src.api.alerts.revalidate_model", new=AsyncMock(return_value=report)),
        patch("src.api.alerts.queue_model_source_check", new=AsyncMock(return_value=SourceCheckResult())),
        patch("src.api.alerts.audit", new=AsyncMock()),
        # Bug-10929: the default-date check has its own db.execute calls and
        # is not this test's subject.
        patch("src.api.alerts.default_date_findings", new=AsyncMock(return_value=[])),
    ):
        response = await client.post(
            f"/api/v1/projects/{TEST_PROJECT_ID}/models/{TEST_MODEL_ID}/revalidate"
        )

    assert response.status_code == 200, response.text
    warnings = response.json()["measure_warnings"]
    if expects_warning:
        (warning,) = warnings
        assert warning["column_id"] == col_id
        assert warning["suggested_role"] == "dimension"
    else:
        assert warnings == []
