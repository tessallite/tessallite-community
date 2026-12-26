"""Bug-987: the percentile exactness gate must key on the aggregate's SOURCE
dialect (where the quantile column was computed), not the target table dialect.
"""
from __future__ import annotations

import types
from unittest.mock import AsyncMock, patch

import pytest

from shared.aggregate_quantiles import (
    aggregate_sql,
    quantile_materialization_is_exact,
)


@pytest.mark.parametrize(
    ("token", "expected"),
    [
        ("p50", 'PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY "latency")'),
        ("p25", 'PERCENTILE_CONT(0.25) WITHIN GROUP (ORDER BY "latency")'),
        ("median", 'PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY "latency")'),
        ("average", 'AVG("latency")'),
        ("avg", 'AVG("latency")'),
    ],
)
def test_shared_aggregate_renderer_preserves_exact_percentiles_and_legacy_aliases(token, expected):
    assert aggregate_sql(token, '"latency"') == expected
    assert "APPROX" not in aggregate_sql(token, '"latency"')


@pytest.mark.parametrize(
    ("source_type", "target_type", "declined"),
    [
        ("bigquery", "postgresql", True),
        ("postgresql", "postgresql", False),
        ("hadoop_spark", "postgresql", True),
        ("hadoop_spark", "hadoop_spark", False),
        (None, "postgresql", True),
    ],
)
async def test_stored_percentile_requires_exact_source_and_target(source_type, target_type, declined):
    """Bug-987, Bug-6095: only a proven dialect pair may serve stored percentiles."""
    from src.routing.aggregate_matcher import AggregateSkipReason
    from src.routing.router import _check_aggregate_connection

    source = types.SimpleNamespace(connection_type=source_type) if source_type else None
    target = types.SimpleNamespace(connection_type=target_type)
    bound = types.SimpleNamespace(quantile_requests=["bound percentile"])
    with (
        patch("src.routing.cross_connection_parity.artifact_connections", AsyncMock(return_value=(source, target))),
        patch("src.routing.cross_connection_parity.parity_refusal", AsyncMock(return_value=None)),
    ):
        _, _, reason, code = await _check_aggregate_connection(bound, object(), AsyncMock(), "postgres")
    assert (reason is not None) is declined
    if source_type is None:
        assert code == AggregateSkipReason.CONNECTION_BEHAVIOUR_DIFFERS
    else:
        assert code == (AggregateSkipReason.QUANTILE_PROOF_FAILED if declined else None)


def test_unresolved_source_gate_fails_closed():
    # Bug-6095: when the SOURCE dialect is unresolved (None), the exactness gate
    # must NOT fall open to the target dialect. quantile_materialization_is_exact
    # must return False for a None source even against an exact target, so the
    # router routes the exact-semantics percentile query to source.
    assert not quantile_materialization_is_exact(None, "postgresql")
    assert not quantile_materialization_is_exact(None, "bigquery")
    assert not quantile_materialization_is_exact(None, None)
