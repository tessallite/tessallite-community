"""Excel's Top 10 filter on a PivotTable field (Bug-11508).

Excel sends a Top or Bottom N items filter as a subselect that names its
parent set inline and ranks the non-empty children of each parent. The
statements below are the ones Excel sent on an Excel test machine (probe 99z and
scenario 92); the answer is checked against the fact rows.
"""
from __future__ import annotations

import pytest
from defusedxml import ElementTree as ET

from modely_excel_support import CATALOG, MD, FactRouter, execute, execute_response, install_modely, modely_measures, parse_dataset
from src.dax import session_store

SID = "sid-excel"

# EG has a fact row but no amount: an empty cell, which the filter skips.
_FACTS = [
    {"country_code": "DE", "base_amount": 10.0},
    {"country_code": "FR", "base_amount": 20.0},
    {"country_code": "AE", "base_amount": 5.0},
    {"country_code": "US", "base_amount": 7.0},
    {"country_code": "EG", "base_amount": None},
]


@pytest.mark.integration
@pytest.mark.asyncio(loop_scope="module")
@pytest.mark.parametrize("aggregation", ["p50", "p90"])
@pytest.mark.parametrize("members", [
    "TopCount([customer].[customer].Members, 1, [Measures].[value])",
    "BottomCount([customer].[customer].Members, 1, [Measures].[value])",
    "Filter([customer].[customer].Members, [Measures].[value] > 10)",
    "[customer].[customer].Members",
])
async def test_native_value_filters_render_a_real_quantile_function_on_the_real_router(report_model, members, aggregation):
    """Matrix row 15: raw native MDX SQL must pass the actual router, not a SQL oracle."""
    from defusedxml import ElementTree as ET
    from shared.tests.named_set_boundary import xmla_query

    async with report_model(aggregation=aggregation) as (config, query):
        body = await xmla_query({**config, "sets": [], "statement":
            f"SELECT {{[Measures].[value]}} ON 0, {members} ON 1 FROM [sales]"}, query)
        root = ET.fromstring(body)
        assert not any(el.tag.endswith("Fault") for el in root.iter()), body
        ns = "{urn:schemas-microsoft-com:xml-analysis:mddataset}"
        ordinary = members == "[customer].[customer].Members"
        expected = (["A", "B"] if ordinary or aggregation == "p90" and members.startswith("Filter")
                    else ["A"] if (members.startswith("BottomCount")) == (aggregation == "p50") else ["B"])
        assert [el.text for el in root.findall(f".//{ns}Axis[@name='Axis1']//{ns}Caption")] == expected
        assert [float(el.text) for el in root.findall(f".//{ns}CellData/{ns}Cell/{ns}Value")] == (
            [({"A": 1, "B": 30} if aggregation == "p50" else {"A": 80.2, "B": 30})[member]
             for member in expected])


def _excel_value_filter(function: str, count: int, cube: str = CATALOG,
                        parents: str = "{[Dimensions].[country_code].[All]}",
                        slicer: str = " WHERE ([Measures].[base_amount])") -> str:
    """Excel's Top 10 filter statement, as captured, with the rows shown."""
    return (
        "SELECT {[Measures].[base_amount]} ON COLUMNS, "
        "NON EMPTY Hierarchize(AddCalculatedMembers({DrilldownLevel("
        "{[Dimensions].[country_code].[All]})})) DIMENSION PROPERTIES "
        "PARENT_UNIQUE_NAME,HIERARCHY_UNIQUE_NAME ON ROWS  "
        f"FROM (SELECT Generate(Hierarchize({parents}) AS [XL_Filter_Set_0], "
        f"{function}(Filter(Except(DrilldownLevel([XL_Filter_Set_0].Current AS "
        "[XL_Filter_HelperSet_0], , 0), [XL_Filter_HelperSet_0]), "
        f"Not IsEmpty([Measures].[base_amount])), {count}, [Measures].[base_amount])) "
        f"ON COLUMNS  FROM [{cube}]{slicer}) "
        "CELL PROPERTIES VALUE, FORMAT_STRING"
    )


@pytest.mark.integration
@pytest.mark.asyncio(loop_scope="module")
@pytest.mark.parametrize("aggregation", ["p50", "p90"])
@pytest.mark.parametrize("surface", ["grand_total", "subtotal", "native_generate"])
async def test_quantile_cells_totals_and_native_generate_use_the_same_source_function(report_model, aggregation, surface):
    from defusedxml import ElementTree as ET
    from shared.tests.named_set_boundary import xmla_query

    async with report_model(aggregation=aggregation) as (config, query):
        statement = "SELECT {[Measures].[value]} ON 0 FROM [sales]"
        if surface == "subtotal":
            statement = ("SELECT {[Measures].[value]} ON 0, "
                         "Hierarchize(DrilldownLevel({[Dimensions].[customer].[All]})) ON 1 FROM [sales]")
        elif surface == "native_generate":
            statement = _excel_value_filter("TopCount", 1, cube="sales").replace(
                "country_code", "customer").replace("base_amount", "value")
        body = await xmla_query({**config, "sets": [], "statement": statement}, query)
        root = ET.fromstring(body)
        assert not any(el.tag.endswith("Fault") for el in root.iter()), body
        ns = "{urn:schemas-microsoft-com:xml-analysis:mddataset}"
        values = [float(el.text) for el in root.findall(f".//{ns}CellData/{ns}Cell/{ns}Value")]
        if surface == "grand_total":
            assert values == pytest.approx([30 if aggregation == "p50" else 72])
        else:
            captions = [el.text for el in root.findall(f".//{ns}Axis[@name='Axis1']//{ns}Caption")]
            expected = ({"All customer": 30, "A": 1, "B": 30} if aggregation == "p50" else
                        {"All customer": 80.2 if surface == "native_generate" else 72, "A": 80.2, "B": 30})
            if surface == "native_generate":
                winner = "B" if aggregation == "p50" else "A"
                expected = {key: value for key, value in expected.items() if key in {"All customer", winner}}
            assert dict(zip(captions, values)) == pytest.approx(expected)


@pytest.mark.integration
@pytest.mark.asyncio(loop_scope="module")
@pytest.mark.parametrize("dimension_only", [False, True])
async def test_unused_quantile_metadata_does_not_block_an_ordinary_report(report_model, dimension_only):
    from defusedxml import ElementTree as ET
    from shared.tests.named_set_boundary import xmla_query

    async with report_model(aggregation="sum", extra_aggregations={"unused": "p90"}) as (config, query):
        statement = ("SELECT [customer].[customer].Members ON 0 FROM [sales]" if dimension_only else
                     "SELECT {[Measures].[value]} ON 0, [customer].[customer].Members ON 1 FROM [sales]")
        body = await xmla_query({**config, "sets": [], "statement": statement}, query)
        root = ET.fromstring(body)
        assert not any(el.tag.endswith("Fault") for el in root.iter()), body
        ns = "{urn:schemas-microsoft-com:xml-analysis:mddataset}"
        axis = "Axis0" if dimension_only else "Axis1"
        assert [el.text for el in root.findall(f".//{ns}Axis[@name='{axis}']//{ns}Caption")] == ["A", "B"]
        if not dimension_only:
            assert [float(el.text) for el in root.findall(f".//{ns}CellData/{ns}Cell/{ns}Value")] == [102, 60]


@pytest.fixture
async def router(monkeypatch, tmp_path):
    monkeypatch.setenv("XMLA_SESSION_CACHE_PATH", str(tmp_path / "sessions.json"))
    session_store._reset_for_tests()
    await session_store.put(SID, "token", principal=("acme-demo", "2cef7279-0641-4406-9676-8d93ccc8b7b3"))
    fact_router = FactRouter(_FACTS)
    install_modely(monkeypatch, fact_router)
    yield fact_router
    session_store._reset_for_tests()


def _countries(body: str) -> dict[str, float | None]:
    data = parse_dataset(body)
    assert data.fault is None, data.fault
    out = {}
    for caption, row in zip(data.captions("Axis1"), data.grid()):
        out[caption[0]] = None if row[0] is None else float(row[0])
    return out


@pytest.mark.asyncio
async def test_top_two_keeps_the_two_largest_members_and_their_values(router):
    rows = _countries(await execute(_excel_value_filter("TopCount", 2), session_id=SID))
    # The total row is the total of what the filter kept, as in Analysis Services.
    assert rows == {"All country_code": 30.0, "FR": 20.0, "DE": 10.0}
    # Excel writes the filter as a subselect, so a share of the All member divides
    # by that total too. A TopCount on the axis would not narrow it (Bug-19668).
    shares = _countries(await execute(
        "WITH MEMBER [Measures].[Share] AS '[Measures].[base_amount] / "
        "([Measures].[base_amount], [Dimensions].[country_code].[All])' "
        + _excel_value_filter("TopCount", 2).replace("{[Measures].[base_amount]}", "{[Measures].[Share]}", 1),
        session_id=SID,
    ))
    assert shares == pytest.approx({"All country_code": 1.0, "FR": 2 / 3, "DE": 1 / 3})


@pytest.mark.asyncio
async def test_bottom_one_skips_the_empty_member(router):
    """EG has no amount; ranked as zero it would be the bottom member."""
    rows = _countries(await execute(_excel_value_filter("BottomCount", 1), session_id=SID))
    assert rows == {"All country_code": 5.0, "AE": 5.0}


@pytest.fixture
def breakdown_facts(router, monkeypatch, request):
    scenario = getattr(request, "param", None)
    facts = [
        {
            "country_code": country, "channel_name": channel, "base_amount": value,
            "scaled_amount": 2 * value, "eligible_amount": None if country == "GB" else 0,
        }
        for country, values in [("AE", [60, 60]), ("GB", [100, 0]), ("US", [0, 95])]
        for channel, value in zip(("POS", "Web"), values)
    ]
    if scenario in {"sparse", "sliced", "outside-only", "sparse-regions"}:
        facts = [row for row in facts if (row["country_code"], row["channel_name"]) != ("US", "POS")]
        next(row for row in facts if (row["country_code"], row["channel_name"]) == ("GB", "POS"))["eligible_amount"] = 0
        facts.append({
            "country_code": "AE", "channel_name": "Store",
            "base_amount": 1, "scaled_amount": 2, "eligible_amount": 0,
        })
    if scenario == "sparse-regions":
        regions = {"AE": "East", "GB": "North", "US": "West"}
        for row in facts:
            row["region_code"] = regions[row["country_code"]]
    if scenario in {"sliced", "outside-only"}:
        for row in facts:
            row["business_date_calendar_year"] = 2025 if row["channel_name"] == "Store" else 2026
        # Outside the selected year, this amount would move US out of the bottom two.
        facts.append({
            "country_code": "US", "channel_name": "Store",
            "base_amount": 500, "scaled_amount": 1000, "eligible_amount": 0,
            "business_date_calendar_year": 2025,
        })
    if scenario == "outside-only":
        facts.append({
            "country_code": "ZZ", "channel_name": "Store",
            "base_amount": 200, "scaled_amount": 400, "eligible_amount": 0,
            "business_date_calendar_year": 2025,
        })
    fact_router = FactRouter(facts)
    install_modely(monkeypatch, fact_router, measures=[
        *modely_measures(), {"name": "scaled_amount", "default_agg": "sum", "data_type": "integer"},
        {"name": "eligible_amount", "default_agg": "sum", "data_type": "integer"},
    ])

    async def dimension_members(_model_id, dimension, *_args, **_kwargs):
        values = dict.fromkeys(row[dimension] for row in facts)
        return {
            "members": [{"key": value, "value": value} for value in values],
            "complete": True,
            "executed_deployed_version_id": "v1",
            "executed_deploy_epoch": 7,
        }

    monkeypatch.setattr("src.dax.xmla_server.get_dimension_members", dimension_members)
    return fact_router


@pytest.mark.parametrize("breakdown_facts", ["sparse"], indirect=True)
@pytest.mark.parametrize("axis", [0, 1])
@pytest.mark.parametrize("axis_form, channels, expected", [
    ("{joined}", None, [
        ("US", "POS", None), ("US", "Store", None), ("US", "Web", 95),
        ("GB", "POS", 100), ("GB", "Store", None), ("GB", "Web", 0),
    ]),
    ("NON EMPTY {joined}", None, [("US", "Web", 95), ("GB", "POS", 100), ("GB", "Web", 0)]),
    ("NonEmpty({joined}, {{[Measures].[eligible_amount]}})", None, [("US", "Web", 95), ("GB", "POS", 100)]),
    pytest.param("Hierarchize({joined})", None, [
        ("GB", "POS", 100), ("GB", "Store", None), ("GB", "Web", 0),
        ("US", "POS", None), ("US", "Store", None), ("US", "Web", 95),
    ], id="wrapped-product"),
    pytest.param("{joined}", ("Store", "POS", "POS"), [
        ("US", "Store", None), ("US", "POS", None), ("US", "POS", None),
        ("GB", "Store", None), ("GB", "POS", 100), ("GB", "POS", 100),
    ], id="enumerated-breakdown"),
    pytest.param("NonEmpty(Hierarchize({joined}), {{[Measures].[eligible_amount]}})", None, [
        ("GB", "POS", 100), ("US", "Web", 95),
    ], id="wrapped-presence"),
    pytest.param("NON EMPTY Hierarchize(Distinct({joined}))", ("Web", "POS", "POS"), [
        ("GB", "POS", 100), ("GB", "Web", 0), ("US", "Web", 95),
    ], id="wrapped-distinct"),
])
async def test_sparse_ranked_crossjoin_preserves_positions_and_cells(breakdown_facts, axis_form, channels, expected, axis):
    breakdown = (
        "[Dimensions].[channel_name].Members" if channels is None else
        "{" + ", ".join(f"[Dimensions].[channel_name].&[{channel}]" for channel in channels) + "}"
    )
    joined = (
        "CrossJoin(BottomCount([Dimensions].[country_code].Members, 2, [Measures].[base_amount]), "
        f"{breakdown})"
    )
    axes = ["{[Measures].[base_amount]}"] * 2
    axes[axis] = axis_form.format(joined=joined)
    data = parse_dataset(await execute(
        f"SELECT {axes[0]} ON 0, {axes[1]} ON 1 FROM [{CATALOG}]", session_id=SID,
    ))

    assert data.fault is None, data.fault
    assert data.captions(f"Axis{axis}") == [(country, channel) for country, channel, _ in expected]
    assert {ordinal: None if cell is None else float(cell) for ordinal, cell in data.cells.items()} == {
        ordinal: value for ordinal, (_, _, value) in enumerate(expected)
    }


@pytest.mark.parametrize("breakdown_facts", ["sliced"], indirect=True)
@pytest.mark.parametrize("breakdown, axis_prefix, expected", [
    ("[Dimensions].[channel_name].Members", "", [
        ("US", "POS", None), ("US", "Store", None), ("US", "Web", 95),
        ("GB", "POS", 100), ("GB", "Store", None), ("GB", "Web", 0),
    ]),
    ("{[Dimensions].[channel_name].&[Store], [Dimensions].[channel_name].&[POS]}", "", [
        ("US", "Store", None), ("US", "POS", None),
        ("GB", "Store", None), ("GB", "POS", 100),
    ]),
    ("[Dimensions].[channel_name].Members", "NON EMPTY ", [
        ("US", "Web", 95), ("GB", "POS", 100), ("GB", "Web", 0),
    ]),
])
async def test_ranked_crossjoin_slicer_changes_cells_without_narrowing_breakdown(
    breakdown_facts, breakdown, axis_prefix, expected,
):
    data = parse_dataset(await execute(
        f"SELECT {{[Measures].[base_amount]}} ON 0, {axis_prefix}CrossJoin("
        "BottomCount([Dimensions].[country_code].Members, 2, [Measures].[base_amount]), "
        f"{breakdown}) ON 1 FROM [{CATALOG}] "
        "WHERE ([business_date_calendar_year].[business_date_calendar_year].&[2026])", session_id=SID,
    ))

    assert data.fault is None, data.fault
    assert data.captions("Axis1") == [(country, channel) for country, channel, _ in expected]
    assert {ordinal: None if cell is None else float(cell) for ordinal, cell in data.cells.items()} == {
        ordinal: value for ordinal, (_, _, value) in enumerate(expected)
    }


@pytest.mark.parametrize("breakdown_facts", ["sliced"], indirect=True)
@pytest.mark.parametrize("column_prefix, explicit, selected, year_context, measure, countries, channels, cells", [
    pytest.param("", None, None, "slicer", "base_amount", ["US", "GB"],
                 ["POS", "Store", "Web"], [None, None, 95, 100, None, 0], id="complete"),
    pytest.param("NON EMPTY ", None, None, "slicer", "base_amount", ["US", "GB"],
                 ["POS", "Web"], [None, 95, 100, 0], id="non-empty"),
    pytest.param("", None, ("Web",), "slicer", "base_amount", ["GB", "AE"],
                 ["Web"], [0, 60], id="selected-channel"),
    pytest.param("", ("Store", "POS"), None, "slicer", "base_amount", ["US", "GB"],
                 ["Store", "POS"], [None, None, None, 100], id="explicit-order"),
    pytest.param("", ("Store", "POS"), None, "subselect", "base_amount", ["US", "GB"],
                 ["Store", "POS"], [None, None, None, 100], id="year-subselect-explicit-order"),
    pytest.param("", None, ("Store", "POS"), "subselect", "base_amount", ["US", "AE"],
                 ["POS", "Store"], [None, None, 60, None], id="year-and-channel-subselect"),
    pytest.param("", None, ("Store", "POS"), "slicer", "base_amount", ["US", "AE"],
                 ["POS", "Store"], [None, None, 60, None], id="selected-subcube"),
    pytest.param("", None, None, "subselect", "base_amount", ["US", "GB"],
                 ["POS", "Store", "Web"], [None, None, 95, 100, None, 0], id="year-subselect"),
    pytest.param("", None, None, "conditional", "base_amount", ["US", "GB"],
                 ["POS", "Store", "Web"], [None, None, 95, 100, None, 0], id="conditional-year-subselect"),
    pytest.param("", None, None, "slicer", "One", ["US", "GB"],
                 ["POS", "Store", "Web"], [1] * 6, id="calculated-without-pruning"),
    pytest.param("NON EMPTY ", None, None, "slicer", "One", ["US", "GB"],
                 ["POS", "Store", "Web"], [1] * 6, id="calculated-presence"),
])
async def test_rank_slicer_preserves_opposite_axis_members(
    breakdown_facts, monkeypatch, column_prefix, explicit, selected, year_context,
    measure, countries, channels, cells,
):
    # The optional member catalogue can fail independently of governed Execute.
    async def unavailable_catalogue(*_args, **_kwargs):
        raise ConnectionError("member catalogue unavailable")

    monkeypatch.setattr("src.dax.xmla_server.get_dimension_members", unavailable_catalogue)

    def channel_set(names):
        return "{" + ", ".join(f"[Dimensions].[channel_name].&[{name}]" for name in names) + "}"

    cube = f"[{CATALOG}]"
    if selected:
        cube = f"(SELECT {channel_set(selected)} ON 0 FROM {cube})"
    year_level = "[business_date_calendar_year].[business_date_calendar_year]"
    year = f"{year_level}.&[2026]"
    slicer = ""
    if year_context == "slicer":
        slicer = f" WHERE ({year})"
    else:
        selection = f"{{{year}}}"
        if year_context == "conditional":
            selection = f"Iif(1=1, {selection}, {{{year_level}.&[2025]}})"
        cube = f"(SELECT {selection} ON 0 FROM {cube})"
    breakdown = channel_set(explicit) if explicit else "[Dimensions].[channel_name].Members"
    with_member = "WITH MEMBER [Measures].[One] AS 1 " if measure == "One" else ""
    data = parse_dataset(await execute(
        f"{with_member}SELECT {column_prefix}CrossJoin({breakdown}, "
        f"{{[Measures].[{measure}]}}) ON COLUMNS, "
        "BottomCount([Dimensions].[country_code].Members, 2, [Measures].[base_amount]) ON ROWS "
        f"FROM {cube}{slicer}",
        session_id=SID,
    ))

    assert data.fault is None, data.fault
    assert data.captions("Axis1") == [(country,) for country in countries]
    assert data.captions("Axis0") == [(channel, measure) for channel in channels]
    assert {
        ordinal: None if cell is None else float(cell) for ordinal, cell in data.cells.items()
    } == dict(enumerate(cells))


@pytest.mark.parametrize("breakdown_facts", ["sparse-regions"], indirect=True)
@pytest.mark.parametrize("axis_prefix, region_set, incomplete", [
    pytest.param("", "[Dimensions].[region_code].Members", False, id="complete"),
    pytest.param("NON EMPTY ", "[Dimensions].[region_code].Members", False, id="non-empty"),
    pytest.param("NON EMPTY ", "{[Dimensions].[region_code].Members}", False, id="braced-level"),
    pytest.param("", "[Dimensions].[region_code].Members", True, id="incomplete-domain"),
])
async def test_ranked_calculation_covers_standalone_level_members(
    breakdown_facts, monkeypatch, axis_prefix, region_set, incomplete,
):
    if incomplete:
        async def execute_query(**kwargs):
            result = await breakdown_facts(**kwargs)
            return {**result, "truncated": True} if result["columns"] == ["region_code"] else result

        monkeypatch.setattr("src.dax.xmla_server.execute_query", execute_query)

    data = parse_dataset(await execute(
        f"WITH MEMBER [Measures].[One] AS 1 SELECT {axis_prefix}CrossJoin(CrossJoin("
        "BottomCount([Dimensions].[country_code].Members, 2, [Measures].[base_amount]), "
        "[Dimensions].[channel_name].Members), {[Measures].[One], [Measures].[base_amount]}) ON 0, "
        f"{axis_prefix}{region_set} ON 1 FROM [{CATALOG}]",
        session_id=SID,
    ))

    if incomplete:
        assert data.fault and "member domain requires a complete set" in data.fault
        assert not data.cells
        return

    assert data.fault is None, data.fault
    positions = [
        (country, channel, measure)
        for country in ("US", "GB")
        for channel in ("POS", "Store", "Web")
        for measure in ("One", "base_amount")
    ]
    if axis_prefix:
        # The base measure is empty across all regions at these three positions.
        positions = [position for index, position in enumerate(positions) if index not in {1, 3, 9}]
        cells = {row * 9 + column: 1 for row in range(3) for column in (0, 1, 2, 4, 6, 7)}
        cells.update({14: 100, 17: 0, 21: 95})
    else:
        cells = dict.fromkeys(range(0, 36, 2), 1)
        cells.update({19: 100, 23: 0, 29: 95})
    assert data.captions("Axis0") == positions
    # East has no fact rows for the ranked countries.
    assert data.captions("Axis1") == [("East",), ("North",), ("West",)]
    assert {ordinal: float(cell) for ordinal, cell in data.cells.items() if cell is not None} == cells


@pytest.mark.parametrize("breakdown_facts", ["sparse-regions"], indirect=True)
@pytest.mark.parametrize("regions, restricted, expected_regions", [
    pytest.param(("North", "East"), False, [("North",), ("East",)], id="written-order"),
    pytest.param(("East", "Missing"), False, None, id="unknown-member"),
    pytest.param(("North", "East"), True, [("North",)], id="subcube-restriction"),
])
async def test_ranked_calculation_covers_explicit_independent_members(
    breakdown_facts, regions, restricted, expected_regions,
):
    def region_set(*regions):
        return "{" + ", ".join(f"[Dimensions].[region_code].&[{region}]" for region in regions) + "}"

    cube = f"[{CATALOG}]"
    if restricted:
        cube = f"(SELECT {region_set('North', 'West')} ON 0 FROM {cube})"
    data = parse_dataset(await execute(
        "WITH MEMBER [Measures].[Filled] AS 'CoalesceEmpty([Measures].[base_amount], 1)' "
        "SELECT CrossJoin(CrossJoin("
        "BottomCount([Dimensions].[country_code].Members, 2, [Measures].[base_amount]), "
        "[Dimensions].[channel_name].Members), {[Measures].[Filled]}) ON 0, "
        f"NON EMPTY {region_set(*regions)} ON 1 FROM {cube}",
        session_id=SID,
    ))

    if expected_regions is None:
        assert data.fault and "could not resolve its explicit members" in data.fault
        assert not data.cells
        return

    assert data.fault is None, data.fault
    countries = ("AE", "US") if restricted else ("US", "GB")
    assert data.captions("Axis0") == [
        (country, channel, "Filled") for country in countries for channel in ("POS", "Store", "Web")
    ]
    assert data.captions("Axis1") == expected_regions
    cells = [1] * 6 if restricted else [
        1, 1, 1, 100, 1, 0,
        1, 1, 1, 1, 1, 1,
    ]
    assert {ordinal: float(cell) for ordinal, cell in data.cells.items()} == dict(enumerate(cells))


@pytest.mark.parametrize("breakdown_facts", ["sparse"], indirect=True)
async def test_ranked_calculation_keeps_operand_errors_at_factless_coordinates(breakdown_facts, monkeypatch):
    from src.router_client import MEASURE_UNDEFINED_AT_GRAIN, QueryRouterError

    reason = "eligible_amount needs a date field."

    async def execute_at_grain(**kwargs):
        if '"eligible_amount"' in kwargs["sql"]:
            raise QueryRouterError(
                reason, 422,
                error_type=MEASURE_UNDEFINED_AT_GRAIN, measures=("eligible_amount",),
            )
        return await breakdown_facts(**kwargs)

    monkeypatch.setattr("src.dax.xmla_server.execute_query", execute_at_grain)
    body = await execute(
        "WITH MEMBER [Measures].[Eligibility] AS 'CoalesceEmpty([Measures].[eligible_amount], 1)' "
        "SELECT {[Measures].[Eligibility]} ON 0, CrossJoin("
        "BottomCount([Dimensions].[country_code].Members, 2, [Measures].[base_amount]), "
        f"[Dimensions].[channel_name].Members) ON 1 FROM [{CATALOG}]",
        session_id=SID,
    )

    data = parse_dataset(body)
    assert data.fault is None, data.fault
    assert data.captions("Axis1") == [
        (country, channel) for country in ("US", "GB") for channel in ("POS", "Store", "Web")
    ]
    ns = f"{{{MD}}}"
    errors = {
        int(cell.attrib["CellOrdinal"]): cell.findtext(f"{ns}Value/{ns}Error/{ns}Description")
        for cell in ET.fromstring(body).iter(f"{ns}Cell")
    }
    assert errors == dict.fromkeys(range(6), reason)


@pytest.mark.parametrize("breakdown_facts", ["outside-only"], indirect=True)
@pytest.mark.parametrize("count, calculated, incomplete, nonempty_filter, countries, grid", [
    pytest.param(1, False, False, False, ["ZZ"], [[None, None, None]], id="empty-winner"),
    pytest.param(2, True, False, False, ["US", "ZZ"], [[None, None, 95], [None, None, None]], id="calculated"),
    pytest.param(2, True, True, False, [], [], id="incomplete-domain"),
    pytest.param(2, False, False, True, ["US", "GB"], [[None, None, 95], [100, None, 0]], id="filtered"),
])
async def test_bottom_count_requires_complete_members_independent_of_the_period(
    breakdown_facts, monkeypatch, count, calculated, incomplete, nonempty_filter, countries, grid,
):
    async def unavailable_catalogue(*_args, **_kwargs):
        raise ConnectionError("member catalogue unavailable")

    async def execute_query(**kwargs):
        result = await breakdown_facts(**kwargs)
        if incomplete and result["columns"] == ["country_code"]:
            return {**result, "truncated": True}
        return result

    monkeypatch.setattr("src.dax.xmla_server.get_dimension_members", unavailable_catalogue)
    monkeypatch.setattr("src.dax.xmla_server.execute_query", execute_query)
    definition = (
        "WITH MEMBER [Measures].[RankAmount] AS 'CoalesceEmpty([Measures].[base_amount], 99)' "
        if calculated else ""
    )
    rank_measure = "RankAmount" if calculated else "base_amount"
    candidate_set = "[Dimensions].[country_code].Members"
    if nonempty_filter:
        candidate_set = f"Filter({candidate_set}, Not IsEmpty([Measures].[base_amount]))"
    data = parse_dataset(await execute(
        f"{definition}SELECT CrossJoin([Dimensions].[channel_name].Members, "
        "{[Measures].[base_amount]}) ON 0, "
        f"BottomCount({candidate_set}, {count}, [Measures].[{rank_measure}]) ON 1 "
        f"FROM [{CATALOG}] WHERE ([business_date_calendar_year].[business_date_calendar_year].&[2026])",
        session_id=SID,
    ))

    if incomplete:
        assert data.fault == (
            "The ranking query returned an incomplete set. Narrow the report filters and retry."
        )
    else:
        assert data.fault is None, data.fault
        assert data.captions("Axis1") == [(country,) for country in countries]
        assert [[None if cell is None else float(cell) for cell in row] for row in data.grid()] == grid


@pytest.mark.parametrize("breakdown_facts", ["sparse"], indirect=True)
@pytest.mark.parametrize("axis, axis_form, expected", [
    (1, "{joined}", [("US", None), ("GB", 100)]),
    (0, "{joined}", [("US", None), ("GB", 100)]),
    (1, "NON EMPTY {joined}", [("GB", 100)]),
    (1, "NonEmpty(Hierarchize({joined}), {{[Measures].[base_amount]}})", [("GB", 100)]),
])
async def test_ranked_crossjoin_keeps_calculated_breakdown_members(breakdown_facts, axis, axis_form, expected):
    joined = (
        "CrossJoin(BottomCount([Dimensions].[country_code].Members, 2, [Measures].[base_amount]), "
        "{[Dimensions].[channel_name].[Combined]})"
    )
    axes = ["{[Measures].[base_amount]}"] * 2
    axes[axis] = axis_form.format(joined=joined)
    data = parse_dataset(await execute(
        "WITH MEMBER [Dimensions].[channel_name].[Combined] AS "
        "'Aggregate({[Dimensions].[channel_name].&[POS], [Dimensions].[channel_name].&[Store]})' "
        f"SELECT {axes[0]} ON 0, {axes[1]} ON 1 FROM [{CATALOG}]", session_id=SID,
    ))

    assert data.fault is None, data.fault
    assert data.captions(f"Axis{axis}") == [(country, "Combined") for country, _ in expected]
    assert {ordinal: None if cell is None else float(cell) for ordinal, cell in data.cells.items()} == {
        ordinal: value for ordinal, (_, value) in enumerate(expected)
    }


@pytest.mark.parametrize("breakdown_facts", ["sparse"], indirect=True)
@pytest.mark.parametrize("expression, supported", [
    ("[Measures].[eligible_amount]", True),
    ("CoalesceEmpty([Measures].[eligible_amount], 0)", False),
])
async def test_ranked_crossjoin_requires_proven_presence_for_a_calculated_measure(breakdown_facts, expression, supported):
    data = parse_dataset(await execute(
        f"WITH MEMBER [Measures].[Eligibility] AS '{expression}' "
        "SELECT {[Measures].[base_amount]} ON 0, NonEmpty(CrossJoin("
        "BottomCount([Dimensions].[country_code].Members, 2, [Measures].[base_amount]), "
        "[Dimensions].[channel_name].Members), {[Measures].[Eligibility]}) ON 1 "
        f"FROM [{CATALOG}]", session_id=SID,
    ))

    if supported:
        assert data.fault is None, data.fault
        assert data.captions("Axis1") == [("US", "Web"), ("GB", "POS")]
        assert [float(cell) for cell in data.cells.values()] == [95, 100]
    else:
        assert data.fault and "presence at coordinates without fact rows" in data.fault


@pytest.mark.parametrize("function, expected", [
    ("TopCount", [("AE", [60, 60]), ("GB", [100, 0])]),
    ("BottomCount", [("US", [0, 95]), ("GB", [100, 0])]),
])
@pytest.mark.parametrize("same_axis", [False, True])
async def test_count_ranks_members_before_breaking_them_down(breakdown_facts, function, expected, same_axis):
    measure = "{[Measures].[base_amount]}"
    ranked = f"{function}([Dimensions].[country_code].Members, 2, [Measures].[base_amount])"
    breakdown = "[Dimensions].[channel_name].Members"
    axes = (f"{measure} ON 0, CrossJoin({ranked}, {breakdown}) ON 1" if same_axis else
            f"CrossJoin({breakdown}, {measure}) ON 0, {ranked} ON 1")

    data = parse_dataset(await execute(f"SELECT {axes} FROM [{CATALOG}]", session_id=SID))

    assert data.fault is None, data.fault
    grid = [[None if cell is None else float(cell) for cell in row] for row in data.grid()]
    if same_axis:
        assert data.captions("Axis1") == [
            (country, channel) for country, _ in expected for channel in ("POS", "Web")
        ]
        assert grid == [[value] for _, values in expected for value in values]
    else:
        assert data.captions("Axis1") == [(country,) for country, _ in expected]
        assert data.captions("Axis0") == [("POS", "base_amount"), ("Web", "base_amount")]
        assert grid == [values for _, values in expected]


@pytest.mark.parametrize("candidate_set, rank_measure", [
    ("Hierarchize([Dimensions].[country_code].Members)", "base_amount"),
    ("Distinct([Dimensions].[country_code].Members)", "base_amount"),
    ("Distinct(Hierarchize([Dimensions].[country_code].Members, POST))", "eligible_amount"),
])
async def test_top_count_completes_wrapped_candidates_at_member_grain(breakdown_facts, candidate_set, rank_measure):
    data = parse_dataset(await execute(
        "SELECT {[Measures].[base_amount]} ON 0, CrossJoin("
        f"TopCount({candidate_set}, 2, [Measures].[{rank_measure}]), "
        f"[Dimensions].[channel_name].Members) ON 1 FROM [{CATALOG}]",
        session_id=SID,
    ))

    assert data.fault is None, data.fault
    assert data.captions("Axis1") == [("AE", "POS"), ("AE", "Web"), ("GB", "POS"), ("GB", "Web")]
    assert {ordinal: float(cell) for ordinal, cell in data.cells.items()} == {0: 60, 1: 60, 2: 100, 3: 0}


async def test_ranked_breakdown_and_measures_share_the_column_axis(breakdown_facts):
    data = parse_dataset(await execute(
        "SELECT CrossJoin(CrossJoin("
        "BottomCount([Dimensions].[country_code].Members, 2, [Measures].[base_amount]), "
        "[Dimensions].[channel_name].Members), "
        "{[Measures].[scaled_amount], [Measures].[base_amount]}) ON 0 "
        f"FROM [{CATALOG}]", session_id=SID,
    ))

    assert data.fault is None, data.fault
    assert data.captions("Axis0") == [
        (country, channel, measure)
        for country in ("US", "GB")
        for channel in ("POS", "Web")
        for measure in ("scaled_amount", "base_amount")
    ]
    assert [float(cell) for cell in data.grid()[0]] == [0, 0, 190, 95, 200, 100, 0, 0]


@pytest.mark.parametrize("function, count, expected", [
    ("TopCount", 2, [("AE", [60, 60]), ("GB", [100, 0])]),
    ("BottomCount", 3, [("US", [0, 95]), ("GB", [100, 0]), ("AE", [60, 60])]),
])
@pytest.mark.parametrize("wrapper", ["add_calculated", "non_empty", "filter"])
async def test_ranked_wrappers_with_channel_on_the_other_axis(breakdown_facts, function, count, expected, wrapper):
    ranked = f"{function}([Dimensions].[country_code].Members, {count}, [Measures].[base_amount])"
    if wrapper == "add_calculated":
        rows = f"AddCalculatedMembers({ranked})"
    else:
        rows = (f"NonEmpty({ranked}, {{[Measures].[eligible_amount]}})" if wrapper == "non_empty" else
                f"Filter({ranked}, Not IsEmpty([Measures].[eligible_amount]))")
        expected = [(country, values) for country, values in expected if country != "GB"]
    data = parse_dataset(await execute(
        "SELECT CrossJoin([Dimensions].[channel_name].Members, {[Measures].[base_amount]}) ON 0, "
        f"{rows} ON 1 FROM [{CATALOG}]", session_id=SID,
    ))

    assert data.fault is None, data.fault
    assert data.captions("Axis0") == [("POS", "base_amount"), ("Web", "base_amount")]
    assert data.captions("Axis1") == [(country,) for country, _ in expected]
    assert [[float(cell) for cell in row] for row in data.grid()] == [values for _, values in expected]


async def test_nonempty_checks_the_sliced_ranked_set_before_crossjoining(breakdown_facts):
    data = parse_dataset(await execute(
        "WITH MEMBER [Measures].[Eligibility] AS '[Measures].[eligible_amount]' "
        "SELECT {[Measures].[base_amount]} ON 0, "
        "CrossJoin(NonEmpty(AddCalculatedMembers(Head("
        "BottomCount([Dimensions].[country_code].Members, 3, [Measures].[base_amount]), 2)), "
        "[Measures].[Eligibility]), [Dimensions].[channel_name].Members) ON 1 "
        f"FROM [{CATALOG}]", session_id=SID,
    ))

    assert data.fault is None, data.fault
    assert data.captions("Axis1") == [("US", "POS"), ("US", "Web")]
    assert [[float(cell) for cell in row] for row in data.grid()] == [[0], [95]]


@pytest.mark.parametrize("definition, rows, reason", [
    (
        "MEMBER [Dimensions].[country_code].[Combined] AS "
        "'Aggregate({[Dimensions].[country_code].&[GB], [Dimensions].[country_code].&[US]})'",
        "AddCalculatedMembers({ranked})",
        "calculated dimension member",
    ),
    (
        "MEMBER [Measures].[Share] AS '[Measures].[base_amount] / (Axis(0).Item(0), [Measures].[base_amount])'",
        "NonEmpty({ranked}, {{[Measures].[Share]}})",
        "depends on the report axes",
    ),
])
async def test_ranked_wrapper_refuses_unprovable_membership(breakdown_facts, definition, rows, reason):
    ranked = "BottomCount([Dimensions].[country_code].Members, 2, [Measures].[base_amount])"
    data = parse_dataset(await execute(
        f"WITH {definition} "
        "SELECT CrossJoin([Dimensions].[channel_name].Members, {[Measures].[base_amount]}) ON 0, "
        f"{rows.format(ranked=ranked)} ON 1 FROM [{CATALOG}]", session_id=SID,
    ))

    assert data.fault and reason in data.fault


async def test_display_calculation_survives_independent_member_ranking(breakdown_facts):
    data = parse_dataset(await execute(
        "WITH MEMBER [Measures].[Doubled] AS '2 * [Measures].[base_amount]' "
        "SELECT CrossJoin([Dimensions].[channel_name].Members, {[Measures].[Doubled]}) ON 0, "
        "TopCount([Dimensions].[country_code].Members, 2, [Measures].[base_amount]) ON 1 "
        f"FROM [{CATALOG}]", session_id=SID,
    ))

    assert data.fault is None, data.fault
    assert data.captions("Axis0") == [("POS", "Doubled"), ("Web", "Doubled")]
    assert data.captions("Axis1") == [("AE",), ("GB",)]
    assert [[float(cell) for cell in row] for row in data.grid()] == [[120, 120], [200, 0]]


@pytest.mark.parametrize("breakdown_facts, column_prefix, expect_fault", [
    pytest.param(None, "", False, id="contextual-with-complete-cells"),
    pytest.param("sparse", "", True, id="unproven-contextual-value"),
    pytest.param("sparse", "NON EMPTY ", True, id="unproven-contextual-presence"),
], indirect=["breakdown_facts"])
async def test_count_ranks_by_calculated_measure_at_member_grain(breakdown_facts, column_prefix, expect_fault):
    data = parse_dataset(await execute(
        "WITH MEMBER [Measures].[Doubled] AS '2 * [Measures].[base_amount]' "
        "MEMBER [Measures].[Reversed] AS '0 - [Measures].[Doubled]' "
        "MEMBER [Measures].[ChannelChange] AS '[Measures].[base_amount] - "
        "([Measures].[base_amount], [Dimensions].[channel_name].CurrentMember.PrevMember)' "
        f"SELECT {column_prefix}CrossJoin([Dimensions].[channel_name].Members, {{[Measures].[ChannelChange]}}) ON 0, "
        "TopCount([Dimensions].[country_code].Members, 2, [Measures].[Reversed]) ON 1 "
        f"FROM [{CATALOG}]", session_id=SID,
    ))

    if expect_fault:
        assert data.fault and "at coordinates without fact rows" in data.fault
        return

    assert data.fault is None, data.fault
    assert data.captions("Axis1") == [("US",), ("GB",)]
    assert data.captions("Axis0") == [("POS", "ChannelChange"), ("Web", "ChannelChange")]
    assert [[float(cell) for cell in row] for row in data.grid()] == [[0, 95], [100, -100]]


async def test_count_refuses_incomplete_calculated_ranking_candidates(breakdown_facts, monkeypatch):
    async def execute_truncated(**kwargs):
        return {**await breakdown_facts(**kwargs), "truncated": True}

    monkeypatch.setattr("src.dax.xmla_server.execute_query", execute_truncated)
    data = parse_dataset(await execute(
        "WITH MEMBER [Measures].[Doubled] AS '2 * [Measures].[base_amount]' "
        "SELECT CrossJoin([Dimensions].[channel_name].Members, {[Measures].[base_amount]}) ON 0, "
        "TopCount([Dimensions].[country_code].Members, 2, [Measures].[Doubled]) ON 1 "
        f"FROM [{CATALOG}]", session_id=SID,
    ))

    assert data.fault and "ranking query returned an incomplete set" in data.fault


async def test_count_refuses_calculation_that_reads_the_display_axes(breakdown_facts):
    data = parse_dataset(await execute(
        "WITH MEMBER [Measures].[Share] AS "
        "'[Measures].[base_amount] / (Axis(0).Item(0), [Measures].[base_amount])' "
        "SELECT CrossJoin([Dimensions].[channel_name].Members, {[Measures].[base_amount]}) ON 0, "
        "TopCount([Dimensions].[country_code].Members, 2, [Measures].[Share]) ON 1 "
        f"FROM [{CATALOG}]", session_id=SID,
    ))

    assert data.fault and "depends on the report axes" in data.fault


async def test_count_refuses_to_drop_a_calculated_candidate_from_all_members(breakdown_facts):
    data = parse_dataset(await execute(
        "WITH MEMBER [Dimensions].[country_code].[GB and US] AS "
        "'Aggregate({[Dimensions].[country_code].&[GB], [Dimensions].[country_code].&[US]})' "
        "SELECT CrossJoin([Dimensions].[channel_name].Members, {[Measures].[base_amount]}) ON 0, "
        "TopCount([Dimensions].[country_code].AllMembers, 2, [Measures].[base_amount]) ON 1 "
        f"FROM [{CATALOG}]", session_id=SID,
    ))

    assert data.fault and "calculated dimension member" in data.fault


@pytest.mark.parametrize("layout", ["opposite_axis", "same_axis", "same_axis_prefix"])
async def test_distinct_preserves_rank_order_in_a_breakdown(breakdown_facts, layout):
    channels = "[Dimensions].[channel_name].Members"
    measure = "{[Measures].[base_amount]}"
    same_axis = layout != "opposite_axis"
    prefix = layout == "same_axis_prefix"
    definitions = "WITH MEMBER [Measures].[RankAmount] AS '2 * [Measures].[base_amount]' " if prefix else ""
    rank_measure = "[Measures].[RankAmount]" if prefix else "[Measures].[base_amount]"
    ranked = f"Distinct(BottomCount([Dimensions].[country_code].Members, 2, {rank_measure}))"
    if prefix:
        ranked = f"Head({ranked}, 1)"
    axes = (
        f"{measure} ON 0, CrossJoin({ranked}, {channels}) ON 1" if same_axis else
        f"CrossJoin({channels}, {measure}) ON 0, {ranked} ON 1"
    )
    data = parse_dataset(await execute(f"{definitions}SELECT {axes} FROM [{CATALOG}]", session_id=SID))

    assert data.fault is None, data.fault
    if same_axis:
        positions = [
            ("US", "POS"), ("US", "Web"), ("GB", "POS"), ("GB", "Web"),
        ]
        cells = [[0], [95], [100], [0]]
        size = 2 if prefix else 4
        assert data.captions("Axis1") == positions[:size]
        assert [[float(cell) for cell in row] for row in data.grid()] == cells[:size]
    else:
        assert data.captions("Axis1") == [("US",), ("GB",)]
        assert data.captions("Axis0") == [("POS", "base_amount"), ("Web", "base_amount")]
        assert [[float(cell) for cell in row] for row in data.grid()] == [[0, 95], [100, 0]]


@pytest.mark.asyncio
async def test_the_ranking_runs_as_one_governed_query_with_a_limit(router):
    await execute(_excel_value_filter("TopCount", 2), session_id=SID)
    ranked = [sql for sql in router.sql if "LIMIT 2" in sql]
    assert ranked and all("IS NOT NULL" in sql for sql in ranked)


@pytest.mark.asyncio
async def test_a_set_used_any_other_way_is_refused_clearly(router):
    statement = _excel_value_filter("TopCount", 2).replace(
        "[XL_Filter_HelperSet_0]), Not IsEmpty",
        "[XL_Filter_HelperSet_0]), [XL_Filter_Set_0].Current IS [XL_Filter_Set_0].Current AND Not IsEmpty",
    )
    data = parse_dataset(await execute(statement, session_id=SID))
    assert data.fault and "only the children of each member of the set can be ranked" in data.fault


_GROUP_CUBE = f'''CREATE SESSION CUBE [modely_XL_GROUPING1] FROM [{CATALOG}]
  (MEASURE [{CATALOG}].[base_amount],
   DIMENSION [{CATALOG}].[Dimensions].[country_code] HIDDEN AS _XL_GROUPING0,
   DIMENSION [Dimensions].[country_code] NOT_RELATED_TO_FACTS FROM _XL_GROUPING0
     (LEVEL [(All)], LEVEL [country_code1] GROUPING, LEVEL [country_code],
      GROUP [country_code1].[Group1]
        (MEMBER [Dimensions].[country_code].&[DE],
         MEMBER [Dimensions].[country_code].&[FR])))'''


@pytest.mark.asyncio
async def test_on_a_grouping_view_the_view_refuses_the_ranking(router):
    """Bug-11300 contract: a grouping view cannot rank; it says so clearly."""
    assert "Fault" not in await execute(_GROUP_CUBE, session_id=SID)
    data = parse_dataset(await execute(
        _excel_value_filter(
            "TopCount", 1, cube="modely_XL_GROUPING1",
            parents="[Dimensions].[country_code].[country_code1].Members",
            slicer="",  # Excel's grouped form has no slicer in the subselect
        ),
        session_id=SID,
    ))
    assert data.fault and "top or bottom filter is not available on a grouping view" in data.fault


@pytest.mark.asyncio
@pytest.mark.parametrize("function, limit, kept", [
    # Bug-12846 (was refused, Bug-11508). Total of the non-empty members: 42.
    ("TopPercent", 50, {"FR": 20.0, "DE": 10.0}),            # 20 < 21; 30 reaches it
    ("BottomPercent", 50, {"AE": 5.0, "US": 7.0, "DE": 10.0}),  # 5, 12, 22
    ("TopSum", 25, {"FR": 20.0, "DE": 10.0}),
    ("BottomSum", 10, {"AE": 5.0, "US": 7.0}),
])
async def test_percent_and_sum_filters_keep_the_members_that_reach_the_limit(router, function, limit, kept):
    """Members are taken in measure order until their running total reaches
    the percentage of the total or the sum, the crossing member included; the
    total row is the total of the kept members."""
    rows = _countries(await execute(_excel_value_filter(function, limit), session_id=SID))
    assert rows == {"All country_code": sum(kept.values()), **kept}


_GEO = "[Hierarchies].[Geography Channel]"
_CITY_FACTS = [
    {"country_code": "AE", "city_name": "Dubai", "channel_name": "Web", "base_amount": 1.0},
    {"country_code": "AE", "city_name": "Dubai", "channel_name": "POS", "base_amount": 2.0},
    {"country_code": "AE", "city_name": "Abu Dhabi", "channel_name": "Web", "base_amount": 4.0},
    {"country_code": "GB", "city_name": "London", "channel_name": "Web", "base_amount": 56.0},
    {"country_code": "GB", "city_name": "Leeds", "channel_name": "Web", "base_amount": 9.0},
]


@pytest.mark.asyncio
@pytest.mark.parametrize("parent_limit", [1, 2])
async def test_inner_field_ranking_keeps_each_parents_winner_within_budget(
    router, monkeypatch, parent_limit,
):
    """Bug-13685 and Bug-14155."""
    from src.dax import xmla_server

    setting = xmla_server.system_snapshot_get
    monkeypatch.setattr(
        xmla_server, "system_snapshot_get",
        lambda key: parent_limit if key == "gateway.xmla_ranked_parent_limit" else setting(key),
    )
    # Both cities in GB tie. Scan the tied candidates in reverse key order.
    facts = [dict(row, base_amount=56.0) if row["city_name"] == "Leeds" else row for row in _CITY_FACTS]
    fact_router = FactRouter(facts)
    fact_router._db.execute("CREATE INDEX city_order ON modely (country_code, city_name DESC)")
    install_modely(monkeypatch, fact_router)
    statement = (
        f"SELECT {{[Measures].[base_amount]}} ON COLUMNS, NON EMPTY {_GEO}.[City].Members "
        "ON ROWS "
        f"FROM (SELECT Generate(Hierarchize({_GEO}.[Country].Members) AS [XL_Filter_Set_0], "
        "TopCount(Filter(Except(DrilldownLevel([XL_Filter_Set_0].Current AS "
        "[XL_Filter_HelperSet_0], , 0), [XL_Filter_HelperSet_0]), "
        "Not IsEmpty([Measures].[base_amount])), 1, [Measures].[base_amount])) "
        f"ON COLUMNS FROM [{CATALOG}] WHERE ([Measures].[base_amount])) "
        "CELL PROPERTIES VALUE"
    )
    body = await execute(statement, session_id=SID)
    if parent_limit == 1:
        data = parse_dataset(body)
        assert data.fault and "limit of 1 parent members" in data.fault
        assert not data.cells
        assert all('"city_name"' not in sql for sql in fact_router.sql)
    else:
        assert _countries(body) == {"Abu Dhabi": 4.0, "Leeds": 56.0}


_CHANNEL_FACTS = [
    {"country_code": country, "channel_name": channel, "account_type": account, "base_amount": amount}
    for country, channel, account, amount in [
        ("AE", "Web", "CREDIT", 1.0), ("AE", "POS", "CREDIT", 9.0), ("AE", "ATM", "DEBIT", 4.0),
        ("GB", "Web", "CREDIT", 50.0), ("GB", "POS", "CREDIT", 2.0), ("GB", "ATM", "DEBIT", 60.0),
        ("US", "Web", "CREDIT", 3.0),
    ]
]


def _two_field_statement(ranking: str, *, count: int = 1, report_filter: str = "",
                         filtered: str = "FROM [{cube}] {where}") -> str:
    """Excel's statement for a Top 10 on the inner of two row fields, as captured."""
    def drill(field):
        return f"Hierarchize(AddCalculatedMembers({{DrilldownLevel({{[Dimensions].[{field}].[All]}})}}))"

    where = f"WHERE ({report_filter}[Measures].[base_amount])"
    children = ("Except(DrilldownLevel([XL_Filter_Set_1].Current AS [XL_Filter_HelperSet_1], , 1), "
                "[XL_Filter_HelperSet_1])")
    if ranking.endswith("Count"):
        children = f"Filter({children}, Not IsEmpty([Measures].[base_amount]))"
    return (
        f"SELECT NON EMPTY CrossJoin({drill('country_code')}, {drill('channel_name')}) "
        "DIMENSION PROPERTIES PARENT_UNIQUE_NAME,HIERARCHY_UNIQUE_NAME ON COLUMNS  "
        "FROM (SELECT Generate(CrossJoin(Hierarchize([Dimensions].[country_code].[country_code].Members), "
        "Hierarchize({[Dimensions].[channel_name].[All]})) AS [XL_Filter_Set_1], "
        f"{ranking}({children}, {count}, [Measures].[base_amount])) ON COLUMNS  "
        f"{filtered.format(cube=CATALOG, where=where)}{"" if filtered.endswith("{where}") else " " + where}) {where} CELL PROPERTIES VALUE"
    )


def _pairs(body: str) -> dict[tuple[str, str], float]:
    data = parse_dataset(body)
    assert data.fault is None, data.fault
    return {names: float(value) for names, value in zip(data.captions("Axis0"), data.grid()[0])
            if not any(name.startswith("All ") for name in names)}


_OUTER_TOP_TWO = (
    "FROM (SELECT Generate(Hierarchize({{[Dimensions].[country_code].[All]}}) AS [XL_Filter_Set_0], "
    "TopCount(Filter(Except(DrilldownLevel([XL_Filter_Set_0].Current AS [XL_Filter_HelperSet_0], , 0), "
    "[XL_Filter_HelperSet_0]), Not IsEmpty([Measures].[base_amount])), 2, [Measures].[base_amount])) "
    "ON COLUMNS  FROM [{cube}] {where})"
)


@pytest.mark.asyncio
@pytest.mark.parametrize("options, expected", [
    ({"ranking": "TopCount"}, {("AE", "POS"): 9.0, ("GB", "ATM"): 60.0, ("US", "Web"): 3.0}),
    ({"ranking": "BottomCount"}, {("AE", "Web"): 1.0, ("GB", "POS"): 2.0, ("US", "Web"): 3.0}),
    ({"ranking": "TopPercent", "count": 60},
     {("AE", "POS"): 9.0, ("GB", "ATM"): 60.0, ("GB", "Web"): 50.0, ("US", "Web"): 3.0}),
    ({"ranking": "TopCount", "report_filter": "[Dimensions].[account_type].[All],"},
     {("AE", "POS"): 9.0, ("GB", "ATM"): 60.0, ("US", "Web"): 3.0}),
    ({"ranking": "TopCount", "report_filter": "[Dimensions].[account_type].[CREDIT],"},
     {("AE", "POS"): 9.0, ("GB", "Web"): 50.0, ("US", "Web"): 3.0}),
    ({"ranking": "TopCount", "filtered": _OUTER_TOP_TWO}, {("AE", "POS"): 9.0, ("GB", "ATM"): 60.0}),
], ids=["top", "bottom", "percent", "report-filter-all", "report-filter-member", "outer-top-two"])
async def test_a_ranking_on_the_inner_of_two_fields_keeps_the_best_of_each_outer_member(
    monkeypatch, router, options, expected,
):
    install_modely(monkeypatch, FactRouter(_CHANNEL_FACTS))
    assert _pairs(await execute(_two_field_statement(**options), session_id=SID)) == expected


_RANKED_FACTS = [
    {"country_code": country, "channel_name": channel, "account_type": "CREDIT", "base_amount": amount}
    for country, amounts in {
        # Written against the key order: equal amounts must still rank by key.
        "AE": {"Web": 5.0, "POS": 5.0, "ATM": 5.0, "App": None},
        "DE": {"Web": -4.0, "POS": 3.0, "ATM": 0.0},
        "FR": {"Web": None, "POS": -2.0},
        "GB": {"Web": 0.1, "POS": 0.2, "ATM": 0.3, "App": 0.3},
        "US": {"Web": 7.0},
    }.items() for channel, amount in amounts.items()
]


@pytest.mark.asyncio
@pytest.mark.parametrize("ranking, count", [
    ("TopCount", 1), ("TopCount", 2), ("BottomCount", 2), ("TopPercent", 40), ("BottomPercent", 40),
    ("TopSum", 1), ("BottomSum", 1),
])
async def test_ranking_all_parents_together_keeps_what_each_parent_alone_keeps(monkeypatch, router, ranking, count):
    """Bug-19603: one read of all outer members, however many there are, with
    the order, the ties and the empty members of a ranking of one outer member."""
    from src.dax import mdx_value_filter_sets

    statement = _two_field_statement(ranking, count=count)
    kept, reads = {}, {}
    for name, facts in (("few", [row for row in _RANKED_FACTS if row["country_code"] in {"AE", "DE"}]),
                        ("all", _RANKED_FACTS), ("alone", _RANKED_FACTS)):
        if name == "alone":
            monkeypatch.setattr(mdx_value_filter_sets, "child_ranking", lambda *_args: None)
        source = FactRouter(facts)
        install_modely(monkeypatch, source)
        kept[name] = _pairs(await execute(statement, session_id=SID))
        reads[name] = len(source.sql)
    assert kept["all"] == kept["alone"]
    assert kept["few"] == {pair: value for pair, value in kept["all"].items() if pair[0] in {"AE", "DE"}}
    assert reads["few"] == reads["all"] < reads["alone"]


@pytest.mark.asyncio
async def test_parents_are_ranked_one_by_one_when_their_children_exceed_the_result_limit(monkeypatch, router):
    source = FactRouter(_CHANNEL_FACTS)
    install_modely(monkeypatch, source)

    async def limited(**kwargs):
        result = await source(**kwargs)
        group = kwargs["sql"].partition("GROUP BY")[2]
        crossed = "country_code" in group and "channel_name" in group
        return {**result, "truncated": crossed and len(result["rows"]) > 3}

    monkeypatch.setattr("src.dax.xmla_server.execute_query", limited)
    assert _pairs(await execute(_two_field_statement("TopCount"), session_id=SID)) == {
        ("AE", "POS"): 9.0, ("GB", "ATM"): 60.0, ("US", "Web"): 3.0,
    }


def test_equal_rounded_currency_values_at_the_cut_are_left_to_the_source():
    """A currency cell has four decimals; the source may still tell them apart."""
    from decimal import Decimal

    from src.dax.mdx_ranked_sets import ChildRanking

    rows = [("a", Decimal("1.0000"), None), ("b", Decimal("2.0000"), None), ("c", Decimal("1.0000"), None)]
    assert ChildRanking("TopCount", Decimal(1), "[Measures].[m]", True).choose(rows) == ["b"]
    assert ChildRanking("TopCount", Decimal(2), "[Measures].[m]", True).choose(rows) is None
    assert ChildRanking("TopCount", Decimal(3), "[Measures].[m]", True).choose(rows) == ["b", "a", "c"]


@pytest.mark.asyncio
async def test_a_ranking_inside_two_outer_fields(monkeypatch, router):
    """Excel nests the crossed sets and counts the ranked field from 0: here it is 2."""
    install_modely(monkeypatch, FactRouter(_CHANNEL_FACTS))
    account = "[Dimensions].[account_type]"
    statement = _two_field_statement("TopCount")
    for before, after in (
        ("SELECT NON EMPTY CrossJoin(", f"SELECT NON EMPTY CrossJoin(CrossJoin({{{account}.[account_type].Members}}, "),
        ("DrilldownLevel({[Dimensions].[country_code].[All]})}))", "DrilldownLevel({[Dimensions].[country_code].[All]})})))"),
        ("Generate(CrossJoin(", f"Generate(CrossJoin(CrossJoin(Hierarchize({account}.[account_type].Members), "),
        ("[country_code].Members)", "[country_code].Members))"),
        ("[XL_Filter_HelperSet_1], , 1)", "[XL_Filter_HelperSet_1], , 2)"),
    ):
        assert statement.count(before) == 1
        statement = statement.replace(before, after)
    assert _pairs(await execute(statement, session_id=SID)) == {
        ("CREDIT", "AE", "POS"): 9.0, ("CREDIT", "GB", "Web"): 50.0, ("CREDIT", "US", "Web"): 3.0,
        ("DEBIT", "AE", "ATM"): 4.0, ("DEBIT", "GB", "ATM"): 60.0,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("limit", [2, 3])
async def test_the_parent_limit_holds_for_two_fields(monkeypatch, router, limit):
    from src.dax import xmla_server

    setting = xmla_server.system_snapshot_get
    monkeypatch.setattr(
        xmla_server, "system_snapshot_get",
        lambda key: limit if key == "gateway.xmla_ranked_parent_limit" else setting(key))
    install_modely(monkeypatch, FactRouter(_CHANNEL_FACTS))
    data = parse_dataset(await execute(_two_field_statement("TopCount"), session_id=SID))
    assert (data.fault is None) if limit == 3 else ("limit of 2 parent members" in data.fault)


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [401, 403])
@pytest.mark.parametrize("statement", [
    pytest.param(_excel_value_filter("TopCount", 1, parents="[Dimensions].[country_code].Members"),
                 id="inner-field"),
    pytest.param("SELECT {[Measures].[base_amount]} ON 0, "
                 "TopPercent([Dimensions].[country_code].Members, 50, [Measures].[base_amount]) "
                 f"ON 1 FROM [{CATALOG}]", id="ranked-values"),
    pytest.param("SELECT {[Measures].[base_amount]} ON 0, "
                 "CrossJoin(TopCount([Dimensions].[country_code].Members, 2, [Measures].[base_amount]), "
                 f"[Dimensions].[channel_name].Members) ON 1 FROM [{CATALOG}]", id="breakdown"),
    pytest.param("SELECT {[Measures].[base_amount]} ON 0, "
                 "CrossJoin(Filter([Dimensions].[country_code].[country_code].Members, "
                 f"[Measures].[base_amount] > 10), [Dimensions].[channel_name].Members) ON 1 FROM [{CATALOG}]",
                 id="nested-filter"),
    pytest.param("WITH SET s AS NonEmpty([Dimensions].[country_code].[country_code].Members) "
                 f"SELECT s ON 0 FROM [{CATALOG}]", id="non-empty"),
    pytest.param(f"SELECT Head([Dimensions].[country_code].Members, 1) ON 0 FROM [{CATALOG}]",
                 id="position"),
    pytest.param(f"SELECT {{[Measures].[base_amount]}} ON 0 FROM [{CATALOG}] "
                 "WHERE (TopCount([Dimensions].[country_code].Members, 1, [Measures].[base_amount]))",
                 id="slicer"),
    pytest.param("SELECT {[Measures].[base_amount]} ON 0, {[Hierarchies].[Geography Channel].[All], "
                 f"[Hierarchies].[Geography Channel].[Country].&[AE]}} ON 1 FROM [{CATALOG}]",
                 id="listed-rollup"),
])
async def test_set_reads_preserve_governed_faults(breakdown_facts, monkeypatch, statement, status):
    from src.dax import xmla_server
    from src.router_client import QueryRouterError

    async def refused(**_kwargs):
        raise QueryRouterError("Access denied for this persona at https://router.internal/execute", status)

    monkeypatch.setattr(xmla_server, "execute_query", refused)
    response = await execute_response(statement, session_id=SID)
    assert response.status_code == status, response.body
    challenge = 'Basic realm="Analysis Services"' if status == 401 else None
    assert response.headers.get("www-authenticate") == challenge
    expected = "Authentication required." if status == 401 else "Access denied for this persona at <redacted-url>"
    assert parse_dataset(response.body.decode("utf-8")).fault == expected
    assert b"router.internal" not in response.body
    assert ET.fromstring(response.body).find(f".//{{{MD}}}CellData") is None


@pytest.mark.asyncio
async def test_dimension_sliced_parent_queries_select_the_ranking_measures_fact_group(router, monkeypatch):
    """Sales and Budget share Country, City and Channel (Bug-11959, Bug-17335).

    Replay actual Execute MDX and check its emitted SQL against the real
    router's group selector in its own interpreter (both services own `src`).
    Member restoration uses the group of the measured query. The POS row
    also proves the ranking is still limited to Web.
    """
    import asyncio
    import json
    import os
    import sys
    import uuid
    from pathlib import Path

    import httpx

    from src import router_client

    facts = [dict(row, base_amount=200.0) if row["channel_name"] == "POS" else row
             for row in _CITY_FACTS]
    sales = FactRouter(facts)
    install_modely(monkeypatch, sales)
    sales_group = str(uuid.uuid4())
    requests = []

    async def execute_in_group(request):
        assert request.url.path.endswith("/execute")
        body = json.loads(request.content)
        sql, fact_group_id = body["raw_query"], body.get("fact_group_id")
        requests.append((sql, fact_group_id))
        answer = await sales(sql=sql, grouping_sets=body.get("grouping_sets"))
        if "base_amount" in sql or fact_group_id is not None:
            answer["executed_fact_group_id"] = fact_group_id or sales_group
        return httpx.Response(200, json=answer)

    client_type = httpx.AsyncClient
    monkeypatch.setattr(router_client.httpx, "AsyncClient",
                        lambda **kwargs: client_type(transport=httpx.MockTransport(execute_in_group), **kwargs))
    monkeypatch.setattr("src.dax.xmla_server.execute_query", router_client.execute_query)
    statement = (
        f"SELECT {{[Measures].[base_amount]}} ON COLUMNS, NON EMPTY {_GEO}.[City].Members ON ROWS "
        f"FROM (SELECT Generate(Hierarchize({_GEO}.[Country].Members) AS [XL_Filter_Set_0], "
        "TopCount(Filter(Except(DrilldownLevel([XL_Filter_Set_0].Current AS "
        "[XL_Filter_HelperSet_0], , 0), [XL_Filter_HelperSet_0]), "
        "Not IsEmpty([Measures].[base_amount])), 1, [Measures].[base_amount])) "
        f"ON COLUMNS FROM [{CATALOG}] WHERE ([Dimensions].[channel_name].[Web]))"
    )
    assert _countries(await execute(statement, session_id=SID)) == {"Abu Dhabi": 4.0, "London": 56.0}
    assert sales.sql
    assert any(group == sales_group and "base_amount" not in sql for sql, group in requests)
    query_router = Path(__file__).resolve().parents[2] / "query-router"
    program = '''
import json, sys
from types import SimpleNamespace
from test_phase3_fact_group_selection import _shape, _group, _bound, _id
from src.parsing.sql_parser import parse_sql_to_ir
from src.semantic.snapshot_resolver import select_fact_group_for_bound_query
shape = _shape(groups=[])
sales, lookup = shape.tables_by_id
budget = _id()
shape.tables_by_id[budget] = {'id': budget, 'table_type': 'fact'}
sales_group, budget_group = sys.argv[1], _id()
shape.fact_groups = [dict(_group(sales_group, sales, lookup), name='Sales'),
                     dict(_group(budget_group, budget, lookup), name='Budget')]
amount = shape.measures[0]
shape.measures = [SimpleNamespace(**{**amount, 'name': 'base_amount'})]
budget_column = _id()
shape.columns_by_id[budget_column] = {'id': budget_column, 'model_table_id': budget, 'column_name': 'budget_amount'}
shape.measures.append(SimpleNamespace(id=_id(), name='budget_amount', source_column_id=budget_column, measure_type='standard'))
dimension = shape.dimensions[0]
shape.dimensions = []
for name in ('country_code', 'city_name', 'channel_name'):
    column = _id()
    shape.columns_by_id[column] = {'id': column, 'model_table_id': lookup, 'column_name': name}
    shape.dimensions.append(SimpleNamespace(**{**dimension, 'id': _id(), 'name': name, 'source_column_id': column}))
for sql, requested_group in json.loads(sys.stdin.read()):
    bound = _bound(shape)
    bound.logical_query = parse_sql_to_ir(sql, 'model-1')
    bound.resolved_measures = [m for m in shape.measures if m.name in bound.logical_query.requested_measures]
    bound.resolved_dimensions = [d for d in shape.dimensions if d.name in bound.logical_query.requested_dimensions]
    bound.resolved_filter_dimensions_by_name = {d.name: d for d in shape.dimensions
        if any(f.dimension_name == d.name for f in bound.logical_query.filters)}
    assert select_fact_group_for_bound_query(
        bound, model_label='Sales and Budget', requested_fact_group_id=requested_group,
    ) == sales_group, sql
print('All emitted parent/ranking/report queries selected Sales')
'''
    process = await asyncio.create_subprocess_exec(
        sys.executable, "-c", program, sales_group, cwd=query_router,
        env={**os.environ, "PYTHONPATH": os.pathsep.join((str(query_router), str(query_router / "tests"), str(query_router.parents[1])))},
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    stdout, stderr = await process.communicate(json.dumps(requests).encode())
    assert process.returncode == 0, stderr.decode()
    assert "selected Sales" in stdout.decode()


def test_a_subselect_without_a_slicer_is_read_for_the_ranking_measure():
    """A model with several sources needs a measure to know which to read."""
    from src.dax.mdx_value_filter_sets import _context_statement, _generate_calls

    statement = _excel_value_filter("TopCount", 1, slicer="")
    (call,) = _generate_calls(statement)
    assert _context_statement(statement, call).endswith(
        "FROM [" + CATALOG + "] WHERE ([Measures].[base_amount])"
    )
    with_slicer = _excel_value_filter("TopCount", 1)
    (call,) = _generate_calls(with_slicer)
    assert _context_statement(with_slicer, call).count("WHERE") == 1


@pytest.mark.parametrize("slicer", [
    "[Dimensions].[channel_name].[Web]",
    "([Dimensions].[channel_name].[Web])",
    "({[Dimensions].[channel_name].[Web], [Dimensions].[channel_name].[POS]})",
])
def test_dimension_only_slicer_keeps_its_members_and_the_ranking_measure(slicer):
    """Bug-11959: WHERE presence says nothing about a measure coordinate."""
    from src.dax.mdx_value_filter_sets import _context_statement, _generate_calls
    from src.dax.ts_mdx_parser import parse_mdx

    statement = _excel_value_filter("TopCount", 1, slicer=" WHERE " + slicer)
    (call,) = _generate_calls(statement)
    context = _context_statement(statement, call)
    parsed = parse_mdx(context)
    assert parsed.where_members[0].parts == ["Measures", "base_amount"]
    assert [m.parts[-1] for m in parsed.where_members[1:]] == (
        ["Web", "POS"] if "POS" in slicer else ["Web"]
    )
    assert context.count("WHERE") == 1


def test_existing_measure_coordinate_is_preserved_after_a_dimension():
    from src.dax.mdx_value_filter_sets import _context_statement, _generate_calls

    slicer = "([Dimensions].[channel_name].[Web], [Measures].[budget_amount])"
    statement = _excel_value_filter("TopCount", 1, slicer=" WHERE " + slicer)
    (call,) = _generate_calls(statement)
    context = _context_statement(statement, call)
    assert context.endswith("WHERE " + slicer)


@pytest.mark.asyncio
async def test_filtering_a_grouped_field_does_not_bring_it_under_the_member_limit(
    router, monkeypatch,
):
    """Bug-11342: a grouped view reads every item of the field, whatever the
    PivotTable filters, so the refusal says to group in the model."""
    from src.dax import xmla_server

    monkeypatch.setattr(xmla_server, "_member_page_limit", lambda: 3)
    assert "Fault" not in await execute(_GROUP_CUBE, session_id=SID)
    data = parse_dataset(await execute(
        "SELECT {[Measures].[base_amount]} ON COLUMNS, "
        "NON EMPTY [Dimensions].[country_code].[country_code].Members ON ROWS "
        "FROM (SELECT {[Dimensions].[country_code].[country_code].&[DE], "
        "[Dimensions].[country_code].[country_code].&[FR]} ON COLUMNS "
        "FROM [modely_XL_GROUPING1])",
        session_id=SID,
    ))
    assert data.fault and "even when the PivotTable is filtered" in data.fault
