"""A time-variant measure with no period in the grain is a typed outcome (Bug-10945).

A prior-year figure has no value at a grand total, or at a subtotal above the
time level. The rewrite reports that as ``MeasureUndefinedAtGrainError`` naming
the measures, and ``/execute`` answers 422 with ``error_type:
measure_undefined_at_grain`` and the same message as before. The XMLA gateway
reads the type to leave those cells empty; a SQL client still receives the
refusal text.
"""
from __future__ import annotations

import types
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from uuid import NAMESPACE_URL, UUID, uuid5
from fastapi import HTTPException

from conftest import attach_fixture_deployed_shape

from src.ir.logical_query import (
    BoundQuery,
    LogicalQuery,
    MeasureUndefinedAtGrainError,
    SemanticBindingError,
)
from label_ids import label_id

pytestmark = pytest.mark.unit

_MODEL_ID, _VERSION_ID, _TABLE_ID, _SOURCE_ID, _REVENUE_COLUMN_ID, _DATE_COLUMN_ID, _COUNTRY_COLUMN_ID = (
    UUID(int=n) for n in range(109450, 109457)
)

# Plain language for every channel: it names the measures and says what to
# add. No modelling terms ("time variant", "query grain").
_MESSAGE = (
    "Time-comparison measures 'Revenue prior_year', 'Revenue ytd' need a date "
    "field on the report. Add a period of their date (for example the year or "
    "the month) to the report."
)


def _measure(name: str, variant_kind: str | None):
    return types.SimpleNamespace(
        id=uuid5(NAMESPACE_URL, f"undefined-measure/{name}"),
        name=name,
        default_agg="sum",
        is_additive=True,
        measure_type="standard",
        expression=None,
        calc_agg_mode=None,
        semi_additive_behavior=None,
        variant_kind=variant_kind,
        variant_n=None,
        source_column_id=label_id("col-revenue"),
        user_defined_attribute_id=None,
        calendar_model_table_id=None,
        hierarchy_id=None,
        resolved_filters=[],
        # The figure's date is its default date dimension, the business date.
        # It has one, so "no period on the report" is the only thing missing.
        variant_of_measure_id=None,
        date_dimension_column_id=label_id("col-business-date") if variant_kind else None,
        date_dimension_uda_id=None,
    )


def _dimension(name: str, *, time: bool):
    return types.SimpleNamespace(
        id=label_id(f"dim-{name}"),
        name=name,
        source_column_id=label_id("col-business-date") if time else label_id("col-country"),
        user_defined_attribute_id=None,
        calc_expression=None,
        dimension_kind="time" if time else "standard",
        is_time_dim=time,
        time_grain="day" if time else None,
        hierarchy_id=None,
    )


def _bound(measures, dimensions) -> BoundQuery:
    model = types.SimpleNamespace(
        id=label_id("m-1"), slug="testmodel", display_name="Test Model",
        deployed_version_id="v1",
    )
    names = [d.name for d in dimensions]
    # The statement as a client writes it: the router re-reads it for sorts.
    fields = ", ".join(f'"{name}"' for name in [*names, *(m.name for m in measures)])
    group_by = f" GROUP BY {', '.join(names)}" if names else ""
    lq = LogicalQuery(
        model_id=label_id("m-1"),
        protocol="jdbc",
        raw_query=f"SELECT {fields} FROM testmodel{group_by}",
        requested_measures=[m.name for m in measures],
        requested_dimensions=names,
        filters=[],
        grain=names,
        order_by=[],
        limit=None,
        offset=None,
        query_fingerprint="bug10945",
    )
    return BoundQuery(
        logical_query=lq,
        model=model,
        resolved_measures=list(measures),
        resolved_dimensions=list(dimensions),
        resolved_filters=[],
        resolved_dimensions_by_name={d.name: d for d in dimensions},
    )


def _db() -> AsyncMock:
    columns = [
        types.SimpleNamespace(
            id=label_id("col-revenue"), column_name="revenue_amount",
            model_table_id=label_id("tbl-sales"), data_type="numeric",
        ),
        types.SimpleNamespace(
            id=label_id("col-business-date"), column_name="sale_date",
            model_table_id=label_id("tbl-sales"), data_type="date",
        ),
        types.SimpleNamespace(
            id=label_id("col-country"), column_name="country",
            model_table_id=label_id("tbl-sales"), data_type="text",
        ),
    ]
    table = types.SimpleNamespace(
        id=label_id("tbl-sales"), physical_name="demo.sales", alias="base",
        table_type="fact", source_id=label_id("src-1"),
    )

    async def _execute(stmt):
        text = str(stmt).lower()
        result = MagicMock()
        if "model_column" in text:
            result.scalars.return_value.all.return_value = columns
        elif "model_table" in text:
            result.scalars.return_value.all.return_value = [table]
        else:
            result.scalars.return_value.all.return_value = []
            result.scalar_one_or_none.return_value = None
            result.all.return_value = []
            result.first.return_value = None
        return result

    db = AsyncMock()
    db.execute = AsyncMock(side_effect=_execute)
    db.get = AsyncMock(return_value=None)
    return db


@pytest.mark.asyncio
@pytest.mark.parametrize("dimensions", [[], [_dimension("country", time=False)]])
async def test_period_variant_without_a_period_names_the_measures(dimensions):
    """Grand total, and a subtotal above the time level: only the period
    figures are named, never the ordinary measure beside them."""
    from src.rewrite.query_rewriter import rewrite_for_source

    bound = _bound(
        [
            _measure("Revenue", None),
            _measure("Revenue prior_year", "prior_year"),
            _measure("Revenue ytd", "ytd"),
        ],
        dimensions,
    )
    db = _db()
    await attach_fixture_deployed_shape(bound, db)

    with pytest.raises(MeasureUndefinedAtGrainError) as raised:
        await rewrite_for_source(bound, db)

    assert raised.value.measures == ("Revenue prior_year", "Revenue ytd")
    assert str(raised.value) == _MESSAGE
    # The typed cause a caller decides on: no period on the report at all.
    assert raised.value.cause == MeasureUndefinedAtGrainError.NO_PERIOD
    # Callers that catch the binding error (explain, validate, SQL clients)
    # keep the behaviour they had.
    assert isinstance(raised.value, SemanticBindingError)


@pytest.mark.asyncio
async def test_execute_reports_the_typed_outcome_with_the_same_message():
    from src.api import routes

    preparation = types.SimpleNamespace(
        bound=_bound([_measure("Revenue prior_year", "prior_year")], []),
        persona=None,
        compiled_rls=None,
    )
    body = types.SimpleNamespace(force_route=None)
    with patch('src.routing.router.route_query', AsyncMock(side_effect=MeasureUndefinedAtGrainError(_MESSAGE, ['Revenue prior_year'], cause=MeasureUndefinedAtGrainError.NO_PERIOD))):
        with pytest.raises(HTTPException) as raised:
            await routes._route_prepared_query(
                preparation, body, AsyncMock(),
                principal=None, user_identity="u", tenant_id="t",
            )

    assert raised.value.status_code == 422
    assert raised.value.detail == {
        "message": _MESSAGE,
        "error_type": "measure_undefined_at_grain",
        "measures": ["Revenue prior_year"],
        "cause": "no_period_on_report",
    }


@pytest.mark.asyncio
async def test_an_ordinary_binding_refusal_stays_untyped():
    """Only the undefined-at-grain outcome is typed; any other refusal from
    routing keeps the plain 422 text a caller must treat as a failure."""
    from src.api import routes

    preparation = types.SimpleNamespace(
        bound=_bound([_measure("Revenue", None)], []),
        persona=None,
        compiled_rls=None,
    )
    body = types.SimpleNamespace(force_route=None)
    with patch('src.routing.router.route_query', AsyncMock(side_effect=SemanticBindingError('Unknown measure: X'))):
        with pytest.raises(HTTPException) as raised:
            await routes._route_prepared_query(
                preparation, body, AsyncMock(),
                principal=None, user_identity="u", tenant_id="t",
            )

    assert raised.value.status_code == 422
    assert raised.value.detail == "Unknown measure: X"


@pytest.mark.asyncio
async def test_an_internal_planning_failure_does_not_reach_the_caller_verbatim():
    """A plain ValueError from routing/rewrite can quote physical names; the
    caller gets the fixed planning message and the cause is recorded."""
    from src.api import routes

    preparation = types.SimpleNamespace(
        bound=_bound([_measure("Revenue", None)], []),
        persona=None,
        compiled_rls=None,
    )
    body = types.SimpleNamespace(force_route=None, client_kind=None)
    internal = 'Unsupported filter operator \'~\' on "hr_raw"."salary_band"'
    log_failure = AsyncMock()
    with patch('src.routing.router.route_query', AsyncMock(side_effect=ValueError(internal))), \
            patch('src.api.query_failure_log._log_query_failure', log_failure):
        with pytest.raises(HTTPException) as raised:
            await routes._route_prepared_query(
                preparation, body, AsyncMock(),
                principal=None, user_identity="u", tenant_id="t",
            )

    assert raised.value.status_code == 422
    assert raised.value.detail == routes._QUERY_PLANNING_FAILED_DETAIL
    assert "salary_band" not in str(raised.value.detail)
    assert internal in log_failure.await_args.args


def test_the_outcome_must_state_one_of_its_known_causes():
    with pytest.raises(ValueError, match="Unknown cause"):
        MeasureUndefinedAtGrainError("m", ["x"], cause="something else")
    with pytest.raises(TypeError):
        MeasureUndefinedAtGrainError("m", ["x"])  # type: ignore[call-arg]
