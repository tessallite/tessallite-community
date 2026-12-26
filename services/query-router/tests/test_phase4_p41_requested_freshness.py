"""P4.1: matcher respects BoundQuery.requested_freshness modes."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from shared.saved_result_legality import FreshnessMode, RequestedFreshness
from shared.saved_result_legality import evaluate_requested_freshness
from src.routing.aggregate_matcher import AggregateSkipReason


NOW = datetime(2026, 9, 14, 15, 0, tzinfo=timezone.utc)


def test_aggregate_skip_reason_vocabulary_includes_p41_modes():
    assert AggregateSkipReason.MAX_AGE_EXCEEDED == "max_age_exceeded"
    assert AggregateSkipReason.AS_OF_UNPROVEN == "as_of_unproven"


def test_max_age_refusal_reason_matches_skip_constant():
    verdict = evaluate_requested_freshness(
        requested=RequestedFreshness(
            mode=FreshnessMode.MAX_AGE, max_age_seconds=60
        ),
        last_refreshed_at=NOW - timedelta(hours=2),
        now=NOW,
        status_servable=True,
    )
    assert not verdict.ok
    assert verdict.reason == AggregateSkipReason.MAX_AGE_EXCEEDED


def test_as_of_unproven_matches_skip_constant():
    as_of = NOW - timedelta(days=1)
    verdict = evaluate_requested_freshness(
        requested=RequestedFreshness(mode=FreshnessMode.AS_OF, as_of=as_of),
        last_refreshed_at=NOW - timedelta(minutes=5),
        now=NOW,
        status_servable=True,
        proven_as_of_watermark=None,
    )
    assert not verdict.ok
    assert verdict.reason == AggregateSkipReason.AS_OF_UNPROVEN


def test_nq_skip_reason_mapping_for_max_age_and_as_of():
    """Named-query live fallback should surface legality reasons verbatim
    except CURRENT overdue -> 'overdue' (covered by decision matrix)."""
    from shared.saved_result_legality import LegalityReason

    assert LegalityReason.MAX_AGE_EXCEEDED == "max_age_exceeded"
    assert LegalityReason.AS_OF_UNPROVEN == "as_of_unproven"
    assert LegalityReason.PHYSICAL_IDENTITY_MISSING == "physical_identity_missing"


# --- Lane 7: the source is judged by the same rule (Bug-10038: AS_OF refuse-only) ---


def test_live_source_meets_current_and_max_age_but_not_as_of():
    from shared.saved_result_legality import evaluate_live_source_freshness

    assert evaluate_live_source_freshness(None, now=NOW).ok
    assert evaluate_live_source_freshness(RequestedFreshness(), now=NOW).ok
    assert evaluate_live_source_freshness(
        RequestedFreshness(mode=FreshnessMode.MAX_AGE, max_age_seconds=1), now=NOW,
    ).ok
    verdict = evaluate_live_source_freshness(
        RequestedFreshness(mode=FreshnessMode.AS_OF, as_of=NOW - timedelta(days=30)), now=NOW,
    )
    assert not verdict.ok and verdict.reason == AggregateSkipReason.AS_OF_UNPROVEN


def test_unproven_as_of_is_refused_on_every_live_route_but_not_judged_twice_on_artifacts():
    from fastapi import HTTPException

    from src.api.routes import _refuse_unprovable_freshness
    from src.ir.logical_query import RouteDecision

    bound = SimpleNamespace(requested_freshness=RequestedFreshness(
        mode=FreshnessMode.AS_OF, as_of=NOW - timedelta(days=30),
    ))
    for route in ("source", "raw", "composite"):
        with pytest.raises(HTTPException) as exc:
            _refuse_unprovable_freshness(bound, RouteDecision(route_type=route, rewritten_query="", reason=""))
        assert exc.value.detail["error_type"] == "freshness_unprovable"
    # An aggregate or pocket was already admitted by its matcher's proof.
    decision = RouteDecision(route_type="aggregate", rewritten_query="", reason="")
    assert _refuse_unprovable_freshness(bound, decision) is decision
    current = SimpleNamespace(requested_freshness=None)
    source = RouteDecision(route_type="source", rewritten_query="", reason="")
    assert _refuse_unprovable_freshness(current, source) is source


@pytest.mark.asyncio
@pytest.mark.parametrize("owner", ["aggregate", "pocket"])
@pytest.mark.parametrize("target_state", ["bigquery", "local-missing", "local-incomplete"])
async def test_bug10485_target_identity_controls_every_preselect(owner, target_state, monkeypatch):
    """A foreign target stays eligible; proven local missing/schema failures do not."""
    from sqlalchemy.engine import make_url
    from sqlalchemy.ext.asyncio import AsyncSession
    from shared.db.models import DataTarget
    from src.routing import aggregate_matcher as am
    from conftest import make_agg_col, make_aggregate, make_bound_query, make_dimension, make_measure, pocket_columns

    empty = MagicMock()
    empty.all.return_value = []
    empty.scalar_one_or_none.return_value = None
    empty.scalars.return_value.all.return_value = []
    amount = make_measure("amount")
    bound = make_bound_query([make_dimension("tenant_id")], [amount])
    artifact = make_aggregate(["tenant_id"], [make_agg_col(amount)])
    db = MagicMock(spec=AsyncSession)
    async def base_execute(stmt, *args, **kwargs):
        return empty
    if owner == "pocket":
        from src.ir.logical_query import LogicalFilter
        bound.resolved_filters = [LogicalFilter("tenant_id", "eq", 12)]
        bound.logical_query.filters = bound.resolved_filters
        bound.logical_query.raw_query = "SELECT amount FROM sales WHERE tenant_id = 12"
        artifact.model_id = bound.model.id
        artifact.last_refresh_at = datetime.now(timezone.utc)
        artifact.query_fingerprint = bound.logical_query.query_fingerprint
        artifact.predicates = [SimpleNamespace(column_name="tenant_id", operator="eq", value_json={"value": 12})]
        artifact.__dict__.update(pocket_columns("tenant_id", "amount"))
        inventory = MagicMock()
        inventory.scalars.return_value.all.return_value = [artifact]
        async def base_execute(stmt, *args, **kwargs):
            return inventory
    artifact.target_id = "target-1"
    bound.model.project_id = "project-1"
    db.info = {}
    db.bind = SimpleNamespace(
        engine=SimpleNamespace(url=make_url("postgresql://metadata-host/metadata")),
    )
    db.begin_nested = MagicMock(return_value=AsyncMock())
    db.get.return_value = SimpleNamespace(
        id="connection-1", project_id="project-1", connection_type="bigquery" if target_state == "bigquery" else "postgresql",
        encrypted_credentials=None, config={"host": "metadata-host", "port": 5432, "database": "metadata"},
    )
    # A connection is read through its project (load_scoped_record).
    db.scalar = AsyncMock(return_value=db.get.return_value)
    async def execute(stmt, *args, **kwargs):
        if any(d.get("entity") is DataTarget for d in getattr(stmt, "column_descriptions", [])):
            result = MagicMock()
            result.scalar_one_or_none.return_value = SimpleNamespace(project_connection_id="connection-1")
            result.all.return_value = [(artifact.target_id, db.get.return_value)]
            return result
        if "information_schema" in str(stmt):
            result = MagicMock()
            from shared.saved_result_physical_probe import split_physical_table_name

            name = split_physical_table_name(
                artifact.physical_table_name, default_schema=artifact.target_schema,
            )
            result.all.return_value = (
                [(*name, "tenant_id")]
                if target_state == "local-incomplete" else []
            )
            return result
        return await base_execute(stmt, *args, **kwargs)
    db.execute = AsyncMock(side_effect=execute)
    if owner == "pocket":
        from test_pocket_matcher import _run
        result = await _run(bound, db)
        selected, reasons = result.pocket, [result.skipped_reason]
    else:
        monkeypatch.setattr(am, "load_active_aggregates", AsyncMock(return_value=[artifact]))
        monkeypatch.setattr(am, "_get_canonical_dims_cached", AsyncMock(return_value=[]))
        result = await am.find_best_aggregate(bound, db)
        selected, reasons = result.aggregate, result.skip_reasons
    assert (selected is artifact) is (target_state == "bigquery")
    if target_state != "bigquery":
        expected = "physical_identity_missing" if target_state == "local-missing" else "physical_schema_mismatch"
        assert expected in reasons
