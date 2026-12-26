"""Bug-10926: one measure listed twice on an axis is two positions.

Excel's Values area can hold one measure twice (the second copy carries a
Show Values As setting). It then sends ``{[Measures].[m],[Measures].[m]}`` and
expects one axis tuple and one cell per listed position. The gateway returned
one position, so Excel showed one column and Show Values As divided by zero.

The measure is still queried once; the repeat is made on the finished axis
and cells.

Test escape: no test placed one measure twice on the measures axis. Guard:
this module. Tier: T2.
"""
from __future__ import annotations

import pytest

from modely_excel_support import FactRouter, execute, flat_member_name, install_modely, parse_dataset
from src.dax.member_uname import canonical_member_uname

H = "[business date quarter hierarchy].[business date quarter hierarchy]"
C = "[country_code].[country_code]"
BASE = "[Measures].[base_amount]"
FEE = "[Measures].[fee_amount]"
TAX = "[Measures].[tax_amount]"

_FACTS = [
    {"business_date_year": 2024, "business_date_quarter": 4, "country_code": "AE",
     "base_amount": 10.0, "fee_amount": 1.0, "tax_amount": None},
    {"business_date_year": 2025, "business_date_quarter": 1, "country_code": "AE",
     "base_amount": 20.0, "fee_amount": 2.0, "tax_amount": None},
    {"business_date_year": 2025, "business_date_quarter": 2, "country_code": "GB",
     "base_amount": 40.0, "fee_amount": 4.0, "tax_amount": None},
]

# Year and Quarter expanded on rows with subtotals and a grand total: the
# DrilldownLevel form the gateway rewrites to the level set its log shows.
_EXCEL_ROWS = f"NON EMPTY Hierarchize(DrilldownLevel(DrilldownLevel({{{H}.[All]}}),{H}.[Year]))"
_ROW_UNAMES = [
    ("[Time].[business date quarter hierarchy].[All]",),
    *[(canonical_member_uname("[Time].[business date quarter hierarchy]", level, path, is_multi_level=True),)
      for level, path in [
          ("Year", [2024]), ("Quarter", [2024, 4]),
          ("Year", [2025]), ("Quarter", [2025, 1]), ("Quarter", [2025, 2]),
      ]],
]
_BASE_BY_ROW = ["70.0", "10.0", "10.0", "60.0", "20.0", "40.0"]
_FEE_BY_ROW = ["7.0", "1.0", "1.0", "6.0", "2.0", "4.0"]


def _excel_statement(measures: list[str], rows: str = _EXCEL_ROWS) -> str:
    return (
        f"SELECT {{{','.join(measures)}}} DIMENSION PROPERTIES "
        "PARENT_UNIQUE_NAME,HIERARCHY_UNIQUE_NAME ON COLUMNS , "
        f"{rows} DIMENSION PROPERTIES PARENT_UNIQUE_NAME,HIERARCHY_UNIQUE_NAME "
        "ON ROWS  FROM [acme-demo__project1__modely] CELL PROPERTIES VALUE, "
        "FORMAT_STRING, LANGUAGE, BACK_COLOR, FORE_COLOR, FONT_FLAGS"
    )


async def _run(monkeypatch, statement):
    router = FactRouter(_FACTS)
    install_modely(monkeypatch, router)
    dataset = parse_dataset(await execute(statement))
    assert dataset.fault is None, dataset.fault
    return dataset, router


def _column(values_by_measure: dict[str, list[str]], measures: list[str]):
    return [
        [values_by_measure[m][row] for m in measures]
        for row in range(len(_ROW_UNAMES))
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("measures", [
    [BASE, BASE],
    [BASE, BASE, BASE],
    [BASE, FEE, FEE, BASE],
    [FEE, BASE, FEE],
])
async def test_each_listed_measure_position_has_its_own_tuple_and_cells(
    monkeypatch, measures,
):
    dataset, router = await _run(monkeypatch, _excel_statement(measures))

    assert dataset.unames("Axis0") == [(m,) for m in measures]
    assert dataset.unames("Axis1") == _ROW_UNAMES
    # Subtotal rows (All, each Year) and detail rows alike, in listed order.
    assert dataset.grid() == _column({BASE: _BASE_BY_ROW, FEE: _FEE_BY_ROW}, measures)
    # One cell per position per row; ordinals are dense and row-major.
    assert sorted(dataset.cells) == list(range(len(measures) * len(_ROW_UNAMES)))
    # The measure is aggregated once per query, never once per copy.
    assert router.sql
    for sql in router.sql:
        assert sql.count('SUM("base_amount")') == 1
        assert sql.count('SUM("fee_amount")') == (1 if FEE in measures else 0)


@pytest.mark.asyncio
async def test_plain_level_set_rows_repeat_the_measure(monkeypatch):
    """The statement exactly as the gateway logged it for the owner's session."""
    rows = f"NON EMPTY Hierarchize(AddCalculatedMembers({{{{{H}.[Quarter].Members}}}}))"
    dataset, _router = await _run(monkeypatch, _excel_statement([BASE, BASE], rows))

    assert dataset.unames("Axis0") == [(BASE,), (BASE,)]
    assert len(dataset.unames("Axis1")) == 3
    assert sorted(dataset.grid()) == [["10.0", "10.0"], ["20.0", "20.0"], ["40.0", "40.0"]]


@pytest.mark.asyncio
async def test_measures_alone_on_columns_without_rows(monkeypatch):
    dataset, _router = await _run(
        monkeypatch, f"SELECT {{{BASE},{FEE},{BASE}}} ON COLUMNS FROM [modely]",
    )

    assert dataset.unames("Axis0") == [(BASE,), (FEE,), (BASE,)]
    assert dataset.grid() == [["70.0", "7.0", "70.0"]]


@pytest.mark.asyncio
async def test_repeats_stay_inside_each_member_of_a_cross_joined_axis(monkeypatch):
    dataset, _router = await _run(
        monkeypatch,
        f"SELECT CrossJoin({{{C}.[country_code].Members}},{{{BASE},{FEE},{BASE}}}) "
        "ON COLUMNS FROM [modely]",
    )

    ae, gb = (flat_member_name("[Dimensions].[country_code]", key) for key in ("AE", "GB"))
    assert dataset.unames("Axis0") == [
        (ae, BASE), (ae, FEE), (ae, BASE), (gb, BASE), (gb, FEE), (gb, BASE),
    ]
    assert dataset.grid() == [["30.0", "3.0", "30.0", "40.0", "4.0", "40.0"]]


@pytest.mark.asyncio
async def test_repeated_measure_on_rows_repeats_the_row(monkeypatch):
    dataset, _router = await _run(
        monkeypatch,
        f"SELECT {{{C}.[country_code].Members}} ON COLUMNS, "
        f"{{{BASE},{FEE},{BASE}}} ON ROWS FROM [modely]",
    )

    assert dataset.unames("Axis1") == [(BASE,), (FEE,), (BASE,)]
    assert dataset.grid() == [["30.0", "40.0"], ["3.0", "4.0"], ["30.0", "40.0"]]


@pytest.mark.asyncio
async def test_non_empty_drops_every_copy_of_an_empty_measure_and_keeps_the_rest(
    monkeypatch,
):
    dataset, _router = await _run(
        monkeypatch,
        f"SELECT NON EMPTY {{{TAX},{BASE},{TAX},{BASE}}} ON COLUMNS, "
        f"{{{C}.[country_code].Members}} ON ROWS FROM [modely]",
    )

    assert dataset.unames("Axis0") == [(BASE,), (BASE,)]
    assert dataset.grid() == [["30.0", "30.0"], ["40.0", "40.0"]]


@pytest.mark.asyncio
async def test_distinct_removes_the_repeat(monkeypatch):
    """MDX Distinct() returns each member once; the repeat is not restored."""
    dataset, _router = await _run(
        monkeypatch,
        f"SELECT Distinct({{{BASE},{BASE}}}) ON COLUMNS, "
        f"{{{C}.[country_code].Members}} ON ROWS FROM [modely]",
    )

    assert dataset.unames("Axis0") == [(BASE,)]
    assert dataset.grid() == [["30.0"], ["40.0"]]


@pytest.mark.asyncio
async def test_a_measure_used_as_a_filter_operand_is_not_a_second_position(monkeypatch):
    dataset, _router = await _run(
        monkeypatch,
        f"SELECT {{{BASE},{FEE}}} ON COLUMNS, "
        f"Filter({{{C}.[country_code].Members}}, {BASE} > 35) ON ROWS FROM [modely]",
    )

    assert dataset.unames("Axis0") == [(BASE,), (FEE,)]
    assert dataset.unames("Axis1") == [(flat_member_name("[Dimensions].[country_code]", "GB"),)]
    assert dataset.grid() == [["40.0", "4.0"]]
