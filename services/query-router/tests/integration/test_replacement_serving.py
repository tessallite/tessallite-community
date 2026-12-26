"""The combined aggregate answers the reports of the aggregates it replaced."""
from shared.db.models import AggregateDefinition
from src.api.query_contracts import ExecuteRequest
from src.semantic.binder import invalidate_aggregate_inventory
from test_phase3_composite_scalar_real_postgres import (
    _ADMIN_PRINCIPAL,
    _execute,
    _isolated_catalog,
    _seed_sales_aggregate,
    _seed_same_model_sales_budget,
    pytestmark as catalog_marks,
)

pytestmark = catalog_marks

_DIMENSIONS = ("sales_region_key", "sales_period_key")


async def test_reports_of_retired_originals_are_answered_from_the_combined_aggregate():
    async with _isolated_catalog() as (factory, schema):
        ids = await _seed_same_model_sales_budget(factory, schema)
        originals = [
            await _seed_sales_aggregate(factory, schema, ids, grain=(dimension,))
            for dimension in _DIMENSIONS
        ]
        combined = await _seed_sales_aggregate(factory, schema, ids, grain=_DIMENSIONS)
        async with factory() as db:
            for aggregate_id in [*originals, combined]:
                (await db.get(AggregateDefinition, aggregate_id)).fact_group_id = ids.root_group
            await db.commit()

        async def reports(row_limit):
            invalidate_aggregate_inventory(ids.root_model)
            answers = []
            for dimension in _DIMENSIONS:
                response = await _execute(factory, ids, principal=_ADMIN_PRINCIPAL, request=ExecuteRequest(
                    model_id=str(ids.root_model), protocol="jdbc", row_limit=row_limit,
                    raw_query=f"SELECT {dimension}, SUM(actual_sales) AS total FROM phase3orders "
                              f"GROUP BY {dimension} ORDER BY {dimension}",
                ))
                answers.append((response.aggregate_id, response.rows))
            return answers

        before = await reports(20)
        assert [served for served, _rows in before] == [str(original) for original in originals]
        async with factory() as db:
            for original in originals:
                (await db.get(AggregateDefinition, original)).status = "retired"
            await db.commit()
        after = await reports(21)
        assert [served for served, _rows in after] == [str(combined)] * 2
        assert [rows for _served, rows in after] == [rows for _served, rows in before]
        assert [[row["total"] for row in rows] for _served, rows in after] == [[12, 100]] * 2
