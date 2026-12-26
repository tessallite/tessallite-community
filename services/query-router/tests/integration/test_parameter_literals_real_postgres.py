"""A bound number parameter selects the same rows on real PostgreSQL as its value."""
from decimal import Decimal

import pytest
from sqlalchemy import text

from src.params.resolver import _coerce, substitute_parameters
from test_field_compatibility_persona_surface_real_postgres import _isolated_schema

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


@pytest.mark.parametrize("sign", ["", "-"])
async def test_long_decimal_parameter_selects_the_exact_row_not_its_rounded_neighbour(sign):
    """Bug-14097, Bug-17680: a value with more significant digits than the decimal context
    (28) keeps every digit, so the predicate matches the exact row and its total,
    never the row holding the value rounded to 28 digits."""
    exact = f"{sign}1234567890123456789012345678.12345"
    rounded = f"{sign}1234567890123456789012345678.00000"
    statement = substitute_parameters(
        "SELECT label, SUM(amount) AS total FROM (VALUES "
        f"('exact', CAST('{exact}' AS NUMERIC(38,5))), "
        f"('rounded', CAST('{rounded}' AS NUMERIC(38,5)))"
        ") AS t(label, amount) WHERE amount = @Amount GROUP BY label",
        {"@Amount": _coerce("number", exact, "@Amount")},
    )
    async with _isolated_schema() as (factory, _schema):
        async with factory() as db:
            rows = (await db.execute(text(statement))).all()
    assert [(label, total) for label, total in rows] == [("exact", Decimal(exact))]
