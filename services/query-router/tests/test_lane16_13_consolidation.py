"""Lane 16.13: shared aggregate policies and Named List observations."""
from __future__ import annotations

from statistics import median
from time import perf_counter_ns
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import HTTPException

from src.api import routes
from src.params.named_list_resolver import _ResolvedList
from src.rewrite.bare_aggregate import is_bare_aggregate

import src.api.query_execution as qr_query_execution


@pytest.mark.parametrize(
    "raw, expected",
    [
        ("SUM(amount)", True),
        ("COUNT(DISTINCT amount)", True),
        ("ROUND(SUM(amount), 2)", False),
        ("SUM(amount) * 100", False),
        ("SUM(", True),  # source rewrite's existing parse-failure fallback
    ],
)
def test_source_aggregate_shape_policy(raw, expected):
    assert is_bare_aggregate(raw, parse_error_is_bare=True) is expected


@pytest.mark.parametrize(
    "raw, func, expected",
    [
        ("SUM(amount)", "sum", True),
        ("SUM(orders.amount)", "sum", True),
        ("COUNT(DISTINCT amount)", "count_distinct", True),
        ("COUNT(DISTINCT orders.amount)", "count_distinct", True),
        ("COUNT(DISTINCT orders.amount)", "count", False),
        ("ROUND(SUM(amount), 2)", "sum", False),
        ("SUM(other_amount)", "sum", False),
    ],
)
def test_exact_read_bound_aggregate_shape_policy(raw, func, expected):
    assert is_bare_aggregate(
        raw, bound_function=func, bound_column="amount",
    ) is expected


@pytest.mark.parametrize(
    "raw, expected",
    [
        ("SUM(amount) AS total", True),
        ("COUNT(DISTINCT amount)", True),
        ("SUM(DISTINCT amount)", True),  # separate composition refusal owns it
        ("SUM(amount + 1)", False),
        ("ROUND(SUM(amount), 2)", False),
    ],
)
def test_composition_single_column_aggregate_shape_policy(raw, expected):
    assert is_bare_aggregate(raw, require_column=True) is expected


def _dynamic_list(name: str) -> _ResolvedList:
    return _ResolvedList(
        name=name, data_type="string", members=["stored"],
        list_type="sql_fixed", builder_type="topN",
        refresh_context={
            "principal_id": "author@example.test", "persona_id": None,
            "bypass_row_security": True,
            "probe_sql": 'SELECT "region" FROM "modely"',
        },
    )


@pytest.mark.asyncio
async def test_dynamic_named_list_reentry_count_and_in_process_latency():
    """One governed execute re-entry per distinct dynamic list in a request."""
    query = 'SELECT "region" FROM "modely" WHERE "region" IN (@Top)'
    lists = {"@top": _dynamic_list("Top"), "@other": _dynamic_list("Other")}

    async def governed_result(*args, **kwargs):
        return SimpleNamespace(rows=[{"region": "live"}])

    cases = [
        ("one list", query, ["Top"], 1),
        ("same list twice", query + ' OR "region" IN (@Top)', ["Top"], 1),
        ("two lists", query + ' OR "region" IN (@Other)', ["Top", "Other"], 2),
    ]
    for label, sql, names, expected_count in cases:
        elapsed_ms = []
        for _ in range(31):
            body = routes.ExecuteRequest(model_id="model", raw_query=sql)
            with patch.object(qr_query_execution, "_handle_execute", new=AsyncMock(side_effect=governed_result)) as run:
                start = perf_counter_ns()
                result = await routes._named_list_member_overrides(
                    body, AsyncMock(), named_lists=lists,
                    persona=None, persona_id=None, principal=None,
                    user_identity="viewer@example.test", tenant_id="tenant",
                )
                elapsed_ms.append((perf_counter_ns() - start) / 1_000_000)
                assert run.await_count == expected_count
                assert result == {f"@{name.lower()}": ["live"] for name in names}
        print(
            f"named-list {label}: "
            f"{expected_count} governed execute re-entries; "
            f"in-process median {median(elapsed_ms):.3f} ms / 31 runs"
        )


@pytest.mark.asyncio
async def test_explain_refuses_dynamic_list_without_executing():
    body = routes.ExecuteRequest(
        model_id="model",
        raw_query='SELECT "region" FROM "modely" WHERE "region" IN (@Top)',
    )
    authority = SimpleNamespace(model_parameter_names=[], model_parameters=[])
    with (
        patch('src.api.query_parameters._resolve_parameter_authority', new=AsyncMock(return_value=(routes.SnapshotAuthority.DEPLOYED, authority))),
        patch('src.params.named_list_resolver.load_named_lists', new=AsyncMock(return_value={'@top': _dynamic_list('Top')})),
        # The caller may use the list; Explain still must not evaluate it.
        patch('src.api.query_parameters.bind_referenced_named_lists', new=AsyncMock(return_value={'@top': _dynamic_list('Top')})),
        patch.object(qr_query_execution, "_handle_execute", new=AsyncMock()) as execute,
    ):
        with pytest.raises(HTTPException) as exc:
            await routes._handle_explain(body, AsyncMock())
    assert exc.value.status_code == 400
    assert "cannot be planned for you" in exc.value.detail
    assert "evaluated for you only when the query actually runs" in exc.value.detail
    execute.assert_not_awaited()
