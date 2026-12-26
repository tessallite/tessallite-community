"""A PivotTable or cube formula filter may name up to 1,000 members of a field.

Bug-19502, owner rule: a filter that selects more is refused, never shortened;
a request without a filter is answered however many members it lists.
The statements are the ones that Excel sends.
"""
from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from modely_excel_support import FactRouter, execute, install_modely, parse_dataset
from src.dax import session_store, xmla_server

CUBE = "acme-demo__project1__modely"
_ROWS = "SELECT NON EMPTY {[region].[region].[region].Members} ON COLUMNS"
_TAIL = " CELL PROPERTIES VALUE, FORMAT_STRING, LANGUAGE, BACK_COLOR, FORE_COLOR, FONT_FLAGS"


def _codes(count):
    return ",".join(f"[code].[code].[K{number:05d}]" for number in range(1, count + 1))


@pytest.fixture
def router(monkeypatch):
    facts = FactRouter([
        {"region": "EU", "code": f"K{number:05d}", "base_amount": 1} for number in range(1, 1003)
    ])
    install_modely(
        monkeypatch, facts,
        measures=[{"id": "m1", "name": "base_amount", "default_agg": "sum", "data_type": "numeric"}],
        dimensions=[
            {"id": f"d{index}", "name": name, "source_column_id": name, "data_type": "text"}
            for index, name in enumerate(("region", "code"))
        ],
    )
    monkeypatch.setattr(xmla_server, "get_model_hierarchies", AsyncMock(return_value=[]))
    monkeypatch.setattr(xmla_server, "get_model_named_sets", AsyncMock(return_value=[{
        "name": "Many Codes", "list_type": "advanced_mdx", "expression": "{" + _codes(1001) + "}",
        "dimension_ids": ["d1"],
    }, {
        "name": "Every Code", "list_type": "advanced_mdx", "expression": "[code].[code].Members",
        "dimension_ids": ["d1"],
    }]))
    return facts


@pytest.mark.asyncio
@pytest.mark.parametrize("statement", [
    f"{_ROWS} FROM (SELECT ({{{_codes(1001)}}}) ON COLUMNS FROM [{CUBE}]) WHERE ([Measures].[base_amount])",
    f"SELECT {{([Measures].[base_amount])}} ON 0 FROM [{CUBE}] WHERE({{{_codes(1001)}}})",
    f"WITH MEMBER [code].[code].[Picked] AS 'Aggregate({{{_codes(1001)}}})' "
    f"{_ROWS} FROM [{CUBE}] WHERE ([code].[code].[Picked],[Measures].[base_amount])",
    f"WITH SET [Picked] AS {{{_codes(1001)}}} "
    f"SELECT {{([Measures].[base_amount])}} ON 0 FROM [{CUBE}] WHERE({{[Picked]}})",
    f"SELECT {{([Measures].[base_amount])}} ON 0 FROM [{CUBE}] WHERE({{[Many Codes]}})",
    # Members left out count like members ticked (Bug-19519).
    f"{_ROWS} FROM (SELECT (Intersect(Except({{[code].[code].[code].Members}}, {{{_codes(1001)}}}), "
    f"[code].[code].[code].Members)) ON COLUMNS FROM [{CUBE}]) WHERE ([Measures].[base_amount])",
], ids=["ticked", "cube value", "slicer", "statement set", "saved list", "left out"])
async def test_a_filter_with_more_members_than_the_limit_is_refused_at_once(router, statement):
    data = parse_dataset(await execute(statement + _TAIL))
    assert data.fault == (
        "The filter on code selects 1,001 members. The limit is 1,000. Filter on a higher level, "
        "use a condition such as a range, or remove the filter to see everything."
    )
    assert router.sql == []


@pytest.mark.asyncio
@pytest.mark.parametrize("statement, total", [
    (f"{_ROWS} FROM (SELECT ({{{_codes(1000)}}}) ON COLUMNS FROM [{CUBE}]) WHERE ([Measures].[base_amount])", 1000),
    # The same member twice is one member.
    (f"{_ROWS} FROM (SELECT ({{{_codes(1000)},{_codes(5)}}}) ON COLUMNS FROM [{CUBE}]) "
     "WHERE ([Measures].[base_amount])", 1000),
    (f"{_ROWS} FROM [{CUBE}] WHERE ([code].[code].[All],[Measures].[base_amount])", 1002),
    (f"{_ROWS} FROM (SELECT ({{[code].[code].[code].Members}}) ON COLUMNS FROM [{CUBE}]) "
     "WHERE ([Measures].[base_amount])", 1002),
    # Rows list members; they are not a filter.
    (f"SELECT NON EMPTY {{{_codes(1001)}}} ON 0 FROM [{CUBE}] WHERE ([Measures].[base_amount])", 1001),
], ids=["at the limit", "repeated", "all", "whole level", "listed on the axis"])
async def test_a_request_inside_the_rule_is_answered(router, statement, total):
    data = parse_dataset(await execute(statement + _TAIL))
    assert data.fault is None, data.fault
    assert sum(float(value) for value in data.cells.values()) == total


@pytest.mark.asyncio
async def test_a_saved_list_that_evaluates_to_too_many_members_is_refused_before_the_total(router):
    data = parse_dataset(await execute(
        "WITH MEMBER [code].[code].[XL_SD0] AS 'AGGREGATE([Every Code])' "
        f"SELECT {{([Measures].[base_amount])}} ON 0 FROM [{CUBE}] WHERE([code].[code].[XL_SD0]){_TAIL}"
    ))
    assert "The filter on code selects 1,002 members. The limit is 1,000." in (data.fault or "")
    # The members were read once; no total over them was asked for.
    assert len(router.sql) == 1, router.sql
    assert "base_amount" not in router.sql[0]


@pytest.mark.asyncio
async def test_the_members_of_a_session_member_count(router, monkeypatch, tmp_path):
    monkeypatch.setenv("XMLA_SESSION_CACHE_PATH", str(tmp_path / "sessions.json"))
    session_store._reset_for_tests()
    await session_store.put("sid-excel", "token", principal=("acme-demo", "user-1"))
    created = await execute(
        f"CREATE SESSION MEMBER [{CUBE}].[code].[code].[Picked] AS Aggregate({{{_codes(1001)}}})"
    )
    assert "Fault" not in created, created[:400]
    data = parse_dataset(await execute(
        f"{_ROWS} FROM [{CUBE}] WHERE ([code].[code].[Picked],[Measures].[base_amount]){_TAIL}"
    ))
    session_store._reset_for_tests()
    assert "selects 1,001 members" in (data.fault or "")
    assert router.sql == []
