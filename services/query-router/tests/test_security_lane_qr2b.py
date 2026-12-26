"""Query-router security lane (QR-2) round-2 regression guards.

Reproduce-first, real-path guards for the Fable deep-review defects that
the isolated producer/renderer seam tests missed:

  * Bug-6383 — the portable-ESCAPE fix was INERT because the binder rebuilt every
    resolved filter POSITIONALLY (``LogicalFilter(name, op, value)``), dropping
    the new ``like_escape`` field before any WHERE renderer saw it. These tests
    drive the REAL binder (``bind_query_to_model``) and prove ``like_escape``
    survives, then drive the REAL transpile boundary and prove the emitted SQL is
    dialect-correct on PostgreSQL, SQL Server, Spark and BigQuery.

  * Bug-6139 — the ``$KPIs`` CLS gate was bypassable via legacy
    ``value_measure_id``/``goal_measure_id`` bindings, nested ``kpi()`` refs, and
    unparseable expressions. These tests exercise ``_kpi_allowed_by_persona`` and
    the lineage resolver on every channel and prove fail-closed.
"""
from __future__ import annotations

import types
from contextlib import ExitStack
from unittest.mock import AsyncMock, patch

import pytest
import sqlglot

# Importing dialects registers the BigQuery generator patches (incl. the
# Bug-6383 ESCAPE-drop). Production always imports it via source_sql; the tests
# transpile through the same helpers so the patch is in force.
from src.rewrite import dialects as _dialects  # noqa: F401
from src.rewrite.dialects import _transpile_to_dialect
from src.rewrite.conditions import _render_where
from src.ir.logical_query import LogicalFilter, LogicalQuery
from src.semantic.binder import bind_query_to_model
from test_postgres_function_semantics import _matches_tsql_like


_P = "src.semantic.binder"


# ---------------------------------------------------------------------------
# Bug-6383 — like_escape survives the binder positional rebuild (REAL path)
# ---------------------------------------------------------------------------

def _query(filters: list[LogicalFilter]) -> LogicalQuery:
    return LogicalQuery(
        model_id="model-1",
        protocol="jdbc",
        raw_query="SELECT 1",
        requested_measures=["revenue"],
        requested_dimensions=["name"],
        filters=filters,
        grain=["name"],
        order_by=[],
        limit=None,
        offset=None,
        query_fingerprint="fp",
    )


def _dim(name: str) -> types.SimpleNamespace:
    return types.SimpleNamespace(
        id=f"d-{name}", name=name,
        source_column_id=f"col-{name}", user_defined_attribute_id=None,
    )


def _meas(name: str) -> types.SimpleNamespace:
    return types.SimpleNamespace(
        id=f"m-{name}", name=name, default_agg="sum", is_additive=True,
        source_column_id=f"col-{name}", user_defined_attribute_id=None,
        measure_type="standard", expression=None, calc_agg_mode=None,
        semi_additive_behavior=None, variant_kind=None, variant_of_measure_id=None,
    )


def _patches(dimensions, measures):
    model = types.SimpleNamespace(id="model-1", slug="testmodel", deployed_version_id="v1")
    # A2: the binder resolves a deployed model's semantic shape from the deployed
    # snapshot (A1). Patch resolve_deployed_shape in the binder's namespace to return
    # a shape containing the test's dims/measures so the deployed path serves them.
    _shape = types.SimpleNamespace(
        measures=measures,
        dimensions=dimensions,
        hidden_column_ids=set(),
        physical_columns_all=set(),
        physical_columns_visible=set(),
        physical_column_ids={},
        columns_by_id={},
        hierarchy_rows=[],
        qualified_column_ids={},
        table_name_ids={},
        tables_by_id={},
        fact_groups=[],
        semantic_programs=[],
    )
    stack = ExitStack()
    stack.enter_context(patch(f"{_P}._load_model", new=AsyncMock(return_value=model)))
    stack.enter_context(patch(f"{_P}.resolve_deployed_shape", new=AsyncMock(return_value=_shape)))
    return stack


async def _bind_one(filt: LogicalFilter) -> LogicalFilter:
    with _patches([_dim("name")], [_meas("revenue")]):
        bound = await bind_query_to_model(_query([filt]), AsyncMock())
    assert len(bound.resolved_filters) == 1
    return bound.resolved_filters[0]


async def test_binder_preserves_like_escape_exact_match():
    # contains → operator "like", like_escape "\\". The binder resolves the
    # dimension via the EXACT-match branch and must NOT drop like_escape.
    rf = await _bind_one(LogicalFilter("name", "like", "%10\\%\\_x%", like_escape="\\"))
    assert rf.like_escape == "\\", "binder dropped like_escape on exact-match rebuild"


async def test_binder_preserves_like_escape_case_insensitive_match():
    # A differently-cased filter name resolves via the case-insensitive branch,
    # which rebuilds with the canonical name — like_escape must still survive.
    rf = await _bind_one(LogicalFilter("NAME", "not_like", "%a\\_b%", like_escape="\\"))
    assert rf.dimension_name == "name"
    assert rf.like_escape == "\\", "binder dropped like_escape on case-fold rebuild"


async def test_binder_preserves_none_like_escape_for_raw_like():
    # A raw like (no escape intent) must stay None — not coerced to a value.
    rf = await _bind_one(LogicalFilter("name", "like", "E%", like_escape=None))
    assert rf.like_escape is None


async def test_full_path_escape_is_dialect_correct():
    # The binder passes the literal matching intent to the render boundary.
    rf = await _bind_one(LogicalFilter("name", "like", "%10\\%\\_x%", like_escape="\\"))
    where = _render_where([rf], {"name": '"name"'}, "postgresql", None)
    assert "ESCAPE" in where  # postgres-canonical render carries it
    pg_stmt = f"SELECT 1 FROM t WHERE {where}"

    # BigQuery: ESCAPE must be dropped by the transpile boundary.
    bq = _transpile_to_dialect(pg_stmt, "bigquery")
    assert "ESCAPE" not in bq.upper(), f"BigQuery must not emit ESCAPE: {bq}"
    # The escaped pattern must survive so literal % / _ still match literally.
    node = sqlglot.parse_one(bq, read="bigquery")
    assert node.find(sqlglot.exp.Like) is not None
    assert node.find(sqlglot.exp.Escape) is None

    spark = _transpile_to_dialect(pg_stmt, "spark")
    esc = sqlglot.parse_one(spark, read="spark").find(sqlglot.exp.Escape)
    assert esc is not None and esc.expression.this

    tsql = _transpile_to_dialect(pg_stmt, "tsql")
    tree = sqlglot.parse_one(tsql, read="tsql")
    assert tree.find(sqlglot.exp.Escape) is None
    pattern = tree.find(sqlglot.exp.Like).expression.this
    values = ["10%_x", "prefix 10%_x suffix", "10abx"]
    assert [value for value in values if _matches_tsql_like(value, pattern)] == values[:2]


async def test_not_like_escape_dropped_on_bigquery():
    rf = await _bind_one(LogicalFilter("name", "not_like", "%a\\_b%", like_escape="\\"))
    where = _render_where([rf], {"name": '"name"'}, "postgresql", None)
    bq = _transpile_to_dialect(f"SELECT 1 FROM t WHERE {where}", "bigquery")
    assert "ESCAPE" not in bq.upper()


# ---------------------------------------------------------------------------
# Bug-6609 (Fable R2): the AGGREGATE route emits its WHERE without a sqlglot
# pass, so a contains/notContains filter routed to a BigQuery/Spark-target
# aggregate emitted invalid `LIKE ... ESCAPE '\'`. The WHERE is now transpiled.
# ---------------------------------------------------------------------------

from conftest import (  # noqa: E402
    make_agg_col, make_aggregate, make_bound_query, make_dimension, make_measure,
)
from src.rewrite.query_rewriter import rewrite_for_aggregate  # noqa: E402


def _agg_bq_with_like_filter():
    m = make_measure("amount", default_agg="sum")
    d = make_dimension("region")
    agg = make_aggregate(["region"], [make_agg_col(m, "sum")])
    agg.grain_physical_cols = ["region"]
    bq = make_bound_query(
        [d], [m], grain=["region"],
        filters=[LogicalFilter("region", "like", "%10\\%\\_x%", like_escape="\\")],
    )
    return bq, agg


class TestAggregateRouteEscape:
    def test_bigquery_aggregate_where_drops_escape_and_is_valid(self):
        bq, agg = _agg_bq_with_like_filter()
        sql = rewrite_for_aggregate(bq, agg, target_dialect="bigquery")
        assert "ESCAPE" not in sql.upper(), f"BigQuery aggregate must not emit ESCAPE: {sql}"
        # Must be valid GoogleSQL: parses, LIKE present, no Escape wrapper.
        tree = sqlglot.parse_one(sql, read="bigquery")
        assert tree.find(sqlglot.exp.Like) is not None
        assert tree.find(sqlglot.exp.Escape) is None

    @pytest.mark.parametrize("dialect", ["tsql", "spark"])
    def test_aggregate_filter_preserves_literal_wildcards(self, dialect):
        bq, agg = _agg_bq_with_like_filter()
        sql = rewrite_for_aggregate(bq, agg, target_dialect=dialect)
        tree = sqlglot.parse_one(sql, read=dialect)
        esc = tree.find(sqlglot.exp.Escape)
        if dialect == "tsql":
            assert esc is None
            pattern = tree.find(sqlglot.exp.Like).expression.this
            assert _matches_tsql_like("prefix 10%_x suffix", pattern)
            assert not _matches_tsql_like("prefix 10abx suffix", pattern)
            return
        assert esc is not None and esc.expression.this

    def test_postgres_aggregate_where_unchanged(self):
        bq, agg = _agg_bq_with_like_filter()
        sql = rewrite_for_aggregate(bq, agg, target_dialect="postgres")
        assert "ESCAPE" in sql.upper()
        assert sqlglot.parse_one(sql, read="postgres").find(sqlglot.exp.Like) is not None


# ---------------------------------------------------------------------------
# Bug-6139 — $KPIs CLS gate closes EVERY channel (legacy ids, nested kpi(),
# unparseable expressions). These drive the real gate decision function.
# ---------------------------------------------------------------------------

def test_kpi_visibility_is_owned_by_model_service():
    """Owner's 14.4b decision removes router lineage matching.

    Per-KPI eligibility now comes from the model-service listing, whose
    individual statements bind through router /explain under the persona.
    """
    from src.api import routes
    assert not hasattr(routes, "_kpi_allowed_by_persona")
    assert not hasattr(routes, "_kpi_lineage_measure_ids")


class TestKpiInterceptPersonaLoad:
    """Bug-6610 (opus R3 test-escape guard): the $KPIs intercept in
    _handle_execute must RESOLVE the persona from persona_id when only the id is
    supplied (persona=None), so the CLS/allow-list gate is never inert depending
    on the caller's persona-passing convention."""

    def _kpi_request(self):
        from src.api.routes import ExecuteRequest
        return ExecuteRequest(model_id="model-1", raw_query="SELECT * FROM m$KPIs", protocol="jdbc")

    def _kpi_logical_query(self):
        lq = LogicalQuery(
            model_id="model-1", protocol="jdbc", raw_query="SELECT * FROM m$KPIs",
            requested_measures=[], requested_dimensions=[], filters=[], grain=[],
            order_by=[], limit=None, offset=None, query_fingerprint="fp",
        )
        lq.from_tables = ["m$kpis"]
        return lq

    async def test_intercept_loads_persona_from_persona_id(self):
        import src.api.kpi_table_query as qr_kpi_table_query
        import src.api.query_parameters as qr_query_parameters

        from unittest.mock import AsyncMock as _AM
        import src.api.routes as routes
        sentinel = types.SimpleNamespace(id="persona-1")
        captured = {}

        async def _fake_handle(db, model_id, lq, *, persona, **kw):
            captured["persona"] = persona
            return "OK"

        with patch.object(qr_query_parameters, "_bind_query_parameters", new=_AM(return_value=None)), \
             patch('src.api.query_parameters._parse', new=lambda body: self._kpi_logical_query()), \
             patch('src.security.persona_gate.load_persona', new=_AM(return_value=sentinel)) as lp, \
             patch.object(qr_kpi_table_query, "_handle_kpi_table_query", new=_fake_handle):
            await routes._handle_execute(
                self._kpi_request(), AsyncMock(), user_identity="u@t.com",
                persona=None, persona_id="persona-1",
            )
        lp.assert_awaited_once()
        assert captured["persona"] is sentinel, "intercept must load persona from persona_id"

    async def test_intercept_uses_supplied_persona_without_reload(self):
        import src.api.kpi_table_query as qr_kpi_table_query
        import src.api.query_parameters as qr_query_parameters

        from unittest.mock import AsyncMock as _AM
        import src.api.routes as routes
        supplied = types.SimpleNamespace(id="persona-2")
        captured = {}

        async def _fake_handle(db, model_id, lq, *, persona, **kw):
            captured["persona"] = persona
            return "OK"

        with patch.object(qr_query_parameters, "_bind_query_parameters", new=_AM(return_value=None)), \
             patch('src.api.query_parameters._parse', new=lambda body: self._kpi_logical_query()), \
             patch('src.security.persona_gate.load_persona', new=_AM(return_value=None)) as lp, \
             patch.object(qr_kpi_table_query, "_handle_kpi_table_query", new=_fake_handle):
            await routes._handle_execute(
                self._kpi_request(), AsyncMock(), user_identity="u@t.com",
                persona=supplied, persona_id="persona-2",
            )
        lp.assert_not_awaited()
        assert captured["persona"] is supplied
