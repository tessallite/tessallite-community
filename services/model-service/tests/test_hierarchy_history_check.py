"""Short-history finding of the hierarchy health check (Bug-11016).

The place of a member inside its parent is learned from the model's rows. A
history that starts part-way through its first top-level member can misplace
the members seen only there. The check reads the member list through the
query router as the caller's persona and reports that state.
"""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest
from fastapi import HTTPException

from src.api.hierarchy_history_check import (
    SHORT_HISTORY,
    UNCHECKED,
    UNMATCHED,
    check_period_history,
    members_placed_from_a_cut_parent,
)
from src.api.hierarchy_key_encoding_check import DeployedLevelBasis


def _months(year, months):
    return [(year, month, f"{year}-{month:02d}-01") for month in months]


@pytest.mark.parametrize("rows, expected", [
    # First year starts in October; November and December are seen only there.
    (_months(2025, [10, 11, 12]) + _months(2026, range(1, 11)), (2, 2)),
    # The same history one month later: November is now seen in a whole year.
    (_months(2025, [10, 11, 12]) + _months(2026, range(1, 12)), (1, 2)),
    # Every member of the cut first year is seen again later: nothing to report.
    (_months(2025, [10, 11, 12]) + _months(2026, range(1, 13)), None),
    # A whole first year: January stands first in both years.
    (_months(2025, range(1, 13)) + _months(2026, range(1, 4)), None),
    # Neither a complete nor partial single year supplies evidence of misplacement.
    (_months(2026, range(1, 13)), None),
    (_months(2026, [8, 9, 10, 11, 12]), None),
    # No member seen under two years: nothing can be compared with the
    # previous year yet, so a cut first year misplaces nothing (Bug-11047).
    (_months(2025, [10, 11, 12]) + _months(2026, range(1, 10)), None),
    # The same when the members never repeat: a month keyed with its year.
    ([(y, y * 100 + m, f"{y}-{m:02d}-01") for y, m in
      [(2025, 10), (2025, 11), (2025, 12)] + [(2026, m) for m in range(1, 11)]], None),
    # Three years, the first cut and its members not seen again, the later two
    # sharing theirs: the first year's members are at risk.
    (_months(2024, [11, 12]) + _months(2025, range(1, 11)) + _months(2026, range(1, 4)), (2, 3)),
    # A top level with one member each (a level that mirrors its parent).
    ([(2025, "a", "2025-01-01")], None),
    ([], None),
])
def test_members_seen_only_under_a_first_parent_that_may_be_cut(rows, expected):
    """Guard Bug-14707 alongside the partial histories with known displacement."""
    assert members_placed_from_a_cut_parent(rows) == expected


def test_the_result_does_not_depend_on_how_keys_are_encoded():
    """Only first dates are compared; keys are names here, not numbers."""
    names = {10: "Oct", 11: "Nov", 12: "Dec", 1: "Jan", 2: "Feb"}
    rows = [(f"FY{y}", names[m], f"{y}-{m:02d}-01") for y, m in
            [(2025, 10), (2025, 11), (2025, 12), (2026, 1), (2026, 2), (2026, 10)]]
    # October stands first in one year and third in the other; November and
    # December are seen only under the first.
    assert members_placed_from_a_cut_parent(rows) == (2, 2)


def _hierarchy(levels=("Year", "Month", "Day"), kind="time", date="c-date"):
    hier = SimpleNamespace(
        id=uuid4(), model_id=uuid4(), name="Calendar", dimension_kind=kind,
        date_config={"source_attribute_id": date} if date else {},
    )
    rows = [SimpleNamespace(id=uuid4(), name=name, ordinal=i) for i, name in enumerate(levels)]
    return hier, rows


def _basis(key, date="day"):
    return DeployedLevelBasis(basis=(), version_id="v", epoch=1, key_dimension=key, date_dimension=date)


async def _run(hier, levels, *, router=None, basis=None, deployed=None, **overrides):
    router = router or AsyncMock(return_value=[
        {"year": y, "month": m, "first_date": d}
        for y, m, d in _months(2025, [10, 11, 12]) + _months(2026, range(1, 11))
    ])
    basis = basis or AsyncMock(side_effect=[_basis("year"), _basis("month")])
    arguments = dict(model_slug="shop", bearer="token", persona_id=None, run=True)
    arguments.update(overrides)
    family = AsyncMock(return_value=SimpleNamespace(snapshot=deployed))
    with patch("src.api.hierarchies._execute_via_router", router), \
            patch("src.api.hierarchy_key_encoding_check.deployed_level_basis", basis), \
            patch("src.deployed_metadata.deployed_family", family):
        return await check_period_history(AsyncMock(), hier, levels, **arguments), router


@pytest.mark.asyncio
@pytest.mark.parametrize("declared", [False, True])
async def test_unique_period_keys_warn_only_without_a_declared_identity(declared):
    hier, levels = _hierarchy()
    basis = AsyncMock(side_effect=[_basis("year"), DeployedLevelBasis(
        basis=(), version_id="v", epoch=1, key_dimension="month", date_dimension="day",
        declares_identity=declared,
    )])
    router = AsyncMock(return_value=[
        {"year": y, "month": y * 100 + m, "first_date": d}
        for y, m, d in _months(2025, [1, 2]) + _months(2026, [1, 7])
    ])
    issues, _ = await _run(hier, levels, basis=basis, router=router)
    assert [i["issue_type"] for i in issues] == ([] if declared else [UNMATCHED])


@pytest.mark.asyncio
async def test_the_member_list_is_read_through_the_query_router_as_the_caller():
    hier, levels = _hierarchy()
    persona = uuid4()
    issues, router = await _run(hier, levels, persona_id=persona)
    (model_id, sql, bearer), kwargs = router.call_args
    assert (model_id, bearer, kwargs) == (str(hier.model_id), "token", {"persona_id": str(persona)})
    assert sql == (
        'SELECT "year", "month", MIN("day") AS first_date FROM "shop" GROUP BY "year", "month"'
    )
    assert [issue["issue_type"] for issue in issues] == [SHORT_HISTORY]
    detail = issues[0]["detail"]
    assert issues[0]["severity"] == "warning"
    assert (detail["level_name"], detail["parent_level_name"]) == ("Month", "Year")
    assert (detail["members_at_risk"], detail["parents_seen"]) == (2, 2)
    assert detail["reason_key"] == "hierarchies.healthIssue.periodHistoryShortPlaceReason"
    # No member value is put in the finding.
    assert "2025" not in str(detail) and "Oct" not in str(detail)


@pytest.mark.asyncio
@pytest.mark.parametrize("change", [
    {"run": False}, {"bearer": None}, {"model_slug": None},
])
async def test_nothing_is_read_without_a_live_run(change):
    hier, levels = _hierarchy()
    issues, router = await _run(hier, levels, **change)
    assert issues == [] and not router.called


@pytest.mark.asyncio
@pytest.mark.parametrize("hierarchy", [
    _hierarchy(kind="standard"), _hierarchy(date=None), _hierarchy(levels=("Year",)),
])
async def test_only_a_time_hierarchy_with_a_period_date_and_two_levels_is_checked(hierarchy):
    issues, router = await _run(*hierarchy)
    assert issues == [] and not router.called


@pytest.mark.asyncio
async def test_a_failed_or_denied_read_is_reported_as_not_checked():
    from shared.security.execute_contract import RowSecurityDeniedError

    hier, levels = _hierarchy()
    for failure in (HTTPException(status_code=422, detail="refused"), RowSecurityDeniedError("denied")):
        issues, _ = await _run(hier, levels, router=AsyncMock(side_effect=failure))
        assert [(i["issue_type"], i["severity"]) for i in issues] == [(UNCHECKED, "info")]


@pytest.mark.asyncio
async def test_levels_that_are_not_published_are_reported_as_not_checked():
    hier, levels = _hierarchy()
    issues, router = await _run(hier, levels, basis=AsyncMock(return_value=()))
    assert [i["issue_type"] for i in issues] == [UNCHECKED] and not router.called


def _calendar_table_model(hier, *, published=("order_date", "ship_date")):
    """A deployed model whose hierarchy is built on a calendar table's date
    key. The key is not a field; the fact's order and ship dates are joined to
    it, and a third date of the fact is not."""
    dimensions = [
        {"name": "order_date", "source_column_id": "c-order"},
        {"name": "ship_date", "source_column_id": "c-ship"},
        {"name": "created", "source_column_id": "c-created"},
        {"name": "old_order_date", "source_column_id": "c-order", "is_invalid": True},
    ]
    return {
        "hierarchies": [{
            "id": str(hier.id),
            "date_config": {"source_attribute_id": "c-date", "source_attribute_source": "physical_column"},
        }],
        "joins": [
            {"left_column_id": "c-order", "right_column_id": "c-date"},
            {"left_column_id": "c-date", "right_column_id": "c-ship"},
            {"left_column_id": "c-created", "right_column_id": "c-other"},
        ],
        "dimensions": [row for row in dimensions if row["name"] in (*published, "created", "old_order_date")],
    }


def _unpublished_date():
    return AsyncMock(side_effect=[_basis("year", None), _basis("month", None)])


@pytest.mark.asyncio
async def test_a_calendar_table_hierarchy_is_read_by_the_date_the_model_joins_to_its_key():
    hier, levels = _hierarchy()
    issues, router = await _run(
        hier, levels, basis=_unpublished_date(),
        deployed=_calendar_table_model(hier, published=("order_date",)),
    )
    assert [call.args[1] for call in router.call_args_list] == [
        'SELECT "year", "month", MIN("order_date") AS first_date FROM "shop" GROUP BY "year", "month"',
    ]
    assert [issue["issue_type"] for issue in issues] == [SHORT_HISTORY]
    assert issues[0]["detail"]["members_at_risk"] == 2


@pytest.mark.asyncio
async def test_every_joined_date_is_read_and_the_longest_list_at_risk_is_reported():
    hier, levels = _hierarchy()
    whole = [
        {"year": y, "month": m, "first_date": d}
        for y, m, d in _months(2025, range(1, 13)) + _months(2026, range(1, 4))
    ]
    cut = [
        {"year": y, "month": m, "first_date": d}
        for y, m, d in _months(2025, [10, 11, 12]) + _months(2026, range(1, 11))
    ]
    issues, router = await _run(
        hier, levels, basis=_unpublished_date(), deployed=_calendar_table_model(hier),
        router=AsyncMock(side_effect=[whole, cut]),
    )
    assert [call.args[1].split("MIN(")[1].split(")")[0] for call in router.call_args_list] == [
        '"order_date"', '"ship_date"',
    ]
    assert [(i["issue_type"], i["detail"]["members_at_risk"]) for i in issues] == [(SHORT_HISTORY, 2)]


@pytest.mark.asyncio
async def test_a_period_date_that_no_published_field_holds_is_reported_as_not_checked():
    hier, levels = _hierarchy()
    for deployed in (_calendar_table_model(hier, published=()), None):
        issues, router = await _run(hier, levels, basis=_unpublished_date(), deployed=deployed)
        assert [(i["issue_type"], i["severity"]) for i in issues] == [(UNCHECKED, "info")]
        assert not router.called
