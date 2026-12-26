"""Bug-10568: CUBEVALUE over a CUBESET that crosses two hierarchies.

Excel sends ``WITH MEMBER [D].[H].[XL_SD0] AS 'AGGREGATE(<set>)' ...
WHERE([D].[H].[XL_SD0])``. When the set evaluates to tuples over two
hierarchies the reduction used to refuse ("spans more than one hierarchy").
A FULL cross product now reduces to one member set per hierarchy (one IN
filter each), which is exact for any measure; any other tuple shape is still
refused rather than approximated.

Test escape: only single-hierarchy sets were exercised. Guard: this file.
Tier: T3 (a wrong reduction would return wrong totals).
"""
from __future__ import annotations

import pytest

from src.dax.mdx_set_functions import reduce_set_slicers
from src.dax.xmla_server import _mdx_to_sql

R = "[region].[region]"
P = "[product].[product]"
_MEASURES = [{"name": "Amount", "default_agg": "avg"}]
_DIMS = [{"name": "region"}, {"name": "product"}]
STMT = (
    f"WITH MEMBER {R}.[XL_SD0] AS 'AGGREGATE(CrossJoin({{{R}.&[EU],{R}.&[US]}},"
    f"{{{P}.&[A],{P}.&[B]}}))' "
    f"SELECT {{[Measures].[Amount]}} ON 0 FROM [demo] WHERE({R}.[XL_SD0])"
)


def _evaluator(tuples):
    async def evaluate(expr, _non_empty):
        return list(tuples)
    return evaluate


@pytest.mark.asyncio
async def test_full_cross_product_reduces_to_one_in_filter_per_hierarchy():
    tuples = [
        f"({R}.&[EU], {P}.&[A])", f"({R}.&[EU], {P}.&[B])",
        f"({R}.&[US], {P}.&[A])", f"({R}.&[US], {P}.&[B])",
    ]
    reduced = await reduce_set_slicers(STMT, _evaluator(tuples))
    assert "XL_SD0" not in reduced and "AGGREGATE" not in reduced
    sql, _ = _mdx_to_sql(reduced, _MEASURES, _DIMS, model_slug="demo")
    assert "\"region\" IN ('EU', 'US')" in sql
    assert "\"product\" IN ('A', 'B')" in sql


@pytest.mark.asyncio
async def test_single_member_on_one_side_still_reduces():
    tuples = [f"({R}.&[EU], {P}.&[A])", f"({R}.&[US], {P}.&[A])"]
    reduced = await reduce_set_slicers(STMT, _evaluator(tuples))
    sql, _ = _mdx_to_sql(reduced, _MEASURES, _DIMS, model_slug="demo")
    assert "\"region\" IN ('EU', 'US')" in sql
    assert "\"product\" = 'A'" in sql


@pytest.mark.parametrize("tuples", [
    # partial product: (EU,A) and (US,B) only -- IN x IN would add (EU,B),(US,A)
    [f"({R}.&[EU], {P}.&[A])", f"({R}.&[US], {P}.&[B])"],
    # same hierarchy twice in a tuple
    [f"({R}.&[EU], {R}.&[US])"],
    # mixed arity
    [f"({R}.&[EU], {P}.&[A])", f"{R}.&[US]"],
    # hierarchies swap position
    [f"({R}.&[EU], {P}.&[A])", f"({P}.&[B], {R}.&[US])"],
])
@pytest.mark.asyncio
async def test_non_cross_product_tuple_sets_are_still_refused(tuples):
    with pytest.raises(ValueError, match="not a full cross product"):
        await reduce_set_slicers(STMT, _evaluator(tuples))
