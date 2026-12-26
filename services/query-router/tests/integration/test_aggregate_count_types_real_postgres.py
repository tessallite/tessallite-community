"""COUNT's and AVG's PostgreSQL results survive materialised statistic rollup."""
from decimal import Decimal
from types import SimpleNamespace

import pytest
from sqlalchemy import text

from shared.semantic.sql_nodes import render
from src.rewrite.aggregate import _phys_node
from test_field_compatibility_persona_surface_real_postgres import _isolated_schema

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


async def test_bug13061_count_is_bigint_for_exact_rollup_and_empty_input():
    """Real PG SUM(bigint) is numeric; COUNT must still return an integer."""
    lookup = {('amount', 'count'): SimpleNamespace(physical_col_name='amount__count')}
    async with _isolated_schema() as (factory, _schema):
        async with factory() as db:
            for exact in (False, True):
                for empty in (False, True):
                    values = '0, 0' if empty else '5, 5'
                    rows = ('(VALUES (' + ', '.join('CAST(' + value.strip() + ' AS BIGINT)' for value in values.split(',')) + '))'
                            if exact else '(VALUES (2::bigint, 2::bigint), (3::bigint, 3::bigint))')
                    tail = ' WHERE FALSE' if empty and not exact else ''
                    for name in ('__row_count', 'amount'):
                        expression = render(_phys_node(name, 'count', lookup, exact))
                        result = await db.execute(text('SELECT ' + expression + ' AS n FROM ' + rows +
                            ' AS counts("__row_count__count", "amount__count")' + tail))
                        value = result.scalar_one()
                        assert value == (0 if empty else 5)
                        assert isinstance(value, int) and not isinstance(value, bool), (name, exact, empty, type(value))


async def test_stored_average_weights_groups_and_matches_the_source_avg():
    """Bug-16432: total / count over stored statistics is PostgreSQL's AVG.

    Groups (10, 10) and (100) average 40, not 55 (mean of averages) or 110
    (sum of averages). Missing and zero counts give NULL, and the result is
    the exact value and scale of the source's own AVG.
    """
    lookup = {
        ('amount', 'sum'): SimpleNamespace(physical_col_name='amount__sum'),
        ('amount', 'count'): SimpleNamespace(physical_col_name='amount__count'),
    }
    async with _isolated_schema() as (factory, _schema):
        async with factory() as db:
            for input_type, stored in (('integer', 'NUMERIC(38,0)'), ('numeric(10,2)', 'NUMERIC(38,2)')):
                async def average(exact, rows):
                    expression = render(_phys_node(
                        'amount', 'avg', lookup, exact, avg_input_types={'amount': input_type}))
                    values = ', '.join(f'(CAST({s} AS {stored}), CAST({c} AS BIGINT))' for s, c in rows)
                    return (await db.execute(text(
                        f'SELECT {expression} FROM (VALUES {values}) AS t("amount__sum", "amount__count")'
                    ))).scalar_one()

                assert await average(False, [(20, 2), (100, 1)]) == Decimal(40)
                assert await average(False, [(20, 2), (100, 1), ('NULL', 'NULL')]) == Decimal(40)
                assert await average(False, [(0, 0)]) is None
                assert await average(True, [(20, 2)]) == Decimal(10)
                assert await average(True, [(0, 0)]) is None
                assert await average(True, [('NULL', 'NULL')]) is None
                third = await average(False, [(2, 1), (0, 1), (0, 1)])
                source = (await db.execute(text(
                    f'SELECT AVG(CAST(x AS {input_type})) FROM (VALUES (2), (0), (0)) AS v(x)'
                ))).scalar_one()
                assert str(third) == str(source), input_type
