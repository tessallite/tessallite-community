"""Bug-11251 (external review MO round 3, F3): a compound sort expression that
references a selected measure by its SEMANTIC name — when the statement aliases
the output differently — must resolve to the group's value of the measure, not
to the output alias.

Witness::

    SELECT region, SUM(sales) AS total FROM shop
    GROUP BY region ORDER BY COALESCE(sales, 0) DESC LIMIT 1

The source renderer's output-expression map is keyed by the rendered alias
(``total``), so ``sales`` missed it; ``field_expr_by_name`` then returned the
output alias and the renderer emitted ``COALESCE("total", 0)`` — an output
alias used inside an ORDER BY expression, which PostgreSQL rejects. The grouped
measure resolver (the correct value) was never consulted.

The alias itself keeps the existing full-expression expansion:
``COALESCE(total, 0)`` expands to the complete rendered expression.

Run from tessallite/services/query-router/:
    pytest tests/test_bug_11251_source_compound_sort_alias.py -v
"""
from __future__ import annotations

import types
from contextlib import ExitStack
from unittest.mock import AsyncMock, patch

import pytest

from conftest import attach_fixture_deployed_shape
from result_fakes import ScalarResult

from shared.db.models import (
    DataSource,
    Join,
    Measure,
    ModelColumn,
    ModelTable,
    UserDefinedAttribute,
)
from src.parsing.sql_parser import parse_sql_to_ir
from src.rewrite.query_rewriter import _build_source_sql
from src.semantic.binder import bind_query_to_model
from label_ids import label_id

pytestmark = pytest.mark.unit

COL_REGION = label_id("c-region")
COL_SALES = label_id("c-sales")


def _model():
    return types.SimpleNamespace(
        id=label_id("m1"), slug="shop", display_name="shop",
        deployed_version_id="v1", project=None,
    )


REGION = types.SimpleNamespace(
    id=label_id("d-region"), model_id=label_id("m1"), name="region", display_name="region",
    source_column_id=COL_REGION, user_defined_attribute_id=None,
)
SALES = types.SimpleNamespace(
    id=label_id("m-sales"), model_id=label_id("m1"), name="sales", display_name="sales",
    measure_type="standard", default_agg="sum", is_additive=True,
    source_column_id=COL_SALES, user_defined_attribute_id=None,
    expression=None, calc_agg_mode=None, variant_kind=None,
    variant_of_measure_id=None, variant_n=None, is_invalid=False,
    invalid_reason=None, semi_additive_behavior=None,
)


def _binder_patches():
    from src.semantic.snapshot_resolver import DeployedShape

    shape = DeployedShape(
        measures=[SALES],
        dimensions=[REGION],
        hidden_column_ids=set(),
        physical_columns_all={"region", "sales"},
        physical_columns_visible={"region", "sales"},
        hierarchy_rows=[],
        columns_by_id={
            COL_REGION: {"id": COL_REGION, "column_name": "region", "data_type": "text"},
            COL_SALES: {"id": COL_SALES, "column_name": "sales", "data_type": "numeric"},
        },
    )
    stack = ExitStack()
    stack.enter_context(patch(
        "src.semantic.binder._load_model", new=AsyncMock(return_value=_model()),
    ))
    stack.enter_context(patch(
        "src.semantic.binder.resolve_deployed_shape",
        new=AsyncMock(return_value=shape),
    ))
    return stack


async def _bind(raw_sql: str):
    lq = parse_sql_to_ir(raw_sql, str(label_id("m1")))
    db = AsyncMock()
    with _binder_patches():
        return await bind_query_to_model(lq, db, include_hidden=False)


class _Result:
    def __init__(self, rows):
        self._rows = list(rows)

    def scalars(self):
        return ScalarResult(self._rows)

    def all(self):
        return list(self._rows)

    def scalar_one_or_none(self):
        return self._rows[0] if self._rows else None


class FakeDB:
    def __init__(self):
        self.tables = [types.SimpleNamespace(
            id=label_id("t-fact"), model_id=label_id("m1"),
            physical_name="demo_data.shop",
            alias="shop", table_type="fact", source_id=label_id("s1"),
        )]
        self.columns = [
            types.SimpleNamespace(id=COL_REGION, model_table_id=label_id("t-fact"), column_name="region"),
            types.SimpleNamespace(id=COL_SALES, model_table_id=label_id("t-fact"), column_name="sales"),
        ]
        self.measures = [SALES]

    async def execute(self, stmt):
        entity = stmt.column_descriptions[0]["entity"]
        if entity is ModelTable:
            return _Result(self.tables)
        if entity is ModelColumn:
            return _Result(self.columns)
        if entity is Join:
            return _Result([])
        if entity is UserDefinedAttribute:
            return _Result([])
        if entity is Measure:
            return _Result(self.measures)
        if entity is DataSource:
            return _Result([])
        raise AssertionError(f"Unexpected entity: {entity!r}")

    async def get(self, model_cls, pk):
        return None


async def _source_sql(raw_sql: str) -> str:
    bound = await _bind(raw_sql)
    db = FakeDB()
    await attach_fixture_deployed_shape(bound, db)
    return await _build_source_sql(bound, db, target_dialect="postgres")


@pytest.mark.asyncio
async def test_measure_name_in_compound_sort_resolves_to_the_grouped_value():
    sql = await _source_sql(
        "SELECT region, SUM(sales) AS total FROM shop GROUP BY region "
        "ORDER BY COALESCE(sales, 0) DESC LIMIT 1"
    )
    # The broken shape: an output alias inside an ORDER BY expression.
    assert 'COALESCE("total", 0)' not in sql
    # The grouped value of the measure is ranked instead.
    order = sql.split("ORDER BY", 1)[1]
    assert "COALESCE(SUM(" in order
    assert '"sales"' in order


@pytest.mark.asyncio
async def test_output_alias_in_compound_sort_still_expands_the_full_expression():
    sql = await _source_sql(
        "SELECT region, SUM(sales) AS total FROM shop GROUP BY region "
        "ORDER BY COALESCE(total, 0) DESC LIMIT 1"
    )
    order = sql.split("ORDER BY", 1)[1]
    assert 'COALESCE("total", 0)' not in order
    assert "COALESCE(SUM(" in order


@pytest.mark.asyncio
async def test_bug7021_unknown_name_inside_sort_refuses_before_source_execution():
    from src.ir.logical_query import SemanticBindingError

    with pytest.raises(SemanticBindingError, match="Cannot resolve ORDER BY column 'typo'"):
        await _source_sql(
            "SELECT region, SUM(sales) AS total FROM shop GROUP BY region "
            "ORDER BY COALESCE(typo, 0) DESC LIMIT 1"
        )
