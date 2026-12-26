"""A time comparison answered from governed parts: the parts and their proofs.

Bug-11028. The report cells and each member list of a time-comparison
statement are answered as governed queries of their own; the period
operations run over them in the working area. These tests bind real reports
over the period-member model (``period_members_fixture``) and check, statement
against statement, which reports may be composed, that the cells query written
from the report is today's cells statement, and that the composed statement
reads only the staged working tables. Numbers are proven on PostgreSQL in
``integration/test_period_members_known_answers_real_postgres.py``.
"""
from __future__ import annotations

import types
from contextlib import ExitStack
from unittest.mock import AsyncMock, patch

import pytest
import sqlglot
from sqlglot import exp

import period_members_fixture as fx
from conftest import attach_fixture_deployed_shape
from src.composition.complex_sql_split import SplitPart
from src.composition.period_parts import (
    PeriodPartsPlan,
    combine_is_exact,
    prove_cells,
    prove_members,
    render_combine,
    write_cells_statement,
)
from src.parsing.sql_parser import parse_sql_to_ir
from src.rewrite.period_composition import PeriodComposition
from src.rewrite.query_rewriter import _build_source_sql
from src.semantic.binder import bind_query_to_model


pytestmark = pytest.mark.asyncio


async def test_working_area_remeasures_after_a_failed_probe(monkeypatch):
    from contextlib import asynccontextmanager

    from shared.connection_behaviour import PROFILE_CONFIG_KEY
    from shared.db import runtime_workarea_contracts
    from src.api import period_parts_execution

    transactions = 0

    class Session:
        @asynccontextmanager
        async def begin_nested(self):
            yield

        async def execute(self, statement):
            if str(statement) == "SET TRANSACTION READ ONLY":
                return
            if transactions == 1:
                raise OSError("temporary connection failure")
            return types.SimpleNamespace(
                mappings=lambda: types.SimpleNamespace(all=lambda: [{"value": 1}]),
            )

    @asynccontextmanager
    async def session():
        nonlocal transactions
        transactions += 1
        yield Session()

    monkeypatch.setattr(
        runtime_workarea_contracts, "session_factory_or_default",
        AsyncMock(return_value=session),
    )
    monkeypatch.setattr(period_parts_execution, "_WORKING_AREA_PROFILE", None)
    failed = await period_parts_execution._working_area_connection()
    healed = await period_parts_execution._working_area_connection()
    repeated = await period_parts_execution._working_area_connection()

    assert all(value == "error:OSError" for value in failed.config[PROFILE_CONFIG_KEY]["results"].values())
    assert healed.config == repeated.config != failed.config
    assert transactions == 2


async def test_working_area_ignores_old_overflow_results_but_still_checks_text():
    from shared.connection_behaviour import PROFILE_CONFIG_KEY
    from src.api.period_parts_execution import _working_area_computes_like_source
    from test_cross_connection_parity import CASE_SENSITIVE, _conn

    source = _conn("source", {**CASE_SENSITIVE, "bigint_sum_overflow": "raises_on_overflow"})
    target = _conn("working-area", {**CASE_SENSITIVE, "bigint_sum_overflow": "9223372036854775808"})
    bound = types.SimpleNamespace(model=types.SimpleNamespace(id="model", project_id="project"))
    with (
        patch("src.api.routed_execution._resolve_query_source", new=AsyncMock(return_value="source")),
        patch("shared.connection_scope.resolve_endpoint_connection", new=AsyncMock(return_value=source)),
        patch("src.api.period_parts_execution._working_area_connection", new=AsyncMock(return_value=target)),
        patch("src.routing.cross_connection_parity.text_fields_used", return_value=[]),
        patch("src.routing.cross_connection_parity.own_collation_fields", new=AsyncMock(return_value=[])),
    ):
        assert await _working_area_computes_like_source(bound, None, None)
        target.config[PROFILE_CONFIG_KEY]["results"]["case_eq"] = "1"
        assert not await _working_area_computes_like_source(bound, None, None)


async def _render(raw: str, composition: PeriodComposition | None = None) -> str:
    """The source builder's canonical statement for ``raw`` over the fixture model."""
    model = types.SimpleNamespace(
        id="m1", slug="shop", display_name="shop", deployed_version_id="v1", project=None,
    )
    db = fx.FakeModelDB("s")
    with ExitStack() as stack:
        stack.enter_context(patch("src.semantic.binder._load_model", new=AsyncMock(return_value=model)))
        stack.enter_context(patch(
            "src.semantic.binder.resolve_deployed_shape", new=AsyncMock(return_value=fx._shape()),
        ))
        bound = await bind_query_to_model(parse_sql_to_ir(raw, "m1", protocol="jdbc"), AsyncMock())
    await attach_fixture_deployed_shape(bound, db)
    bound.deployed_shape.dimensions = fx.DIMENSIONS
    bound.deployed_shape.measures = fx.MEASURES
    bound.deployed_shape.hierarchy_rows = fx.HIERARCHIES
    return await _build_source_sql(
        bound, db, target_dialect="postgres", canonical=True, period_composition=composition,
    )


_BASES = {m.name.casefold(): next(b.name for b in fx.MEASURES if b.id == m.variant_of_measure_id)
          for m in fx.MEASURES if m.variant_kind}
_AGGREGATIONS = {m.name.casefold(): m.default_agg for m in fx.MEASURES}


async def _composed(raw: str):
    """Today's composed statement, its recorded parts and the proven cell columns."""
    composition = PeriodComposition()
    combine = await _render(raw, composition)
    cells = write_cells_statement(
        raw, dialect="postgres", bases=_BASES, aggregations=_AGGREGATIONS,
        lifted=composition.lifted, selected=composition.selected,
    )
    columns = prove_cells(composition, cells, await _render(cells.sql)) if cells else None
    return combine, composition, cells, columns


# The design's table of kinds that compose (exact operations only) and kinds
# that stay on the source (a division, a power or an average in the combine).
_SOURCE_ONLY = {"yoy_growth_pct", "pct_change", "cagr", "moving_avg_n"}


@pytest.mark.parametrize("kind", sorted(fx.KINDS))
async def test_a_kind_composes_only_when_its_operations_are_exact(kind):
    """Bug-11028: only a comparison whose combine is exact on every database composes."""
    fields = "ryear, rperiod, rweek" if kind in ("wtd", "prior_week") else "y, q, m, day"
    combine, composition, cells, columns = await _composed(
        f"SELECT {fields}, sales_{kind} FROM shop GROUP BY {fields}",
    )
    assert combine_is_exact(combine, composition) is (kind not in _SOURCE_ONLY)
    assert columns is not None, "the cells part written from the report is today's cells"
    assert set(columns) == set(composition.cells)


@pytest.mark.parametrize("equivalent_storage", [True, False])
async def test_source_comparison_reports_only_an_eligible_saved_cells_invalidation(
    equivalent_storage, monkeypatch,
):
    import src.api.governed_query as qr_governed_query

    from datetime import datetime, timezone

    from shared.source_updates import SourceInvalidation
    from src.api import routes
    from src.api import period_parts_execution as owner
    from src.ir.logical_query import BoundQuery, RouteDecision

    raw = "SELECT y, q, m, day, sales_prior_year FROM shop GROUP BY y, q, m, day"
    body = routes.ExecuteRequest(model_id="m1", raw_query=raw)
    measure = next(item for item in fx.MEASURES if item.name == "sales_prior_year")

    def preparation(logical_query, *args, **kwargs):
        return types.SimpleNamespace(
            logical_query=logical_query,
            bound=BoundQuery(
                logical_query=logical_query, model=types.SimpleNamespace(id="m1"), resolved_measures=[measure],
                resolved_dimensions=[], resolved_filters=[],
                deployed_shape=types.SimpleNamespace(measures=fx.MEASURES),
            ),
            persona=None, compiled_rls=None,
        )

    async def render(bound, *args, period_composition=None, **kwargs):
        return await _render(bound.logical_query.raw_query, period_composition)

    original = RouteDecision(route_type="source", rewritten_query=raw, reason="Live comparison", target_dialect="postgres")
    invalidation = SourceInvalidation(
        datetime(2026, 10, 2, tzinfo=timezone.utc), datetime(2026, 10, 1, tzinfo=timezone.utc),
    )
    cells = RouteDecision(
        route_type="source", rewritten_query=raw, reason="Expired cells", source_invalidation=invalidation,
    )
    parent = preparation(parse_sql_to_ir(raw, "m1", protocol="jdbc"))
    composition = PeriodComposition(capture_source=True)
    parent.bound.source_evidence.period_composition = composition
    await _render(raw, composition)

    async def route(part, part_body, *args, **kwargs):
        if part_body.force_route == "source":
            sql = await _render(part_body.raw_query)
            part.bound.source_evidence.canonical_sql = sqlglot.parse_one(
                sql, read="postgres",
            ).limit(part.logical_query.limit).sql(dialect="postgres")
            return original
        return cells

    monkeypatch.setattr(qr_governed_query, "_prepare_governed_query", AsyncMock(side_effect=preparation))
    monkeypatch.setattr(qr_governed_query, "_route_prepared_query", AsyncMock(side_effect=route))
    monkeypatch.setattr("src.execution.dispatcher.model_result_max_rows", AsyncMock(return_value=100_000))
    monkeypatch.setattr("src.rewrite.source_sql._build_source_sql", render)
    monkeypatch.setattr(owner, "_working_area_computes_like_source", AsyncMock(return_value=equivalent_storage))

    answer = await owner.answer_time_comparison_in_parts(
        body, parent, original, AsyncMock(),
        principal=None, current_user=None, service_scope_verified=False, persona_id=None,
        user_identity="reader", tenant_id="sales",
    )

    assert answer is None
    assert original.source_invalidation == (invalidation if equivalent_storage else None)


@pytest.mark.parametrize("raw", [
    "SELECT y, m, avg_sales_ytd FROM shop GROUP BY y, m",
    "SELECT y, m, customers_ytd FROM shop GROUP BY y, m",
    "SELECT y, m, sales_prior_year FROM shop GROUP BY y, m HAVING SUM(sales) > 1",
    "SELECT y, m, sales_prior_year / 2 AS half FROM shop GROUP BY y, m",
], ids=["average-base", "distinct-count-base", "having", "division"])
async def test_reports_the_working_area_cannot_compute_stay_on_the_source(raw):
    """Bug-11028: an average or distinct-count base, HAVING or a division is not composed."""
    try:
        combine, composition, cells, columns = await _composed(raw)
    except Exception:  # noqa: BLE001 - refused by today's builder: also not composed
        return
    assert not (combine_is_exact(combine, composition) and cells is not None and columns is not None)


async def test_cells_keep_the_report_conditions_and_drop_the_lifted_period_condition():
    """Bug-11028: the report's own condition stays on the cells; the asked period moves out."""
    _combine, composition, cells, columns = await _composed(
        "SELECT region, y, q, sales_lag FROM shop WHERE region = 'EU' AND y = 2021 "
        "GROUP BY region, y, q",
    )
    assert composition.lifted == {"y"} and columns is not None
    where = sqlglot.parse_one(cells.sql, read="postgres").args["where"].sql()
    assert "region" in where and "y" not in where.replace("region", "")


async def test_a_period_chosen_only_by_a_filter_joins_the_cells_grouping():
    """Bug-11028: a slicer period is grouped in the cells, as today's cells group it."""
    _combine, composition, cells, columns = await _composed(
        "SELECT y, sales_prior_year FROM shop WHERE m = 3 GROUP BY y",
    )
    assert composition.selected == {"m"} and columns is not None
    group = sqlglot.parse_one(cells.sql, read="postgres").args["group"]
    assert {node.name for node in group.expressions} == {"y", "m"}


async def test_member_part_renders_the_member_statement_today_reads():
    """Bug-11028: each member list, asked as a query of its own, is today's member statement."""
    _combine, composition, _cells, _columns = await _composed(
        "SELECT y, m, sales_prior_year FROM shop GROUP BY y, m",
    )
    for member in composition.members.values():
        assert prove_members(member.rows_sql, await _render(member.model_sql))
        assert not prove_members(member.rows_sql, await _render(
            member.model_sql.replace("GROUP BY", "WHERE region = 'EU' GROUP BY"),
        ))


async def test_composed_statement_reads_only_the_staged_working_tables():
    """Bug-11028: after staging, no source table is read and the answer is bounded."""
    combine, composition, cells, columns = await _composed(
        "SELECT y, m, sales_prior_year FROM shop GROUP BY y, m",
    )
    members = tuple(
        (SplitPart(sql=m.model_sql, output_names=m.fields, aggregates=(None,) * len(m.fields)), m.relation)
        for m in composition.members.values()
    )
    plan = PeriodPartsPlan(cells=cells, cell_columns=columns, members=members, combine_sql=combine)
    relations = ["cells_rel", *(f"member_rel_{i}" for i in range(len(members)))]
    rendered = sqlglot.parse_one(render_combine(plan, relations, 7, schema="workarea"), read="postgres")
    assert {(t.text("db"), t.name) for t in rendered.find_all(exp.Table)} == {
        ("workarea", name) for name in relations
    }
    assert rendered.args["limit"].expression.this == "7"
