"""The shape of an MDX answer: which tuples an axis holds, in which order, how
each member is named and parented, and what a statement is refused for.

Each test sends a statement through the real Execute path with only the query
router replaced by an in-memory fact table, and reads the MDDataSet back.

Test escape: the rollup tests placed hierarchies and flat fields in the order
detection returns them, listed a hierarchy level only beside rollups, and put
an All member alone on an axis; no test wrote a set name that does not exist
directly on an axis, ranked or filtered a set without asking for a measure, or
wrote a calculated measure whose result is text. Guard: this file. Tier: T2.
"""
from __future__ import annotations

import pytest
from defusedxml import ElementTree as ET

from modely_excel_support import MD, FactRouter, execute, flat_member_name, install_modely, modely_measures, parse_dataset
from src.dax.member_uname import canonical_member_uname, member_key_identity

_GEO = "[Hierarchies].[Geography Channel]"
_YEARS = "[Time].[business date quarter hierarchy]"
_COUNTRY = "[Dimensions].[country_code]"
_CHANNELS = "[Dimensions].[channel_name].[channel_name].Members"
_PROPS = " DIMENSION PROPERTIES PARENT_UNIQUE_NAME,HIERARCHY_UNIQUE_NAME"

# Two cities share the name Springfield under different countries.
_CITIES = (("AE", "Dubai"), ("DE", "Berlin"), ("DE", "Springfield"),
           ("GB", "London"), ("GB", "Springfield"))
_FACTS = [
    {"business_date_year": year, "business_date_quarter": 1,
     "country_code": country, "city_name": city, "channel_name": "Web",
     "base_amount": float(100 * (year - 2024) + 10 * index + 1)}
    for year in (2025, 2026)
    for index, (country, city) in enumerate(_CITIES)
]


def _total(**where) -> float:
    return sum(
        row["base_amount"] for row in _FACTS
        if all(row[column] == value for column, value in where.items())
    )


async def _answer(monkeypatch, statement: str, *, axis_format: str = "TupleFormat"):
    router = FactRouter(_FACTS)
    install_modely(monkeypatch, router)
    return parse_dataset(await execute(statement, axis_format=axis_format)), router


@pytest.mark.asyncio
@pytest.mark.parametrize("coordinate, totals", [
    ("([region].[(All)], [product].[(All)], [Measures].[Rate])", [82 / 15] * 4),
    ("([region].[(All)], [product].[(All)], [Measures].[Rate])", None),
    ("([product].[product].CurrentMember.Parent, [Measures].[Rate])", [8, 8, 4.2, 4.2]),
    ("(Axis(0).Item(0), [Measures].[Rate])", [8, 8, 4.2, 4.2]),
    ("(Axis(1).Item(0), [Measures].[Rate])", [3.4, 9.6, 3.4, 9.6]),
], ids=["grand", "undefined-input", "parent", "row", "column"])
async def test_workbook_ratio_uses_its_inputs_at_the_percentage_total_grain(monkeypatch, coordinate, totals):
    from src.dax import xmla_server

    facts = [
        {"region": region, "product": product, "sales": sales, "units": units}
        for region, product, sales, units in (
            ("East", "A", 10, 2), ("East", "B", 30, 3),
            ("West", "A", 24, 8), ("West", "B", 18, 2),
        )
    ]
    router = FactRouter(facts)
    install_modely(monkeypatch, router,
        dimensions=[{"id": name, "name": name} for name in ("region", "product")],
        measures=[{"id": name, "name": name, "default_agg": "sum"} for name in ("sales", "units")],
    )

    async def member_domain(_model, dimension, *_args, **_kwargs):
        return {
            "members": [{"value": value} for value in sorted({row[dimension] for row in facts})],
            "complete": True,
            "executed_deployed_version_id": "v1",
            "executed_deploy_epoch": 7,
        }

    monkeypatch.setattr(xmla_server, "get_dimension_members", member_domain)
    if totals is None:
        from src.router_client import MEASURE_UNDEFINED_AT_GRAIN, QueryRouterError

        async def router_with_undefined_total(**request):
            if "GROUP BY ()" in request["sql"]:
                raise QueryRouterError("An input is undefined at this grain.", 422,
                                       error_type=MEASURE_UNDEFINED_AT_GRAIN, measures=("units",))
            return await router(**request)

        monkeypatch.setattr(xmla_server, "execute_query", router_with_undefined_total)
    data = parse_dataset(await execute(
        "WITH MEMBER [Measures].[Ratio] AS '[Measures].[sales] / [Measures].[units]' "
        "MEMBER [Measures].[Rate] AS '[Measures].[Ratio] * 2' "
        f"MEMBER [Measures].[Share] AS '[Measures].[Rate] / {coordinate}' "
        "SELECT CrossJoin([product].[product].Members, {[Measures].[Share]}) ON 0, "
        "[region].[region].Members ON 1 FROM [modely]"
    ))
    assert data.fault is None, (data.fault, router.sql)
    cells = [cell for row in data.grid() for cell in row]
    if totals is None:
        assert cells == [None] * 4
    else:
        assert [float(cell) for cell in cells] == pytest.approx(
            [ratio / total for ratio, total in zip((5, 10, 3, 9), totals, strict=True)],
        )


@pytest.mark.asyncio
async def test_a_share_of_a_share_divides_by_the_value_of_the_all_member(monkeypatch):
    """The share at the All member is 1, so the outer share repeats it."""
    data, router = await _answer(monkeypatch,
        "WITH MEMBER [Measures].[Share] AS '[Measures].[base_amount] / "
        f"([Measures].[base_amount], {_GEO}.[All])' "
        "MEMBER [Measures].[OuterShare] AS '[Measures].[Share] / "
        f"([Measures].[Share], {_GEO}.[All])' "
        f"SELECT {{[Measures].[Share], [Measures].[OuterShare]}} ON 0, {_GEO}.[Country].Members ON 1 FROM [modely]",
    )
    assert data.fault is None, (data.fault, router.sql)
    shares = [_total(country_code=coordinate[0]) / _total() for coordinate in data.captions("Axis1")]
    assert [[float(cell) for cell in row] for row in data.grid()] == [pytest.approx([share] * 2) for share in shares]


def _install_declared_caption_router(monkeypatch, facts, *, country_captions, city_captions):
    from src.dax import xmla_server
    from modely_excel_support import modely_hierarchies

    router = FactRouter(facts)
    install_modely(monkeypatch, router)

    async def caption_router(*, caption_dimensions=None, **kwargs):
        # The governed resolver contract accepts a declared display caption
        # and returns rows carrying the stable key/caption pair. The fixture's
        # source table stores the key, so model that existing lookup at its
        # router boundary before executing the generated SQL.
        sql = kwargs.get("sql", "")
        canonical_country_keys = {str(row.get("country_code")) for row in facts}
        for key, caption in country_captions.items():
            # Stable keys win when a display caption collides with one.
            if str(caption) in canonical_country_keys:
                continue
            escaped_caption = str(caption).replace("'", "''")
            sql = sql.replace("'" + escaped_caption + "'", "'" + str(key).replace("'", "''") + "'")
        kwargs["sql"] = sql
        result = await router(**kwargs)
        declared = {}
        for dimension, labels in (("country_code", country_captions), ("city_name", city_captions)):
            if dimension not in result["columns"]:
                continue
            column = dimension + "__caption"
            declared[dimension] = column
            result["columns"].append(column)
            for row in result["rows"]:
                row[column] = labels.get(row.get(dimension))
        result["caption_columns"] = declared
        return result

    async def get_hierarchies(*_args, **_kwargs):
        hierarchies = modely_hierarchies()
        geography = next(h for h in hierarchies if h["name"] == "Geography Channel")
        geography["levels"] = geography["levels"][:2]
        return hierarchies

    monkeypatch.setattr(xmla_server, "execute_query", caption_router)
    monkeypatch.setattr(xmla_server, "get_model_hierarchies", get_hierarchies)
    return router


@pytest.mark.asyncio
@pytest.mark.parametrize("member_axis", [0, 1])
@pytest.mark.parametrize("mixed", [False, True])
@pytest.mark.parametrize("nested", [False, True])
@pytest.mark.parametrize("level", ["Country", "City"])
@pytest.mark.parametrize("measure_shape", ["single", "multiple", "repeated"])
@pytest.mark.parametrize("measure_first", [False, True])
async def test_axis_percentage_keeps_fixed_coordinates_at_each_operand_grain(
    monkeypatch, member_axis, mixed, nested, level, measure_shape, measure_first,
):
    """Bug-12120/Bug-12132/Bug-12133: complete layout, measure order and occurrences."""
    from modely_excel_support import modely_dimensions
    from src.dax import xmla_server

    facts = [{"country_code": country, "city_name": "Shared", "product": product, "base_amount": amount}
             for country, amounts in (("AE", (10, 20)), ("DE", (30, 40)), ("GB", (50, 60)))
             for product, amount in zip(("A", "B"), amounts)]
    router = FactRouter(facts)
    install_modely(monkeypatch, router, dimensions=[*modely_dimensions(), {"id": "product", "name": "product"}])

    async def pinned_router(**kwargs):
        return {**await router(**kwargs), "executed_deployed_version_id": "version-1", "executed_deploy_epoch": 1}

    async def domain(_model, dimension, *_args, **_kwargs):
        return {"members": [{"value": value} for value in sorted({row[dimension] for row in facts})],
                "complete": True, "executed_deployed_version_id": "version-1", "executed_deploy_epoch": 1}

    monkeypatch.setattr(xmla_server, "execute_query", pinned_router)
    monkeypatch.setattr(xmla_server, "get_dimension_members", domain)
    detail_member = f"{_GEO}.[{level}].&[AE]" + ("&[Shared]" if level == "City" else "")
    reference_member = f"{_GEO}.[{level}].&[DE]" + ("&[Shared]" if level == "City" else "")
    members = f"{{{_GEO}.[All], {detail_member}}}" if mixed else f"{{{detail_member}}}"
    name = "D" if nested else "P"
    measures = {"single": [name], "multiple": [name, "base_amount"],
                "repeated": [name, "base_amount", name]}[measure_shape]
    measure_set = "{" + ", ".join(f"[Measures].[{measure}]" for measure in measures) + "}"
    product_set = "[Dimensions].[product].Members"
    opposite = f"CrossJoin({measure_set}, {product_set})" if measure_first else f"CrossJoin({product_set}, {measure_set})"
    data = parse_dataset(await execute(
        "WITH MEMBER [Measures].[P] AS "
        f"'[Measures].[base_amount] / ([Measures].[base_amount], Axis({1-member_axis}))' "
        f"MEMBER [Measures].[D] AS '[Measures].[P] - ([Measures].[P], {reference_member})' "
        f"SELECT {members} ON {member_axis}, "
        f"{opposite} ON {1-member_axis} FROM [modely]"))
    assert data.fault is None, (data.fault, router.sql)
    product_members = [flat_member_name("[Dimensions].[product]", product) for product in ("A", "B")]
    measure_members = [f"[Measures].[{measure}]" for measure in measures]
    positions = ([(measure, product) for measure in measure_members for product in product_members]
                 if measure_first else [(product, measure) for product in product_members for measure in measure_members])
    assert data.unames(f"Axis{1-member_axis}") == positions
    expected = {}
    for row, row_tuple in enumerate(data.unames("Axis1")):
        for col, col_tuple in enumerate(data.unames("Axis0")):
            coordinate = row_tuple + col_tuple
            first_product = product_members[0] in coordinate
            detail = detail_member in coordinate
            amount = (10 if first_product else 20) if detail else (90 if first_product else 120)
            value = amount if "[Measures].[base_amount]" in coordinate else amount / (30 if detail else 210)
            if nested and "[Measures].[D]" in coordinate:
                value -= (30 if first_product else 40) / 70
            expected[row * len(data.unames("Axis0")) + col] = value
    assert len(expected) == (4 if mixed else 2) * len(measures), (data.unames("Axis0"), data.unames("Axis1"))
    assert {i: float(value) for i, value in data.cells.items()} == pytest.approx(expected)


@pytest.mark.asyncio
@pytest.mark.parametrize("member_axis", [0, 1])
@pytest.mark.parametrize("level", ["Year", "Quarter"])
@pytest.mark.parametrize("explicit", [False, True])
async def test_frozen_hierarchy_members_keep_canonical_identity_and_round_trip(
    monkeypatch, member_axis, level, explicit,
):
    """Bug-12122: a frozen Year/Quarter tuple remains at its declared level."""
    router = FactRouter(_FACTS)
    install_modely(monkeypatch, router)
    paths = [f"{_YEARS}.[{level}].&[{year}]" + ("&[1]" if level == "Quarter" else "")
             for year in (2025, 2026)]
    time = "{" + ", ".join(paths) + "}" if explicit else f"{_YEARS}.[{level}].Members"
    data = parse_dataset(await execute(
        f"SELECT {{{_GEO}.[All], {_GEO}.[Country].&[AE]}} ON {member_axis}, "
        f"CrossJoin({time}, {{[Measures].[base_amount]}}) ON {1-member_axis} FROM [modely]"))
    assert data.fault is None, (data.fault, router.sql)
    emitted = [next(name for name in position if not name.startswith("[Measures]"))
               for position in data.unames(f"Axis{1-member_axis}")]
    assert emitted == [
        canonical_member_uname(_YEARS, level, [year, 1] if level == "Quarter" else [year], is_multi_level=True)
        for year in (2025, 2026)
    ]
    for year, name in zip((2025, 2026), emitted):
        round_trip = parse_dataset(await execute(
            f"SELECT {{{name}}} ON 0 FROM [modely] WHERE ([Measures].[base_amount])"))
        assert round_trip.fault is None, (round_trip.fault, router.sql)
        assert round_trip.unames("Axis0") == [(name,)]
        assert float(round_trip.cells[0]) == _total(business_date_year=year)


@pytest.mark.asyncio
@pytest.mark.parametrize("hierarchy,level,path,scope", [
    (_YEARS, "Year", [2025], {"business_date_year": 2025}),
    (_YEARS, "Quarter", [2025, 1], {"business_date_year": 2025, "business_date_quarter": 1}),
    (_GEO, "City", ["AE", None], {"country_code": "AE", "city_name": None}),
])
async def test_hierarchy_slicer_keeps_its_full_typed_identity(
    monkeypatch, hierarchy, level, path, scope,
):
    """Bug-12974: the returned filter member selects the same population again."""
    facts = [dict(row, business_date_quarter=1,
                  city_name=None if row["country_code"] == "AE" else row["city_name"])
             for row in _FACTS]
    router = FactRouter(facts)
    install_modely(monkeypatch, router)
    member = canonical_member_uname(hierarchy, level, path, is_multi_level=True)
    data = parse_dataset(await execute(
        f"SELECT {{[Measures].[base_amount]}} ON 0 FROM [modely] WHERE ({member})"))
    assert data.fault is None, (data.fault, router.sql)
    assert data.unames("SlicerAxis") == [(member,)]
    selected = data.axes["SlicerAxis"][0][0]
    assert selected["LName"] == f"{hierarchy}.[{level}]"
    assert selected["Caption"] == ("(blank)" if path[-1] is None else str(path[-1]))
    expected = sum(row["base_amount"] for row in facts
                   if all(row.get(key) == value for key, value in scope.items()))
    assert float(data.cells[0]) == expected
    echoed = parse_dataset(await execute(
        f"SELECT {{{selected['UName']}}} ON 0 FROM [modely] "
        "WHERE ([Measures].[base_amount])"))
    assert echoed.fault is None, (echoed.fault, router.sql)
    assert echoed.unames("Axis0") == [(member,)]
    assert float(echoed.cells[0]) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("member_axis", [0, 1])
@pytest.mark.parametrize("mixed", [False, True])
@pytest.mark.parametrize("inner_kind", ["difference", "percentage", "rank", "running", "index", "relative"])
@pytest.mark.parametrize("outer_kind", ["difference", "rank", "running"])
async def test_nested_contextual_operands_keep_their_own_member_context(
    monkeypatch, member_axis, mixed, inner_kind, outer_kind,
):
    """Bug-12091: each dependency is evaluated at its requested coordinate."""
    from src.dax import xmla_server

    facts = [{"country_code": country, "business_date_year": year, "base_amount": amount * scale}
             for year, scale in ((2025, 1.0), (2026, 100.0))
             for country, amount in (("AE", 10), ("DE", 20), ("GB", 30))]
    router = FactRouter(facts)
    install_modely(monkeypatch, router)

    async def pinned_router(**kwargs):
        return {**await router(**kwargs), "executed_deployed_version_id": "version-1",
                "executed_deploy_epoch": 1}

    async def members(_model, dimension, *_args, **_kwargs):
        return {"members": [{"key": key, "value": key} for key in sorted({r[dimension] for r in facts})],
                "complete": True, "executed_deployed_version_id": "version-1", "executed_deploy_epoch": 1}

    monkeypatch.setattr(xmla_server, "execute_query", pinned_router)
    monkeypatch.setattr(xmla_server, "get_dimension_members", members)
    current = f"{_GEO}.CurrentMember"
    peers = f"{current}.Level.Members"
    inner = {
        "difference": f"[Measures].[base_amount] - ([Measures].[base_amount], {_GEO}.[Country].&[DE])",
        "percentage": f"[Measures].[base_amount] / ([Measures].[base_amount], {_GEO}.[All])",
        "rank": f"Rank({current}, {peers}, [Measures].[base_amount])",
        "running": f"Sum(Head({peers}, Rank({current}, {peers})), [Measures].[base_amount])",
        "index": f"[Measures].[base_amount] / Avg(Descendants({_GEO}.[All], {_GEO}.[Country]), [Measures].[base_amount]) * 100",
        "relative": f"[Measures].[base_amount] - ([Measures].[base_amount], {current}.PrevMember)",
    }[inner_kind]
    operand = "[Measures].[D1]"
    outer = {
        "difference": f"{operand} - ({operand}, {_GEO}.[Country].&[GB])",
        "rank": f"Rank({current}, {peers}, {operand})",
        "running": f"Sum(Head({peers}, Rank({current}, {peers})), {operand})",
    }[outer_kind]
    selection = (f"{{{_GEO}.[All], {_GEO}.[Country].&[AE], {_GEO}.[Country].&[DE], {_GEO}.[Country].&[GB]}}"
                 if mixed else f"{_GEO}.[Country].Members")
    data = parse_dataset(await execute(
        f"WITH MEMBER [Measures].[D1] AS '{inner}' MEMBER [Measures].[D2] AS '{outer}' "
        f"SELECT {selection} ON {member_axis}, {{[Measures].[D2]}} ON {1-member_axis} "
        f"FROM [modely] WHERE ({_YEARS}.[Year].&[2025])"))
    assert data.fault is None, (data.fault, router.sql)
    inner_values = {
        "difference": [-10, 0, 10], "percentage": [1/6, 1/3, 1/2],
        "rank": [3, 2, 1], "running": [10, 30, 60],
        "index": [50, 100, 150], "relative": [10, 10, 10],
    }[inner_kind]
    all_value = {"difference": 40, "percentage": 1, "rank": 1, "running": 60,
                 "index": 300, "relative": 60}[inner_kind]
    expected = ([v - inner_values[-1] for v in inner_values] if outer_kind == "difference" else
                [1 + sum(other > v for other in inner_values) for v in inner_values] if outer_kind == "rank" else
                [sum(inner_values[:i+1]) for i in range(3)])
    if mixed:
        expected.insert(0, all_value - inner_values[-1] if outer_kind == "difference" else
                        1 if outer_kind == "rank" else all_value)
    assert len(data.unames(f"Axis{member_axis}")) == len(expected)
    assert set(data.cells) == set(range(len(expected)))
    assert [float(data.cells[i]) for i in range(len(expected))] == pytest.approx(expected)


@pytest.mark.asyncio
@pytest.mark.parametrize("member_axis", [0, 1])
@pytest.mark.parametrize("function,year,expected", [
    ("TopCount", 2026, [201, 1]), ("BottomCount", 2025, [101, 100]),
])
async def test_mixed_levels_share_one_opposite_axis_selection(monkeypatch, member_axis, function, year, expected):
    """Bug-12092: a grain split cannot choose another Top/BottomCount member."""
    router = FactRouter([
        {"country_code": country, "business_date_year": y, "base_amount": value}
        for country, y, value in (("DE", 2025, 100.0), ("GB", 2025, 1.0),
                                   ("DE", 2026, 1.0), ("GB", 2026, 200.0))
    ])
    install_modely(monkeypatch, router)
    selection = f"{{{_GEO}.[All], {_GEO}.[Country].&[DE]}}"
    ranked = f"{function}({_YEARS}.[Year].Members, 1, [Measures].[base_amount])"
    plain = parse_dataset(await execute(
        f"SELECT {ranked} ON 0 FROM [modely] WHERE ([Measures].[base_amount])"))
    assert plain.fault is None, plain.fault
    assert plain.unames("Axis0") == [(canonical_member_uname(_YEARS, "Year", [year], is_multi_level=True),)]
    assert float(plain.cells[0]) == expected[0]
    data = parse_dataset(await execute(
        f"SELECT {selection} ON {member_axis}, {ranked} ON {1-member_axis} "
        "FROM [modely] WHERE ([Measures].[base_amount])"))
    assert data.fault is None, (data.fault, router.sql)
    assert data.unames(f"Axis{1-member_axis}") == [(canonical_member_uname(_YEARS, "Year", [year], is_multi_level=True),)], router.sql
    assert data.unames(f"Axis{member_axis}") == [(f"{_GEO}.[All]",), (f"{_GEO}.[Country].&[DE]",)]
    assert {i: float(v) for i, v in data.cells.items()} == dict(enumerate(expected))


@pytest.mark.asyncio
@pytest.mark.parametrize("member_axis", [0, 1])
@pytest.mark.parametrize("mixed", [False, True])
async def test_nested_parent_percentage_replans_the_referenced_grain(monkeypatch, member_axis, mixed):
    """Bug-12091: Country's parent is All even when the display grain is City."""
    from src.dax import xmla_server

    router = FactRouter(_FACTS)
    install_modely(monkeypatch, router)

    async def pinned_router(**kwargs):
        return {**await router(**kwargs), "executed_deployed_version_id": "version-1",
                "executed_deploy_epoch": 1}

    monkeypatch.setattr(xmla_server, "execute_query", pinned_router)
    city = f"{_GEO}.[City].&[GB]&[London]"
    selection = f"{{{_GEO}.[All], {city}}}" if mixed else f"{{{city}}}"
    data = parse_dataset(await execute(
        "WITH MEMBER [Measures].[P] AS "
        f"'[Measures].[base_amount] / ([Measures].[base_amount], {_GEO}.CurrentMember.Parent)' "
        f"MEMBER [Measures].[D] AS '[Measures].[P] - ([Measures].[P], {_GEO}.[Country].&[GB])' "
        f"SELECT {selection} ON {member_axis}, {{[Measures].[D]}} ON {1-member_axis} "
        f"FROM (SELECT {{{_YEARS}.[Year].&[2025]}} ON 0 FROM [modely])"))
    assert data.fault is None, (data.fault, router.sql)
    country = _total(country_code="GB", business_date_year=2025)
    total = _total(business_date_year=2025)
    expected = [_total(country_code="GB", city_name="London", business_date_year=2025) / country - country / total]
    if mixed:
        # The All member has no parent: its share is empty, which counts as 0 here.
        expected.insert(0, -country / total)
    assert [float(data.cells[i]) for i in range(len(expected))] == pytest.approx(expected)


@pytest.mark.asyncio
@pytest.mark.parametrize("member_axis", [0, 1])
@pytest.mark.parametrize("fault", ["deployment", "deployment-version", "truncated", "missing-input", "empty-cell"])
async def test_nested_reference_failure_is_distinct_from_a_successful_empty_cell(
    monkeypatch, serve_live_xmla_model, member_axis, fault,
):
    """Bug-12091 and Bug-18026: absent calculation context never becomes a numeric zero."""
    from src.dax import xmla_server

    facts = [{"country_code": c, "base_amount": None if fault == "empty-cell" and c == "GB" else v}
             for c, v in (("AE", 10.0), ("DE", 20.0), ("GB", 30.0))]
    router = FactRouter(facts)
    install_modely(monkeypatch, router)
    corrupted = []

    if fault == "deployment-version":
        async def resolve_model(*args, **kwargs):
            return "model-1", "project-1", None, "version-1"

        monkeypatch.setattr(xmla_server, "_resolve_model_id", resolve_model)
        serve_live_xmla_model("version-1")

    async def pinned_router(**kwargs):
        result = {**await router(**kwargs), "executed_deployed_version_id": "version-1",
                  "executed_deploy_epoch": 1}
        if "'GB'" in kwargs["sql"]:
            corrupted.append(True)
            if fault == "deployment":
                result["executed_deploy_epoch"] = 2
            elif fault == "deployment-version":
                result["executed_deployed_version_id"] = "version-2"
            elif fault == "truncated":
                result["truncated"] = True
            elif fault == "missing-input":
                result["rows"] = [{}]
        return result

    monkeypatch.setattr(xmla_server, "execute_query", pinned_router)
    response = await execute(
        "WITH MEMBER [Measures].[D1] AS "
        f"'[Measures].[base_amount] - ([Measures].[base_amount], {_GEO}.[Country].&[DE])' "
        f"MEMBER [Measures].[D2] AS '[Measures].[D1] - ([Measures].[D1], {_GEO}.[Country].&[GB])' "
        f"SELECT {_GEO}.[Country].Members ON {member_axis}, {{[Measures].[D2]}} ON {1-member_axis} FROM [modely]")
    data = parse_dataset(response)
    assert corrupted
    if fault == "empty-cell":
        assert data.fault is None, data.fault
        assert [float(data.cells[i]) for i in range(3)] == [10, 20, 0]
    else:
        assert data.fault and "re-query" in data.fault and "retry" in data.fault.lower()
        assert "D2" not in data.fault
        assert ET.fromstring(response).find(f".//{{{MD}}}CellData") is None
        assert data.cells == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("member_axis", [0, 1])
@pytest.mark.parametrize("subcube", [False, True])
async def test_nested_reference_replaces_only_its_current_coordinate(monkeypatch, member_axis, subcube):
    """Bug-12091: a new Year coordinate scopes each nested country reference."""
    from src.dax import xmla_server

    facts = [{"country_code": c, "business_date_year": y, "base_amount": amount * scale}
             for y, scale in ((2025, 1.0), (2026, 100.0))
             for c, amount in (("AE", 10), ("DE", 20), ("GB", 30))]
    router = FactRouter(facts)
    install_modely(monkeypatch, router)

    async def pinned_router(**kwargs):
        return {**await router(**kwargs), "executed_deployed_version_id": "version-1",
                "executed_deploy_epoch": 1}

    monkeypatch.setattr(xmla_server, "execute_query", pinned_router)
    scope = (f"FROM (SELECT {{{_YEARS}.[Year].&[2025]}} ON 0 FROM [modely])" if subcube else
             f"FROM [modely] WHERE ({_YEARS}.[Year].&[2025])")
    data = parse_dataset(await execute(
        "WITH MEMBER [Measures].[D1] AS "
        f"'[Measures].[base_amount] - ([Measures].[base_amount], {_GEO}.[Country].&[DE])' "
        f"MEMBER [Measures].[D2] AS '[Measures].[D1] - ([Measures].[D1], {_YEARS}.[Year].&[2026])' "
        f"SELECT {_GEO}.[Country].Members ON {member_axis}, {{[Measures].[D2]}} ON {1-member_axis} {scope}"))
    assert data.fault is None, (data.fault, router.sql)
    assert [float(data.cells[i]) for i in range(3)] == ([-10, 0, 10] if subcube else [990, 0, -990])


@pytest.mark.asyncio
@pytest.mark.parametrize("indirect", [False, True])
async def test_contextual_dependency_cycles_fail_before_recursive_reads(monkeypatch, indirect):
    """Bug-12101: the existing cycle owner runs before auxiliary recursion."""
    from src.dax import xmla_server
    from modely_excel_support import modely_measures

    router = FactRouter(_FACTS)
    install_modely(monkeypatch, router, measures=[m for m in modely_measures() if m["name"] == "base_amount"])

    async def pinned_router(**kwargs):
        assert len(router.sql) < 4, "a circular formula started repeated source reads"
        return {**await router(**kwargs), "executed_deployed_version_id": "version-1",
                "executed_deploy_epoch": 1}

    monkeypatch.setattr(xmla_server, "execute_query", pinned_router)
    operand = "S" if indirect else "R"
    definitions = (f"WITH MEMBER [Measures].[R] AS 'Rank({_GEO}.CurrentMember, "
                   f"{_GEO}.CurrentMember.Level.Members, [Measures].[{operand}])' "
                   + ("MEMBER [Measures].[S] AS '[Measures].[R] + 1' " if indirect else ""))
    data = parse_dataset(await execute(
        definitions + f"SELECT {{[Measures].[R]}} ON 0, {_GEO}.[Country].Members ON 1 FROM [modely]"))
    assert data.fault and "circular" in data.fault.casefold()
    assert data.cells == {}
    assert len(router.sql) <= 1


@pytest.mark.asyncio
@pytest.mark.parametrize("member_axis", [0, 1])
@pytest.mark.parametrize("dimension,first", [
    ("business_date_year", 2025), ("source_system", None), ("source_system", ""),
    ("source_system", "(blank)"),
])
async def test_nested_contexts_keep_typed_independent_coordinates(monkeypatch, member_axis, dimension, first):
    """Bug-12103: typed source partitions survive nested reference reads."""
    from src.dax import xmla_server
    from src.dax.member_uname import parse_member_uname

    second = 2026 if dimension == "business_date_year" else "Web"
    facts = [{"country_code": country, dimension: value, "base_amount": amount * scale}
             for value, scale in ((first, 1.0), (second, 100.0))
             for country, amount in (("AE", 10), ("DE", 20), ("GB", 30))]
    router = FactRouter(facts)
    install_modely(monkeypatch, router)

    async def pinned_router(**kwargs):
        return {**await router(**kwargs), "executed_deployed_version_id": "version-1",
                "executed_deploy_epoch": 1}

    monkeypatch.setattr(xmla_server, "execute_query", pinned_router)
    independent = (f"{_YEARS}.[Year].Members" if dimension == "business_date_year" else
                   "[Dimensions].[source_system].Members")
    data = parse_dataset(await execute(
        "WITH MEMBER [Measures].[D1] AS "
        f"'[Measures].[base_amount] - ([Measures].[base_amount], {_GEO}.[Country].&[DE])' "
        f"MEMBER [Measures].[D2] AS '[Measures].[D1] - ([Measures].[D1], {_GEO}.[Country].&[GB])' "
        f"SELECT {_GEO}.[Country].Members ON {member_axis}, {independent} ON {1-member_axis} "
        "FROM [modely] WHERE ([Measures].[D2])"))
    assert data.fault is None, (data.fault, router.sql)
    assert len(data.unames(f"Axis{member_axis}")) == 3
    assert len(data.unames(f"Axis{1-member_axis}")) == 2
    width = len(data.unames("Axis0"))
    for index, member in enumerate(data.unames(f"Axis{1-member_axis}")):
        key = parse_member_uname(member[0])[3][-1]
        scale = 100 if member_key_identity(key) == member_key_identity(second) else 1
        for country_index, country in enumerate(data.unames(f"Axis{member_axis}")):
            name = parse_member_uname(country[0])[3][-1]
            ordinal = index * width + country_index if member_axis == 0 else country_index * width + index
            assert float(data.cells[ordinal]) == {"AE": -20, "DE": -10, "GB": 0}[name] * scale


@pytest.mark.asyncio
@pytest.mark.parametrize("selection", ["axis", "slicer"])
async def test_unhandled_descendants_selection_is_refused_before_query(monkeypatch, selection):
    expression = f"Descendants({_YEARS}.[Year].Members, {_YEARS}.[Quarter])"
    statement = (
        "SELECT {[Measures].[base_amount]} ON 0, NON EMPTY "
        f"{expression} ON 1 FROM [modely]"
        if selection == "axis" else
        f"SELECT {{[Measures].[base_amount]}} ON 0 FROM [modely] WHERE ({expression})"
    )
    data, router = await _answer(monkeypatch, statement)
    assert data.fault and "Descendants()" in data.fault
    assert "supported" in data.fault
    assert router.sql == []


@pytest.mark.asyncio
@pytest.mark.parametrize("left_out", [
    "-{[Dimensions].[country_code].[DE]}",
    "{-{[Dimensions].[country_code].[DE]}}",
    "{[Dimensions].[country_code].[country_code].Members} - {[Dimensions].[country_code].[DE]}",
])
@pytest.mark.parametrize("statement", [
    "SELECT {[Measures].[base_amount]} ON 0, NON EMPTY %s ON 1 FROM [modely]",
    "SELECT {[Measures].[base_amount]} ON 0 FROM (SELECT (%s) ON 0 FROM [modely])",
    "SELECT {[Measures].[base_amount]} ON 0 FROM [modely] WHERE (%s)",
], ids=["axis", "subselect", "slicer"])
async def test_members_left_out_with_a_minus_sign_are_refused(monkeypatch, statement, left_out):
    """Bug-19705: the answer was the members to leave out."""
    data, _router = await _answer(monkeypatch, statement % left_out)
    assert data.fault and "minus sign" in data.fault, data.fault


@pytest.mark.asyncio
async def test_descendants_in_calculated_member_peer_context_stays_supported(monkeypatch):
    # Peer queries must carry the same executed deployment, just as the real
    # router does. The fact table still answers each actual requested grain.
    from src.dax import xmla_server

    router = FactRouter(_FACTS)
    install_modely(monkeypatch, router)

    async def pinned_router(**kwargs):
        return {**await router(**kwargs), "executed_deployed_version_id": "version-1",
                "executed_deploy_epoch": 1}

    monkeypatch.setattr(xmla_server, "execute_query", pinned_router)
    data = parse_dataset(await execute(
        "WITH MEMBER [Measures].[PeerIndex] AS "
        f"'[Measures].[base_amount] / Avg(Descendants({_GEO}.[All], "
        f"{_GEO}.[Country]), [Measures].[base_amount]) * 100' "
        f"SELECT {{[Measures].[PeerIndex]}} ON 0, {_GEO}.[Country].Members "
        "ON 1 FROM [modely]",
    ))
    assert data.fault is None
    countries = ("AE", "DE", "GB")
    average = _total() / len(countries)
    assert [float(data.cells[i]) for i in range(len(countries))] == pytest.approx([
        _total(country_code=country) / average * 100 for country in countries
    ])
    assert router.sql


@pytest.mark.asyncio
async def test_member_only_all_frame_does_not_query_a_business_measure(monkeypatch):
    data, router = await _answer(
        monkeypatch,
        "SELECT {AddCalculatedMembers({[business date quarter hierarchy]."
        "[business date quarter hierarchy].[(All)].Members})} "
        "DIMENSION PROPERTIES MEMBER_TYPE ON COLUMNS FROM [modely] "
        "CELL PROPERTIES CELL_ORDINAL",
    )
    assert data.fault is None
    assert data.unames("Axis0") == [(f"{_YEARS}.[All]",)]
    assert not any(v is not None for v in data.cells.values())
    assert router.sql == []


@pytest.mark.asyncio
@pytest.mark.parametrize("start,year", [("2026-01-01", 2026), ("2025-11-01", 2025)])
async def test_drillthrough_keeps_native_timeline_cdate_subselect(monkeypatch, start, year):
    """Bug-10943: advertise subselect drilling only with its range transported."""
    from src.dax import drillthrough_handler
    from defusedxml import ElementTree as ET

    router = FactRouter(_FACTS)
    install_modely(monkeypatch, router)
    captured = {}

    async def drill(measure_id, grouping_levels, jwt_token, **kwargs):
        captured.update(kwargs, grouping_levels=grouping_levels)
        return {"columns": ["business_date_quarter", "base_amount"],
                "rows": [{"business_date_quarter": 1, "base_amount": 7}],
                "column_types": {"business_date_quarter": "integer", "base_amount": "numeric"}}

    monkeypatch.setattr(drillthrough_handler, "execute_drill_through", drill)
    xml = await execute(
        "DRILLTHROUGH MAXROWS 1000 SELECT FROM (SELECT "
        "Filter([Time].[business_date].Levels(1).Members, "
        f'([Time].[business_date].CurrentMember.MemberValue>=CDate("{start}") AND '
        '[Time].[business_date].CurrentMember.MemberValue<CDate("2026-03-01"))) '
        f"ON COLUMNS FROM [modely]) WHERE ([Measures].[base_amount],{_YEARS}.[Year].&[{year}])"
    )
    root = ET.fromstring(xml)
    ns = "{urn:schemas-microsoft-com:xml-analysis:rowset}"
    assert root.findtext(".//" + ns + "base_amount") == "7"
    assert captured["hierarchy_id"]
    assert captured["grouping_alternatives"] == [[
        {"column": "business_date_year", "value": year},
        {"column": "business_date", "op": "gte", "value": start},
        {"column": "business_date", "op": "lt", "value": "2026-03-01"},
    ]]
    assert len(router.sql) == 1
    assert "business_date_year" in router.sql[0] and "base_amount" not in router.sql[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("inner", [
    "SELECT {} ON 0 FROM [modely]", "SELECT {} ON 1 FROM [modely]",
    f"SELECT {{{_COUNTRY}.[DE]}} ON 0, {{}} ON 1 FROM [modely]",
    f"SELECT {{{_COUNTRY}.[DE]}} ON 0 FROM (SELECT {{}} ON 0 FROM [modely])",
])
@pytest.mark.parametrize("aggregation,expected", [("sum", None), ("count", 0)])
async def test_empty_inner_population_is_executed_with_each_measures_semantics(
    monkeypatch, inner, aggregation, expected,
):
    from modely_excel_support import modely_measures

    router = FactRouter(_FACTS)
    measures = modely_measures()
    for measure in measures:
        if measure["name"] == "base_amount":
            measure["default_agg"] = aggregation
    install_modely(monkeypatch, router, measures=measures)
    data = parse_dataset(await execute(
        f"SELECT {{[Measures].[base_amount]}} ON 0 FROM ({inner})",
    ))
    assert data.fault is None
    assert data.unames("Axis0") == [("[Measures].[base_amount]",)]
    if expected is None:
        assert data.cells.get(0) is None
    else:
        from decimal import Decimal
        assert Decimal(data.cells[0]) == expected
    # A saved name-form subselect member is first verified once in the governed
    # member domain (xmla-contract.md); the value is one query.
    member_checks = 1 if f"{_COUNTRY}.[DE]" in inner else 0
    assert len(router.sql) == 1 + member_checks, router.sql
    assert all("GROUP BY \"country_code\"" in sql for sql in router.sql[:member_checks])
    assert "GROUP BY" not in router.sql[-1]


@pytest.mark.asyncio
@pytest.mark.parametrize("inner", [
    f"Head({_COUNTRY}.[country_code].Members,0)",
    f"Filter({_COUNTRY}.[country_code].Members,1=0)",
])
async def test_unhandled_evaluated_inner_selections_fault_without_query(monkeypatch, inner):
    data, router = await _answer(
        monkeypatch, f"SELECT {{[Measures].[base_amount]}} ON 0 "
        f"FROM (SELECT {inner} ON 0 FROM [modely])",
    )
    assert data.fault
    assert router.sql == []


@pytest.mark.asyncio
async def test_nested_value_filter_keeps_its_own_grain_while_outer_filter_uses_pairs(monkeypatch):
    """Bug-11452 / Bug-11503: CrossJoin(Filter(A, measure > threshold), B) has an inner value
    filter grain (A) that differs from the result grain (A, B) and is queried
    separately; outer Filter(CrossJoin(A, B), ...)
    and single-grain Filter(A, ...) stay supported. Filter over hierarchy
    .Members restricts the axis, so it gains no All or subtotal rows that
    would total members the axis does not show (Bug-13696)."""
    nested, nested_router = await _answer(
        monkeypatch,
        "SELECT {[Measures].[base_amount]} ON 0, "
        f"CrossJoin(Filter({_COUNTRY}.[country_code].Members, [Measures].[base_amount] > 10), "
        "[Dimensions].[channel_name].Members) ON 1 FROM [modely]",
    )
    assert nested.fault is None
    # Two value reads (the filter grain and the result grain) and one read of
    # the channel members the axis shows without NON EMPTY.
    assert len(nested_router.sql) == 3, nested_router.sql
    assert len([sql for sql in nested_router.sql if '"base_amount"' in sql]) == 2
    assert [float(nested.cells[i]) for i in sorted(nested.cells)] == [
        _total(country_code=country) for country in ("AE", "DE", "GB")
    ]

    outer, outer_router = await _answer(
        monkeypatch,
        "SELECT {[Measures].[base_amount]} ON 0, "
        f"Filter(CrossJoin({_COUNTRY}.[country_code].Members, [Dimensions].[channel_name].Members), "
        "[Measures].[base_amount] > 500) ON 1 FROM [modely]",
    )
    assert outer.fault is None
    assert outer_router.sql
    expected_de = _total(country_code="DE")
    expected_gb = _total(country_code="GB")
    assert [float(outer.cells[i]) for i in sorted(outer.cells)] == pytest.approx(
        [expected_de, expected_gb]
    )

    expanded_hier, expanded_router = await _answer(
        monkeypatch,
        "SELECT {[Measures].[base_amount]} ON 0, "
        f"Filter(Hierarchize({{DrilldownLevel({{DrilldownLevel({{{_GEO}.[All]}})}}, "
        f"{_GEO}.[Country])}}), [Measures].[base_amount] > 500) ON 1 FROM [modely]",
    )
    assert expanded_hier.fault and "grain differs from the query's result grain" in expanded_hier.fault
    assert expanded_router.sql == []

    from src.dax import xmla_server

    async def no_hierarchies(*_a, **_k):
        return []

    monkeypatch.setattr(xmla_server, "get_model_hierarchies", no_hierarchies)
    rollup = parse_dataset(await execute(
        "SELECT {[Measures].[base_amount]} ON 0, "
        f"Filter(CrossJoin({_COUNTRY}.Members, [Dimensions].[channel_name].Members), "
        "[Measures].[base_amount] > 500) ON 1 FROM [modely]",
    ))
    assert rollup.fault is None
    assert not any(member.endswith(".[All]") for position in rollup.unames("Axis1") for member in position)
    assert [float(rollup.cells[i]) for i in sorted(rollup.cells)] == pytest.approx(
        [expected_de, expected_gb]
    )



@pytest.mark.asyncio
async def test_nested_value_filter_selects_groups_before_their_child_cells(monkeypatch):
    """Bug-10673: groups 90/100 pass >85 although all child cells are 45/50."""
    from src.dax import xmla_server

    facts = [
        {"business_date_year": year, "business_date_quarter": 1,
         "country_code": country, "city_name": city, "channel_name": channel,
         "base_amount": value}
        for year, value in ((2025, 45.0), (2026, 50.0))
        for channel in ("Shop", "Web")
        for country, city in (("AE", "Dubai"), ("DE", "Berlin"))
    ]
    router = FactRouter(facts)
    install_modely(monkeypatch, router)
    calls = []

    async def governed(**kwargs):
        calls.append(kwargs)
        return await router(**kwargs)

    monkeypatch.setattr(xmla_server, "execute_query", governed)
    year_set = f"{_YEARS}.[Year].Members"
    channels = "[Dimensions].[channel_name].Members"
    context = (f"FROM (SELECT {{{_COUNTRY}.[AE]}} ON 0 FROM [modely]) "
               "WHERE ([Dimensions].[city_name].[Dubai])")
    predicate = "[Measures].[base_amount] > 85"
    prefix = "SELECT {[Measures].[base_amount]} ON 0, "
    nested = parse_dataset(await execute(
        prefix + f"CrossJoin(Filter({year_set},{predicate}),{channels}) ON 1 " + context,
    ))
    assert nested.fault is None
    assert len(nested.unames("Axis1")) == 4
    assert [float(nested.cells[i]) for i in sorted(nested.cells)] == [45, 45, 50, 50]
    # The two saved name-form selections are verified once each for the whole
    # request, the inner filter and the result are one value read each, and
    # the channel members the axis shows without NON EMPTY are read once.
    value_calls = [call for call in calls if '"business_date_year"' in call["sql"]]
    assert len(value_calls) == 2 and len(calls) == 5, [call["sql"] for call in calls]
    assert all(call["jwt_token"] == "token" and call["model_id"] == "model-1" for call in calls)
    assert all(call["tenant_slug"] == "acme-demo" for call in calls)
    assert all('"country_code"' in call["sql"] and '"city_name"' in call["sql"] for call in value_calls)
    nested_calls = len(calls)
    outer = parse_dataset(await execute(
        prefix + f"Filter(CrossJoin({year_set},{channels}),{predicate}) ON 1 " + context,
    ))
    assert outer.fault is None
    assert outer.unames("Axis1") == [] and outer.cells == {}
    # A new request: its two selections are verified, then one value read.
    outer_calls = calls[nested_calls:]
    assert len(outer_calls) == 3, [call["sql"] for call in outer_calls]
    assert len([call for call in outer_calls if '"business_date_year"' in call["sql"]]) == 1


@pytest.mark.asyncio
async def test_value_filter_on_a_hierarchy_level_keeps_ancestor_keys_out_of_its_grain(monkeypatch):
    """Bug-11663. Filter([Geo].[City].Members, sales > x) is answered at the
    City grain: the Country column fetched to name each city is identity, not
    a second grain, and the two Springfields stay apart. Crossed with another
    field, the filtered set keeps its own grain before crossing the members.
    A Filter or ranking over a DrilldownLevel expansion is refused before the
    expansion is rewritten to its deepest level.

    Test escape: the grain-guard tests filtered only flat attributes, whose
    sets carry no ancestor columns, and ranked no DrilldownLevel expansion.
    """
    data, router = await _answer(
        monkeypatch,
        "SELECT {[Measures].[base_amount]} ON 0, "
        f"Filter({_GEO}.[City].Members, [Measures].[base_amount] > 330){_PROPS} ON 1 FROM [modely]",
    )
    assert data.fault is None
    kept = [(country, city) for country, city in _CITIES
            if _total(country_code=country, city_name=city) > 330]
    assert kept == [("DE", "Springfield"), ("GB", "London"), ("GB", "Springfield")]
    assert data.unames("Axis1") == [
        (f"{_GEO}.[City].&[{country}]&[{city}]",) for country, city in kept
    ]
    assert [float(data.cells[i]) for i in sorted(data.cells)] == [
        _total(country_code=country, city_name=city) for country, city in kept
    ]
    assert len(router.sql) == 1

    crossed, crossed_router = await _answer(
        monkeypatch,
        "SELECT {[Measures].[base_amount]} ON 0, "
        f"CrossJoin(Filter({_GEO}.[City].Members, [Measures].[base_amount] > 330), "
        "[Dimensions].[channel_name].Members) ON 1 FROM [modely]",
    )
    assert crossed.fault is None
    assert len(crossed_router.sql) == 3  # the filtered cities, the cells and the channels
    assert crossed.unames("Axis1") == [
        (f"{_GEO}.[City].&[{country}]&[{city}]", flat_member_name("[Dimensions].[channel_name]", "Web"))
        for country, city in kept
    ]
    assert [float(crossed.cells[i]) for i in sorted(crossed.cells)] == [
        _total(country_code=country, city_name=city) for country, city in kept
    ]

    # The rewrite to the deepest level would rank Countries without the All
    # member the expansion holds, so a ranking over it is refused, as Filter is.
    ranked, ranked_router = await _answer(
        monkeypatch,
        "SELECT {[Measures].[base_amount]} ON 0, "
        f"TopCount({{DrilldownLevel({{{_GEO}.[All]}})}}, 2, [Measures].[base_amount]) ON 1 FROM [modely]",
    )
    assert ranked.fault and "TopCount() over a DrilldownLevel expansion" in ranked.fault
    assert ranked_router.sql == []

    # Bug-19630: a total named in a filtered or ranked set was dropped, or
    # other members came back in its place. It is refused, naming the level.
    country = f"{_COUNTRY}.[country_code]"
    channel = "[Dimensions].[channel_name]"
    condition = "[Measures].[base_amount] > 500"
    for total_set, total, level in (
        (f"Filter({{{_COUNTRY}.[All]}}, {condition})", f"{_COUNTRY}.[All]", country),
        (f"Filter({{{_COUNTRY}.[All], {country}.Members}}, {condition})", f"{_COUNTRY}.[All]", country),
        (f"TopCount(DrilldownLevel({{{_COUNTRY}.[All]}}), 2, [Measures].[base_amount])", f"{_COUNTRY}.[All]", country),
        (f"{{{_COUNTRY}.[All], Filter({country}.Members, {condition})}}", f"{_COUNTRY}.[All]", country),
        (f"Filter(CrossJoin({{{channel}.[All]}}, {country}.Members), {condition})",
         f"{channel}.[All]", f"{channel}.[channel_name]"),
        (f"Filter({{{_GEO}.[(All)].Members}}, {condition})", f"{_GEO}.[(All)].Members", f"{_GEO}.[Channel]"),
    ):
        refused, refused_router = await _answer(
            monkeypatch, f"SELECT {{[Measures].[base_amount]}} ON 0, {total_set} ON 1 FROM [modely]",
        )
        assert refused.fault and refused.fault.startswith(f"{total} is a total"), (total_set, refused.fault)
        assert f"Name one level, for example {level}.Members" in refused.fault
        assert refused_router.sql == []

    # The drilled field a PivotTable sends beside a list that ranks is no
    # part of the ranked set, and the statement stays answered.
    pivot, _router = await _answer(
        monkeypatch,
        f"SELECT NON EMPTY CrossJoin(Hierarchize({{DrilldownLevel({{{_COUNTRY}.[All]}},,,INCLUDE_CALC_MEMBERS)}}), "
        f"{{TopCount({_COUNTRY}.Members, 2, [Measures].[base_amount])}}) ON 0 FROM [modely] "
        "WHERE ([Measures].[base_amount])",
    )
    assert pivot.fault is None, pivot.fault
    assert pivot.grid() == [[str(_total(country_code=key)) for key in ("GB", "DE")]]

    # The total of another field, outside the filter, is answered.
    beside, _router = await _answer(
        monkeypatch,
        "SELECT {[Measures].[base_amount]} ON 0, "
        f"CrossJoin({{{channel}.[All]}}, Filter({country}.Members, {condition})) ON 1 FROM [modely]",
    )
    assert beside.fault is None
    assert beside.unames("Axis1") == [
        (f"{channel}.[All]", flat_member_name(_COUNTRY, key)) for key in ("DE", "GB")
    ]
    assert [float(beside.cells[i]) for i in sorted(beside.cells)] == [
        _total(country_code=key) for key in ("DE", "GB")
    ]


@pytest.mark.asyncio
async def test_cross_join_of_a_field_and_a_hierarchy_level_keeps_the_written_order(
    monkeypatch,
):
    """Country first, then year: what Excel sends for a field and a date
    hierarchy on Rows. Each cell is the value of the tuple on its row."""
    data, _router = await _answer(
        monkeypatch,
        f"SELECT {{[Measures].[base_amount]}}{_PROPS} ON COLUMNS, NON EMPTY "
        "CrossJoin(Hierarchize(AddCalculatedMembers({DrilldownLevel("
        f"{{{_COUNTRY}.[All]}})}})), Hierarchize(AddCalculatedMembers("
        f"{{{{{_YEARS}.[Year].Members}}}}))){_PROPS} ON ROWS FROM [modely]",
    )
    assert data.fault is None
    expected = [(f"{_COUNTRY}.[All]", canonical_member_uname(_YEARS, "Year", [year], is_multi_level=True), _total(business_date_year=year))
                for year in (2025, 2026)]
    expected += [
        (flat_member_name(_COUNTRY, country), canonical_member_uname(_YEARS, "Year", [year], is_multi_level=True),
         _total(country_code=country, business_date_year=year))
        for country in ("AE", "DE", "GB") for year in (2025, 2026)
    ]
    assert data.unames("Axis1") == [(country, year) for country, year, _v in expected]
    assert [float(data.cells[i]) for i in range(len(expected))] == [v for *_t, v in expected]


@pytest.mark.asyncio
@pytest.mark.parametrize("all_member", ["{%s}", "Hierarchize({%s})"])
async def test_a_field_crossed_with_the_all_member_of_another_is_not_broken_down(monkeypatch, all_member):
    """Ordering a set of one All member changes nothing in it."""
    everything = "[Dimensions].[channel_name].[All]"
    data, _router = await _answer(
        monkeypatch,
        f"SELECT CrossJoin({_COUNTRY}.[country_code].Members, {all_member % everything}) ON 0 "
        "FROM [modely] WHERE ([Measures].[base_amount])",
    )
    assert data.fault is None
    assert data.unames("Axis0") == [
        (flat_member_name(_COUNTRY, country), everything) for country in ("AE", "DE", "GB")]
    assert [float(value) for value in data.grid()[0]] == [
        _total(country_code=country) for country in ("AE", "DE", "GB")]


@pytest.mark.asyncio
async def test_a_cross_join_keeps_members_of_one_name_with_their_own_parent(monkeypatch):
    """Bug-11141. Two cities are called Springfield, one in DE and one in GB.
    Crossed with the years, each city's rows stay together, in the order of
    the hierarchy; the two Springfields do not alternate.

    Test escape: the plain CrossJoin cases had no two members of one name
    under different parents on a path that is built from the returned rows.
    """
    data, _router = await _answer(
        monkeypatch,
        f"SELECT CrossJoin({_GEO}.[City].Members, {_YEARS}.[Year].Members){_PROPS} "
        "ON ROWS FROM [modely] WHERE ([Measures].[base_amount])",
    )
    assert data.fault is None
    expected = [
        (f"{_GEO}.[City].&[{country}]&[{city}]", canonical_member_uname(_YEARS, "Year", [year], is_multi_level=True))
        for country, city in _CITIES for year in (2025, 2026)
    ]
    assert data.unames("Axis1") == expected
    assert [float(data.cells[i]) for i in range(len(expected))] == [
        _total(country_code=country, city_name=city, business_date_year=year)
        for country, city in _CITIES for year in (2025, 2026)
    ]


@pytest.mark.asyncio
async def test_scoped_kpi_crossjoin_uses_the_parent_of_each_leaf(monkeypatch):
    from modely_excel_support import modely_dimensions, modely_measures
    from src.dax import xmla_server

    dimensions = modely_dimensions()
    by_id = {dimension["id"]: dimension["name"] for dimension in dimensions}
    measures = modely_measures()
    base_id = next(measure["id"] for measure in measures if measure["name"] == "base_amount")
    kpi = {
        "id": "discount-kpi", "name": "Discounted amount",
        "expression": 'measure("base_amount")',
        "business_definition": {"builder": "business_kpi"},
        "target_type": "measure", "target_measure_id": base_id,
    }
    facts = [row for row in _FACTS if row["city_name"] == "Springfield"]
    install_modely(monkeypatch, FactRouter(facts), dimensions=dimensions, measures=measures)

    async def get_kpis(*args, **kwargs):
        return [kpi]

    async def evaluate(kpi_ids, *, filters, **scope):
        coordinate = {by_id[item["dimension_id"]]: item["value"] for item in filters}
        amount = sum(
            row["base_amount"] for row in facts
            if all(row[column] == key for column, key in coordinate.items())
        )
        return {kpi["id"]: {"value": amount / 2, "target": amount}}

    monkeypatch.setattr(xmla_server, "get_model_kpis", get_kpis)
    monkeypatch.setattr(xmla_server, "evaluate_kpi_batch", evaluate)
    prefix = f"[Measures].[__tessallite_kpi__{kpi['id']}_"
    data = parse_dataset(await execute(
        f"SELECT {{{prefix}value], {prefix}goal]}} ON COLUMNS, "
        f"CrossJoin({_GEO}.[City].Members, {_YEARS}.[Year].Members){_PROPS} ON ROWS FROM [modely]",
    ))

    assert data.fault is None
    assert [city for city, year in data.unames("Axis1")] == [
        f"{_GEO}.[City].&[{row['country_code']}]&[Springfield]"
        for row in sorted(facts, key=lambda row: (row["country_code"], row["business_date_year"]))
    ]
    assert [float(data.cells[i]) for i in range(8)] == [
        60.5, 121, 110.5, 221, 70.5, 141, 120.5, 241,
    ]


@pytest.mark.asyncio
async def test_a_non_empty_cross_join_of_lower_levels_keeps_hierarchy_order(monkeypatch):
    """Bug-11140. Cities crossed with quarters, NON EMPTY, written as a plain
    CrossJoin with no slicer: each country's cities stay together, in the
    order of the hierarchy, as in every other spelling of the request.

    Test escape: the plain CrossJoin cases had a slicer or no NON EMPTY, and
    no hierarchy whose leaf names sort differently from their parents.
    """
    data, _router = await _answer(
        monkeypatch,
        "SELECT {[Measures].[base_amount]} ON COLUMNS, NON EMPTY CrossJoin("
        f"{_GEO}.[City].Members, {_YEARS}.[Quarter].Members){_PROPS} ON ROWS "
        "FROM [modely]",
    )
    assert data.fault is None
    cities = list(dict.fromkeys(city for city, _quarter in data.unames("Axis1")))
    assert cities == [
        f"{_GEO}.[City].&[{country}]&[{city}]" for country, city in _CITIES
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("statement", [
    f"SELECT {{{_GEO}.[City].Members}} DIMENSION PROPERTIES PARENT_UNIQUE_NAME "
    "ON 0 FROM [modely]",
    f"SELECT NON EMPTY Hierarchize({{{_GEO}.[City].Members}}){_PROPS} ON 0 "
    "FROM [modely] WHERE ([Measures].[base_amount])",
    # Bug-19633: a field on the other axis added the two Springfields together.
    f"SELECT {_GEO}.[City].Members{_PROPS} ON 0, [Dimensions].[channel_name].[channel_name].Members ON 1 "
    "FROM [modely] WHERE ([Measures].[base_amount])",
    f"SELECT {_GEO}.[City].Members{_PROPS} ON 0, "
    "CrossJoin([Dimensions].[channel_name].[channel_name].Members, {[Measures].[base_amount]}) ON 1 FROM [modely]",
    f"SELECT {_GEO}.[City].Members{_PROPS} ON 0, {{[Dimensions].[channel_name].[Web]}} ON 1 "
    "FROM [modely] WHERE ([Measures].[base_amount])",
])
async def test_a_lower_hierarchy_level_listed_alone_names_each_member_by_its_path(
    monkeypatch, statement,
):
    """A city is named by its country and parented on it, with or without a
    measure; two cities of one name under two countries stay two members."""
    data, _router = await _answer(monkeypatch, statement)
    assert data.fault is None
    members = [position[0] for position in data.axes["Axis0"]]
    assert [(m["UName"], m["PARENT_UNIQUE_NAME"]) for m in members] == [
        (f"{_GEO}.[City].&[{country}]&[{city}]", f"{_GEO}.[Country].&[{country}]")
        for country, city in _CITIES
    ]
    assert {m["LName"] for m in members} == {f"{_GEO}.[City]"}
    if "[Measures]" in statement:
        assert [float(data.cells[i]) for i in range(len(_CITIES))] == [
            _total(country_code=country, city_name=city) for country, city in _CITIES
        ]


@pytest.mark.asyncio
@pytest.mark.parametrize("crossed", [False, True])
async def test_expanded_hierarchy_keeps_a_null_members_real_parent(monkeypatch, crossed):
    """A NULL parent is a real member, including in Excel's expanded dictionary."""
    from modely_excel_support import modely_dimensions

    router = FactRouter([
        {"country_code": "World", "city_name": parent, "channel_name": child,
         "product": "A", "base_amount": amount}
        for parent, child, amount in ((None, None, 10), ("One", "", 20),
                                      ("Two", "(blank)", 30))
    ])
    install_modely(monkeypatch, router, dimensions=[
        *modely_dimensions(), {"id": "product", "name": "product"},
    ])
    expanded = (f"DrilldownLevel({{DrilldownLevel({{DrilldownLevel({{{_GEO}.[All]}})"
                f"}}, {_GEO}.[Country])}}, {_GEO}.[City])")
    selection = (f"CrossJoin({expanded}, [Dimensions].[product].Members)"
                 if crossed else expanded)
    data = parse_dataset(await execute(
        f"SELECT NON EMPTY Hierarchize(AddCalculatedMembers({{{selection}}}))"
        f"{_PROPS} ON 0 FROM [modely] WHERE ([Measures].[base_amount])"))
    assert data.fault is None, (data.fault, router.sql)
    members = {position[0]["UName"]: position[0] for position in data.axes["Axis0"]}
    parent = canonical_member_uname(_GEO, "City", ["World", None], is_multi_level=True)
    leaf = canonical_member_uname(_GEO, "Channel", ["World", None, None], is_multi_level=True)
    assert members[leaf]["PARENT_UNIQUE_NAME"] == parent
    assert members[parent]["PARENT_UNIQUE_NAME"] == f"{_GEO}.[Country].&[World]"
    assert members[parent]["CHILDREN_CARDINALITY"] == "1"
    assert members[f"{_GEO}.[All]"]["CHILDREN_CARDINALITY"] == "1"
    leaf_ordinal = next(i for i, position in enumerate(data.axes["Axis0"])
                        if position[0]["UName"] == leaf)
    assert float(data.cells[leaf_ordinal]) == 10


@pytest.mark.asyncio
async def test_a_first_hierarchy_level_listed_alone_is_parented_on_the_all_member(
    monkeypatch,
):
    data, _router = await _answer(
        monkeypatch,
        f"SELECT {{{_GEO}.[Country].Members}} DIMENSION PROPERTIES "
        "PARENT_UNIQUE_NAME ON 0 FROM [modely]",
    )
    members = [position[0] for position in data.axes["Axis0"]]
    assert [(m["UName"], m["PARENT_UNIQUE_NAME"]) for m in members] == [
        (f"{_GEO}.[Country].&[{country}]", f"{_GEO}.[All]")
        for country in ("AE", "DE", "GB")
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("statement, name", [
    ("SELECT {NoSuchSetName} ON 0 FROM [modely]", "NoSuchSetName"),
    ("SELECT {[Measures].[base_amount]} ON 0, NoSuchSetName ON 1 FROM [modely]",
     "NoSuchSetName"),
    ("SELECT NON EMPTY Hierarchize({[Top 5 Countris]}) ON 0 FROM [modely] "
     "WHERE ([Measures].[base_amount])", "Top 5 Countris"),
    # A bare function name is no saved set; alone on an axis it is an unknown one.
    ("SELECT {Head} ON 0 FROM [modely]", "Head"),
])
async def test_a_set_name_that_does_not_exist_is_refused_and_nothing_is_run(
    monkeypatch, statement, name,
):
    data, router = await _answer(monkeypatch, statement)
    assert data.fault == (
        f"The set {name} is not defined in this statement or in the model."
    )
    assert router.sql == []


@pytest.mark.asyncio
@pytest.mark.parametrize("statement, rows", [
    # A set the statement declares, a dimension named on its own and a
    # function flag are not unknown set names.
    ("WITH SET picked AS {[Dimensions].[country_code].[AE]} "
     "SELECT {[Measures].[base_amount]} ON 0, picked ON 1 FROM [modely]", 1),
    ("SELECT {[Measures].[base_amount]} ON 0, "
     "Union({[Dimensions].[country_code].[AE]}, {[Dimensions].[country_code].[DE]}, ALL) "
     "ON 1 FROM [modely]", 2),
    ("SELECT {[Measures].[base_amount]} ON 0, {[Dimensions].[country_code]} ON 1 "
     "FROM [modely]", 1),
])
async def test_names_that_are_not_set_names_are_still_answered(
    monkeypatch, statement, rows,
):
    data, _router = await _answer(monkeypatch, statement)
    assert data.fault is None
    assert len(data.axes["Axis1"]) == rows


@pytest.mark.asyncio
async def test_cross_join_of_an_all_member_and_a_measure_is_the_total(monkeypatch):
    data, router = await _answer(
        monkeypatch,
        f"SELECT {{CrossJoin({{{_COUNTRY}.[All]}}, {{[Measures].[base_amount]}})}} "
        "ON 0 FROM [modely]",
    )
    assert data.fault is None
    assert data.unames("Axis0") == [(f"{_COUNTRY}.[All]", "[Measures].[base_amount]")]
    assert float(data.cells[0]) == _total()
    assert all("GROUP BY" not in sql for sql in router.sql)


@pytest.mark.asyncio
@pytest.mark.parametrize("axis", [
    f"{{({_COUNTRY}.[All], [Measures].[base_amount])}}",
    f"({_COUNTRY}.[All], [Measures].[base_amount])",
    f"{{([Measures].[base_amount], {_COUNTRY}.[All])}}",
])
async def test_a_written_all_member_and_measure_pair_is_the_total(monkeypatch, axis):
    """Bug-11073: the written pair is the same tuple as the CrossJoin."""
    data, router = await _answer(monkeypatch, f"SELECT {axis} ON 0 FROM [modely]")
    assert data.fault is None
    assert len(data.unames("Axis0")) == 1
    assert float(data.cells[0]) == _total()
    assert all("GROUP BY" not in sql for sql in router.sql)


@pytest.mark.asyncio
async def test_drilldown_of_an_all_member_still_lists_the_members(monkeypatch):
    """The All member as a function's input is not the All member asked for."""
    data, _router = await _answer(
        monkeypatch,
        "SELECT {[Measures].[base_amount]} ON 0, NON EMPTY Hierarchize("
        f"AddCalculatedMembers({{DrilldownLevel({{{_COUNTRY}.[All]}})}})){_PROPS} "
        "ON 1 FROM [modely]",
    )
    assert data.unames("Axis1") == [
        (f"{_COUNTRY}.[All]",), *((flat_member_name(_COUNTRY, member),) for member in ("AE", "DE", "GB"))
    ]
    assert float(data.cells[0]) == _total()


_COUNTRIES = f"{_COUNTRY}.[country_code].Members"
_BY_COUNTRY = {c: _total(country_code=c) for c in ("AE", "DE", "GB")}


@pytest.mark.asyncio
@pytest.mark.parametrize("axis, members", [
    (f"TopCount({_COUNTRIES}, 2, [Measures].[base_amount])",
     sorted(_BY_COUNTRY, key=_BY_COUNTRY.get, reverse=True)[:2]),
    (f"Filter({_COUNTRIES}, [Measures].[base_amount] > {_BY_COUNTRY['AE']})",
     [c for c in sorted(_BY_COUNTRY) if _BY_COUNTRY[c] > _BY_COUNTRY["AE"]]),
])
async def test_a_measure_named_only_to_rank_or_filter_is_not_shown_in_the_cells(
    monkeypatch, axis, members,
):
    data, _router = await _answer(monkeypatch, f"SELECT {axis} ON 0 FROM [modely]")
    assert data.fault is None
    assert data.unames("Axis0") == [(flat_member_name(_COUNTRY, c),) for c in members]
    assert data.axes["SlicerAxis"] == []
    assert all(value is None for value in data.cells.values())


@pytest.mark.asyncio
@pytest.mark.parametrize("statement", [
    # The ranking measure is also asked for: in the slicer, or on the other axis.
    f"SELECT NON EMPTY TopCount({_COUNTRIES}, 2, [Measures].[base_amount]) ON 0 "
    "FROM [modely] WHERE ([Measures].[base_amount])",
    f"SELECT TopCount({_COUNTRIES}, 2, [Measures].[base_amount]) ON 0, "
    "{[Measures].[base_amount]} ON 1 FROM [modely]",
])
async def test_a_ranking_measure_that_is_also_asked_for_keeps_its_values(
    monkeypatch, statement,
):
    data, _router = await _answer(monkeypatch, statement)
    top = sorted(_BY_COUNTRY, key=_BY_COUNTRY.get, reverse=True)[:2]
    assert data.unames("Axis0") == [(flat_member_name(_COUNTRY, c),) for c in top]
    assert [float(data.cells[i]) for i in range(2)] == [_BY_COUNTRY[c] for c in top]


@pytest.mark.asyncio
async def test_a_calculated_measure_whose_result_is_text_shows_the_text(monkeypatch):
    threshold = _BY_COUNTRY["DE"]
    data, _router = await _answer(
        monkeypatch,
        'WITH MEMBER [Measures].[note] AS "needs a date" '
        f"MEMBER [Measures].[size] AS 'IIF([Measures].[base_amount] >= {threshold}, "
        '"large", "small")\' '
        "SELECT {[Measures].[base_amount], [Measures].[note], [Measures].[size]} ON 0, "
        f"NON EMPTY {{{_COUNTRIES}}} ON 1 FROM [modely]",
    )
    assert data.fault is None
    assert data.grid() == [
        [str(_BY_COUNTRY[c]), "needs a date",
         "large" if _BY_COUNTRY[c] >= threshold else "small"]
        for c in ("AE", "DE", "GB")
    ]


@pytest.mark.asyncio
async def test_arithmetic_on_a_text_is_refused(monkeypatch):
    data, _router = await _answer(
        monkeypatch,
        "WITH MEMBER [Measures].[bad] AS '[Measures].[base_amount] + \"x\"' "
        "SELECT {[Measures].[bad]} ON 0 FROM [modely]",
    )
    assert data.fault is not None and "cannot be evaluated" in data.fault


@pytest.mark.asyncio
@pytest.mark.parametrize("written, expected", [
    # A full key path, a key without its ancestors, and a first-level member:
    # each is the same member however it is named.
    ("[City].&[DE]&[Berlin]", [("City", ("DE", "Berlin"))]),
    ("[City].&[Berlin]", [("City", ("DE", "Berlin"))]),
    ("[City].&[GB]&[London], {geo}.[City].&[Berlin]",
     [("City", ("GB", "London")), ("City", ("DE", "Berlin"))]),
    ("[Country].&[GB]", [("Country", ("GB",))]),
])
async def test_hierarchy_members_named_by_key_carry_their_level_path_and_parent(
    monkeypatch, written, expected,
):
    data, _router = await _answer(
        monkeypatch,
        "SELECT {[Measures].[base_amount]} ON 0, "
        f"{{{_GEO}.{written.format(geo=_GEO)}}} DIMENSION PROPERTIES "
        "PARENT_UNIQUE_NAME ON 1 FROM [modely]",
    )
    assert data.fault is None
    members = [position[0] for position in data.axes["Axis1"]]
    assert [(m["UName"], m["LName"], m["PARENT_UNIQUE_NAME"]) for m in members] == [
        (
            f"{_GEO}.[{level}]." + "".join(f"&[{key}]" for key in path),
            f"{_GEO}.[{level}]",
            f"{_GEO}.[Country].&[{path[0]}]" if len(path) > 1 else f"{_GEO}.[All]",
        )
        for level, path in expected
    ]
    columns = ("country_code", "city_name")
    assert [float(data.cells[i]) for i in range(len(expected))] == [
        _total(**dict(zip(columns, path))) for _level, path in expected
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("multiple", [False, True])
@pytest.mark.parametrize("blank_child", [False, True])
@pytest.mark.parametrize("collision", [False, True])
async def test_expanded_hierarchy_requests_declared_captions_at_every_returned_grain(monkeypatch, multiple, blank_child, collision):
    """Every grain requests its own governed labels; parent keys stay keys."""
    from src.dax import xmla_server
    from modely_excel_support import modely_dimensions, modely_hierarchies
    import re

    # Bug-11990: a real NULL City with its own caption must coexist with the
    # Country subtotal, which has no City coordinate at all.
    facts = list(_FACTS)
    if blank_child:
        facts.append({**_FACTS[0], "country_code": "GB", "city_name": None, "base_amount": 80.0})
    city_column = "country_code__caption" if collision else "city_name"
    if collision:
        facts = [{(city_column if key == "city_name" else key): value for key, value in row.items()} for row in facts]
    dimensions = modely_dimensions()
    for dimension in dimensions:
        if dimension["name"] == "city_name":
            dimension["name"] = city_column
    router = FactRouter(facts)
    install_modely(monkeypatch, router, dimensions=dimensions)
    hierarchies = modely_hierarchies()
    geo = next(h for h in hierarchies if h["name"] == "Geography Channel")
    geo["levels"] = geo["levels"][:2]

    async def get_hierarchies(*_args, **_kwargs):
        return hierarchies

    countries = {"AE": "Emirates", "DE": "Germany", "GB": "Britain"}
    calls = []

    async def caption_router(*, caption_dimensions=None, **kwargs):
        result = await router(**kwargs)
        calls.append(kwargs)
        declared = {}
        for dimension in (caption_dimensions or []):
            if dimension not in result["columns"] or dimension not in ("country_code", city_column):
                continue
            column = dimension + "__caption"
            suffix = 1
            while column in result["columns"]:
                suffix += 1
                column = f"{dimension}__caption_{suffix}"
            declared[dimension] = column
            result["columns"].append(column)
            for row in result["rows"]:
                country, city = row.get("country_code"), row.get(city_column)
                row[column] = (countries.get(country) if dimension == "country_code"
                               else "Unknown city" if country and city is None and city_column in row
                               and row.get("_grouping__" + city_column, 0) == 0
                               else f"{countries[country]} {city}" if country and city else None)
        if kwargs.get("grouping_sets"):
            from src.dax.subtotal_engine import grouping_marker_name
            for key, companion in declared.items():
                marker = grouping_marker_name(companion)
                result["columns"].append(marker)
                for row in result["rows"]:
                    row[marker] = row[grouping_marker_name(key)]
        result["caption_columns"] = declared
        return result

    monkeypatch.setattr(xmla_server, "get_model_hierarchies", get_hierarchies)
    monkeypatch.setattr(xmla_server, "execute_query", caption_router)
    expression = f"DrilldownLevel(DrilldownLevel({{{_GEO}.[All]}}), {_GEO}.[Country])"
    if multiple:
        expression = f"CrossJoin({expression}, [Dimensions].[channel_name].Members)"
    data = parse_dataset(await execute(
        f"SELECT {{[Measures].[base_amount]}} ON 0, NON EMPTY {expression} ON 1 FROM [modely]",
    ))
    assert data.fault is None
    members = [m for position in data.axes["Axis1"] for m in position if m["Hierarchy"] == _GEO]
    for code, caption in countries.items():
        parent = next(m for m in members if m["UName"] == f"{_GEO}.[Country].&[{code}]")
        assert parent["Caption"] == caption
    children = [m for m in members if m["LName"] == f"{_GEO}.[City]"]
    assert {m["Caption"] for m in children} == {
        f"{countries[country]} {city}" for country, city in _CITIES
    } | ({"Unknown city"} if blank_child else set())
    from src.dax.member_uname import parse_member_uname
    for index, position in enumerate(data.axes["Axis1"]):
        member = next(member for member in position if member["Hierarchy"] == _GEO)
        _, level, _, keys = parse_member_uname(member["UName"])
        expected = sum(row["base_amount"] for row in facts
                       if (not keys or row["country_code"] == keys[0])
                       and (level != "City" or member_key_identity(row[city_column]) == member_key_identity(keys[-1])))
        assert float(data.cells[index]) == expected
    # The detail and every rollup grain are read together, labels included.
    assert any(call.get("grouping_sets") for call in calls)
    for index, position in enumerate(data.axes["Axis1"]):
        member = next(m for m in position if m["Hierarchy"] == _GEO)
        if member["UName"] == f"{_GEO}.[All]":
            expected = _total() + (80 if blank_child else 0)
        elif member["LName"] == f"{_GEO}.[Country]":
            country = re.findall(r"&\[([^\]]*)\]", member["UName"])[0]
            expected = _total(country_code=country) + (80 if blank_child and country == "GB" else 0)
        else:
            country, city = parse_member_uname(member["UName"])[3]
            expected = 80 if blank_child and city is None else _total(country_code=country, city_name=city)
        assert float(data.cells[index]) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [None, 401, 403, "unexpected"], ids=[
    "calculated", "authentication-expired", "access-denied", "unexpected",
])
async def test_percent_of_total_over_a_value_filter_divides_by_the_whole_total(
    monkeypatch, failure,
):
    """Bug-19668: a value Filter() on an axis chooses rows. The All member that a
    % of Grand Total divides by stays the total of the whole field."""
    from modely_excel_support import CATALOG, modely_measures
    from src.dax import xmla_server
    from src.router_client import QueryRouterError

    measures = [dict(m, default_agg="avg") if m["name"] == "base_amount" else m
                for m in modely_measures()]
    router = FactRouter(_FACTS)
    install_modely(monkeypatch, router, measures=measures)
    refusal = "This user cannot query the published model."
    internal_url = "https://router.internal.example/api/v1/execute"

    async def query(*, sql, **kwargs):
        if failure is not None and "GROUP BY ()" in sql:
            assert any("GROUP BY" in completed for completed in router.sql)
            if failure == "unexpected":
                raise ValueError(f"Unexpected denominator failure from {internal_url}")
            raise QueryRouterError(
                "The token expired." if failure == 401 else f"{refusal} {internal_url}",
                failure,
            )
        return await router(sql=sql, **kwargs)

    monkeypatch.setattr(xmla_server, "execute_query", query)
    method = ET.fromstring(
        "<Execute><Command><Statement/></Command><Properties><PropertyList>"
        f"<Catalog>{CATALOG}</Catalog><Format>Multidimensional</Format>"
        "<AxisFormat>TupleFormat</AxisFormat></PropertyList></Properties></Execute>"
    )
    method.find("./Command/Statement").text = (
        "WITH MEMBER [Measures].[PctGT] AS "
        f"'[Measures].[base_amount] / ([Measures].[base_amount], {_COUNTRY}.[All])' "
        "SELECT {[Measures].[base_amount], [Measures].[PctGT]} ON 0, "
        f"Filter({_COUNTRY}.Members, [Measures].[base_amount] > 160) ON 1 "
        "FROM [modely]"
    )
    response = await xmla_server._handle_execute(method, "acme-demo", "token")
    if failure is not None:
        assert response.status_code == (200 if failure == "unexpected" else failure)
        challenge = 'Basic realm="Analysis Services"' if failure == 401 else None
        assert response.headers.get("www-authenticate") == challenge
        soap = "{http://schemas.xmlsoap.org/soap/envelope/}"
        root = ET.fromstring(response.body)
        fault = root.find(f".//{soap}Fault")
        assert fault is not None
        fault_text = fault.findtext(f"{soap}faultstring")
        if failure == "unexpected":
            assert fault_text.startswith("Tessallite could not complete the XMLA request. Reference ")
            assert internal_url not in fault_text and "denominator" not in fault_text
        else:
            assert fault.findtext(f"{soap}faultcode") == xmla_server.XMLA_CLIENT_FAULT_CODE
            expected = "Authentication required." if failure == 401 else f"{refusal} <redacted-url>"
            assert fault_text == expected
        assert fault.find(f"{soap}detail/{soap}Error").get("Description") == fault_text
        assert root.find(f".//{{{MD}}}CellData") is None
        return

    assert response.status_code == 200
    data = parse_dataset(response.body.decode("utf-8"))
    assert data.fault is None

    def avg(countries):
        values = [r["base_amount"] for r in _FACTS if r["country_code"] in countries]
        return sum(values) / len(values)

    whole = avg({"AE", "DE", "GB"})
    assert whole != avg({"DE", "GB"})
    cells = [float(data.cells[i]) for i in sorted(data.cells)]
    assert cells == pytest.approx([
        avg({"DE"}), avg({"DE"}) / whole, avg({"GB"}), avg({"GB"}) / whole,
    ])


@pytest.mark.asyncio
@pytest.mark.parametrize("aggregate", ["sum", "avg"])
@pytest.mark.parametrize("field, listed, where, subselect", [
    (_COUNTRY, "{{{f}.&[DE], {f}.&[AE]}}", "", ""),
    (_COUNTRY, "{{{f}.[All], {f}.&[DE]}}", "", ""),
    (_COUNTRY, "Head({f}.Members, 2)", "", ""),
    (_COUNTRY, "Tail({f}.Members, 1)", "", ""),
    (_COUNTRY, "TopCount({f}.Members, 2, [Measures].[base_amount])", "", ""),
    (_COUNTRY, "Filter({f}.Members, InStr({h}.CurrentMember.Name, 'E') > 0)", "", ""),
    (_COUNTRY, "[Saved list]", "", ""),
    (_GEO, "{{{f}.&[DE], {f}.&[AE]}}", "", ""),
    (_GEO, "TopCount({f}.Members, 2, [Measures].[base_amount])", "", ""),
    # The slicer and a subselect narrow the total, and the axis still does not.
    (_COUNTRY, "{{{f}.&[DE], {f}.&[AE]}}", "[Dimensions].[channel_name].&[Web]", ""),
    (_GEO, "{{{f}.&[DE], {f}.&[AE]}}", f"{_COUNTRY}.&[DE]", ""),
    (_COUNTRY, "TopCount({f}.Members, 1, [Measures].[base_amount])", "", "{{{f}.&[DE], {f}.&[AE]}}"),
    (_GEO, "{f}.Members", "", "{{{f}.&[DE], {f}.&[AE]}}"),
])
async def test_a_share_of_all_and_a_difference_from_all_use_the_total_of_the_whole_field(
    monkeypatch, aggregate, field, listed, where, subselect,
):
    """Bug-19668: what an axis lists or keeps does not change the All member."""
    from modely_excel_support import modely_measures
    from src.dax import xmla_server

    def value(facts):
        values = [row["base_amount"] for row in facts]
        return sum(values) / (len(values) if aggregate == "avg" else 1)

    level = f"{field}.[{'Country' if field == _GEO else 'country_code'}]"
    listed, subselect = (text.format(f=level, h=field).replace(f"{level}.[All]", f"{field}.[All]")
                         for text in (listed, subselect))

    async def saved_sets(*_args, **_kwargs):
        return [{"id": "s1", "name": "Saved list", "dimension": "country_code",
                 "expression": f"{{{level}.&[DE], {level}.&[AE]}}"}]

    install_modely(monkeypatch, FactRouter(_CHANNEL_FACTS), measures=[
        dict(m, default_agg=aggregate) if m["name"] == "base_amount" else m for m in modely_measures()])
    monkeypatch.setattr(xmla_server, "get_model_named_sets", saved_sets)
    amount, whole = "[Measures].[base_amount]", f"([Measures].[base_amount], {field}.[All])"
    data = parse_dataset(await execute(
        f"WITH MEMBER [Measures].[Share] AS '{amount} / {whole}' "
        f"MEMBER [Measures].[Difference] AS '{amount} - {whole}' "
        f"SELECT {{{amount}, [Measures].[Share], [Measures].[Difference]}} ON 0, {listed} ON 1 FROM "
        + (f"(SELECT {subselect} ON 0 FROM [modely])" if subselect else "[modely]")
        + (f" WHERE ({where})" if where else ""),
    ))
    assert data.fault is None, data.fault
    population = [row for row in _CHANNEL_FACTS
                  if (not subselect or row["country_code"] in ("DE", "AE"))
                  and ("Web" not in where or row["channel_name"] == "Web")
                  and ("[DE]" not in where or row["country_code"] == "DE")]
    countries = [caption for caption, in data.captions("Axis1")]
    assert countries
    for country, cells in zip(countries, data.grid(), strict=True):
        own = value([row for row in population if country in (row["country_code"], "All country_code")])
        assert [float(cell) for cell in cells] == pytest.approx([own, own / value(population), own - value(population)])


_WEB, _STORE = (f"[Dimensions].[channel_name].&[{channel}]" for channel in ("Web", "Store"))


@pytest.mark.asyncio
@pytest.mark.parametrize("aggregate", ["sum", "avg"])
@pytest.mark.parametrize("level", ["Country", "City"])
@pytest.mark.parametrize("where, channels, countries", [
    ("", (), ()),
    (_WEB, ("Web",), ()),
    (f"{{{_WEB}, {_STORE}}}", ("Web", "Store"), ()),
    (f"{_COUNTRY}.&[DE]", (), ("DE",)),
])
async def test_a_parent_and_a_named_member_keep_a_slicer_on_a_field_of_a_level_column(
    monkeypatch, aggregate, level, where, channels, countries,
):
    """Bug-19671: channel_name is also a level of the hierarchy, and its filter was dropped."""
    from modely_excel_support import modely_measures

    def value(facts):
        values = [row["base_amount"] for row in facts]
        return sum(values) / (len(values) if aggregate == "avg" else 1) if values else None

    install_modely(monkeypatch, FactRouter(_CHANNEL_FACTS), measures=[
        dict(m, default_agg=aggregate) if m["name"] == "base_amount" else m for m in modely_measures()])
    amount = "[Measures].[base_amount]"
    parent, named = (f"({amount}, {_GEO}.{member})" for member in ("CurrentMember.Parent", "[Country].&[DE]"))
    data = parse_dataset(await execute(
        f"WITH MEMBER [Measures].[Share] AS '{amount} / {parent}' "
        f"MEMBER [Measures].[Difference] AS '{amount} - {parent}' "
        f"MEMBER [Measures].[Named share] AS '({amount} - {named}) / {named}' "
        f"MEMBER [Measures].[Named difference] AS '{amount} - {named}' "
        f"SELECT {{{amount}, [Measures].[Share], [Measures].[Difference], [Measures].[Named share], "
        f"[Measures].[Named difference]}} ON 0, {_GEO}.[{level}].Members ON 1 FROM [modely]"
        + (f" WHERE ({where})" if where else ""),
    ))
    assert data.fault is None, data.fault
    population = [row for row in _CHANNEL_FACTS
                  if (not channels or row["channel_name"] in channels)
                  and (not countries or row["country_code"] in countries)]
    members = sorted({(row["country_code"], row["city_name"] if level == "City" else None) for row in population},
                     key=lambda member: (member[0], member[1] or ""))
    german = value([row for row in population if row["country_code"] == "DE"])
    assert [caption for caption, in data.captions("Axis1")] == [city or country for country, city in members]
    for (country, city), cells in zip(members, data.grid(), strict=True):
        siblings = [row for row in population if city is None or row["country_code"] == country]
        own = value([row for row in population
                     if row["country_code"] == country and city in (None, row["city_name"])])
        above = value(siblings)
        assert [float(cell) for cell in cells] == pytest.approx([
            own, own / above, own - above, (own - german) / german, own - german])


@pytest.mark.asyncio
@pytest.mark.parametrize("where", [
    f"{_GEO}.[Country].&[DE], {_WEB}",
    f"CrossJoin({{{_GEO}.[Country].&[DE]}}, {{{_WEB}}})",
    f"{{{_GEO}.[Country].&[DE]}} * {{{_WEB}}}",
], ids=["tuple", "crossjoin", "product"])
async def test_a_named_member_replaces_only_the_slicer_of_its_own_hierarchy(monkeypatch, where):
    """Bug-19671: the filter on channel_name stays when AE replaces DE."""
    install_modely(monkeypatch, FactRouter(_CHANNEL_FACTS))
    data = parse_dataset(await execute(
        "WITH MEMBER [Measures].[X] AS '[Measures].[base_amount] - "
        f"([Measures].[base_amount], {_GEO}.[Country].&[AE])' "
        f"SELECT {{[Measures].[base_amount], [Measures].[X]}} ON 0 FROM [modely] WHERE ({where})",
    ))
    assert data.fault is None, data.fault
    web = {country: sum(row["base_amount"] for row in _CHANNEL_FACTS
                        if row["country_code"] == country and row["channel_name"] == "Web")
           for country in ("DE", "AE")}
    assert [float(cell) for cell in data.grid()[0]] == pytest.approx([web["DE"], web["DE"] - web["AE"]])


@pytest.mark.asyncio
@pytest.mark.parametrize("aggregate, operand", [("sum", "base_amount"), ("avg", "base_amount"), ("sum", "Twice")])
@pytest.mark.parametrize("level", ["Country", "City"])
@pytest.mark.parametrize("where, channels, countries", [
    ("", (), ()),
    (_WEB, ("Web",), ()),
    (f"{{{_WEB}, [Dimensions].[channel_name].&[API]}}", ("Web", "API"), ()),
    (f"{_COUNTRY}.&[DE]", (), ("DE",)),
])
async def test_other_members_are_read_from_the_rows_the_slicer_keeps(
    monkeypatch, aggregate, operand, level, where, channels, countries,
):
    """Bug-19672: every form that reads other members dropped a slicer on a field of a level column."""
    from modely_excel_support import modely_measures

    router = FactRouter(_CHANNEL_FACTS)
    install_modely(monkeypatch, router, measures=[
        dict(m, default_agg=aggregate) if m["name"] == "base_amount" else m for m in modely_measures()])
    _pin_model_version(monkeypatch, router)
    amount, current = f"[Measures].[{operand}]", f"{_GEO}.CurrentMember"
    peers, previous = f"{current}.Level.Members", f"({amount}, {current}.PrevMember)"
    forms = {
        "PrevMember": f"{amount} - {previous}",
        "NextMember": f"{amount} - ({amount}, {current}.NextMember)",
        "Lag": f"{amount} - ({amount}, {current}.Lag(2))",
        "Lead": f"{amount} - ({amount}, {current}.Lead(2))",
        "Percentage": f"({amount} - {previous}) / {previous}",
        "Rank": f"Rank({current}, {peers}, {amount})",
        "Running": f"Sum(Head({peers}, Rank({current}, {peers})), {amount})",
    }
    if level == "Country":
        forms["Index"] = f"{amount} / Avg(Descendants({_GEO}.[All], {_GEO}.[Country]), {amount}) * 100"
    data = parse_dataset(await execute(
        "WITH MEMBER [Measures].[Twice] AS '[Measures].[base_amount] * 2' "
        + " ".join(f"MEMBER [Measures].[{name}] AS '{formula}'" for name, formula in forms.items())
        + f" SELECT {{{', '.join(f'[Measures].[{name}]' for name in forms)}}} ON 0, "
        f"{_GEO}.[{level}].Members ON 1 FROM [modely]" + (f" WHERE ({where})" if where else ""),
    ))
    assert data.fault is None, data.fault

    # The members are those of the whole level; the values come from the filtered rows.
    level_members = [(country, None) for country in ("AE", "DE", "GB")] if level == "Country" else list(_CITIES)
    values = []
    for country, city in level_members:
        amounts = [row["base_amount"] for row in _CHANNEL_FACTS
                   if row["country_code"] == country and city in (None, row["city_name"])
                   and (not channels or row["channel_name"] in channels)
                   and (not countries or country in countries)]
        total = sum(amounts) / (len(amounts) if aggregate == "avg" else 1) if amounts else None
        values.append(total if total is None or operand == "base_amount" else total * 2)
    shown = [index for index, value in enumerate(values) if value is not None]
    assert [caption for caption, in data.captions("Axis1")] == [
        level_members[index][1] or level_members[index][0] for index in shown]

    def at(index):
        return (values[index] if 0 <= index < len(values) else None) or 0

    for index, cells in zip(shown, data.grid(), strict=True):
        own, before = values[index], at(index - 1)
        expected = {
            "PrevMember": own - before, "NextMember": own - at(index + 1),
            "Lag": own - at(index - 2), "Lead": own - at(index + 2),
            "Percentage": (own - before) / before if before else None,
            "Rank": 1 + sum((value or 0) > own for value in values),
            "Running": sum(value or 0 for value in values[:index + 1]),
            "Index": own * 100 * len(shown) / sum(values[i] for i in shown),
        }
        for name, cell in zip(forms, cells, strict=True):
            assert (None if cell is None else float(cell)) == (
                None if expected[name] is None else pytest.approx(expected[name])), (name, level_members[index])


_LEVELS = f"{_GEO}.[Country].Members"
_CURRENT, _PEERS = f"{_GEO}.CurrentMember", f"{_GEO}.CurrentMember.Level.Members"
_BESIDE_FIELD = {
    "Parent difference": f"{{m}} - ({{m}}, {_CURRENT}.Parent)",
    "Parent share": f"{{m}} / ({{m}}, {_CURRENT}.Parent)",
    "Named difference": f"{{m}} - ({{m}}, {_GEO}.[Country].&[DE])",
    "Named share": f"({{m}} - ({{m}}, {_GEO}.[Country].&[DE])) / ({{m}}, {_GEO}.[Country].&[DE])",
    "All difference": f"{{m}} - ({{m}}, {_GEO}.[All])",
    "Previous": f"{{m}} - ({{m}}, {_CURRENT}.PrevMember)",
    "Rank": f"Rank({_CURRENT}, {_PEERS}, {{m}})",
    "Running": f"Sum(Head({_PEERS}, Rank({_CURRENT}, {_PEERS})), {{m}})",
}


def _pin_model_version(monkeypatch, router):
    """Previous members and peers are read from one deployed version of the model."""
    from src.dax import xmla_server

    version = {"executed_deployed_version_id": "version-1", "executed_deploy_epoch": 1}

    async def pinned_router(**kwargs):
        return {**await router(**kwargs), **version}

    async def members(_model, dimension, *_args, **_kwargs):
        return {"members": [{"key": key, "value": key} for key in sorted({row[dimension] for row in _CHANNEL_FACTS})],
                "complete": True, **version}

    monkeypatch.setattr(xmla_server, "execute_query", pinned_router)
    monkeypatch.setattr(xmla_server, "get_dimension_members", members)


@pytest.mark.asyncio
@pytest.mark.parametrize("aggregate", ["sum", "avg"])
@pytest.mark.parametrize("columns, rows", [
    ("{measures}", _CHANNELS),
    ("{measures}", f"CrossJoin({{{_GEO}.[All]}}, {_CHANNELS})"),
    ("{measures}", f"CrossJoin({_LEVELS}, {_CHANNELS})"),
    (f"CrossJoin({_CHANNELS}, {{measures}})", _LEVELS),
], ids=["field", "all-and-field", "level-and-field", "field-on-columns"])
async def test_a_field_on_an_axis_is_not_the_hierarchy_that_has_its_column(monkeypatch, aggregate, columns, rows):
    """Bug-19673: channel_name was moved with the hierarchy, or taken for it."""
    from modely_excel_support import modely_measures

    router = FactRouter(_CHANNEL_FACTS)
    install_modely(monkeypatch, router, measures=[
        dict(m, default_agg=aggregate) if m["name"] == "base_amount" else m for m in modely_measures()])
    _pin_model_version(monkeypatch, router)
    # Without a member of the hierarchy on the report there is no previous member to find.
    forms = {name: formula.format(m="[Measures].[base_amount]") for name, formula in _BESIDE_FIELD.items()
             if name != "Previous" or _GEO in columns + rows}
    measures = f"{{{', '.join(f'[Measures].[{name}]' for name in forms)}}}"
    data = parse_dataset(await execute(
        "WITH " + " ".join(f"MEMBER [Measures].[{name}] AS '{formula}'" for name, formula in forms.items())
        + f" SELECT {columns.format(measures=measures)} ON 0, {rows} ON 1 FROM [modely]",
    ))
    assert data.fault is None, data.fault

    countries = ("AE", "DE", "GB")

    def value(channel, country=None):
        amounts = [row["base_amount"] for row in _CHANNEL_FACTS
                   if row["channel_name"] == channel and country in (None, row["country_code"])]
        return sum(amounts) / (len(amounts) if aggregate == "avg" else 1) if amounts else None

    checked = set()
    for row, cells in zip(data.captions("Axis1"), data.grid(), strict=True):
        for column, cell in zip(data.captions("Axis0"), cells, strict=True):
            channel = next(caption for caption in (*row, *column) if caption in ("API", "Store", "Web"))
            country = next((caption for caption in row if caption in countries), None)
            own, whole, german = value(channel, country), value(channel), value(channel, "DE")
            if own is None:
                continue
            peers = [value(channel, name) or 0 for name in countries] if country else [own]
            position = countries.index(country) if country else 0
            parent = whole if country else None
            expected = {
                "Parent difference": own - (parent or 0), "Parent share": own / parent if parent else None,
                "Named difference": own - german, "Named share": (own - german) / german,
                "All difference": own - whole,
                "Previous": own - (peers[position - 1] if position else 0),
                "Rank": 1 + sum(peer > own for peer in peers), "Running": sum(peers[:position + 1]),
            }[column[-1]]
            assert (None if cell is None else float(cell)) == (
                None if expected is None else pytest.approx(expected)), (column[-1], channel, country)
            checked.add((column[-1], channel, country))
    shown = {(row["channel_name"], row["country_code"] if _LEVELS in rows else None)
             for row in _CHANNEL_FACTS}
    assert checked == {(name, *member) for name in forms for member in shown}


@pytest.mark.asyncio
@pytest.mark.parametrize("formula, rows, refusal", [
    (_BESIDE_FIELD["Previous"], _CHANNELS, "refers to a hierarchy that is not on the rows or columns"),
    (f"{{m}} / Avg(Descendants({_GEO}.[All], {_GEO}.[Country]), {{m}}) * 100", _CHANNELS,
     "averages the members of Geography Channel, and the report shows its level channel_name separately"),
    (f"{{m}} - ({{m}}, {_GEO}.[Channel].&[Web])", _CHANNELS, "and the report shows that field separately"),
    (_BESIDE_FIELD["Parent share"], f"{_CHANNELS}|{_GEO}.[Country].&[DE]", "asks for the parent of the Geography Channel member"),
], ids=["previous", "index", "member-of-the-shown-level", "parent-in-slicer"])
async def test_a_form_beside_the_field_of_a_level_that_has_no_answer_is_refused(monkeypatch, formula, rows, refusal):
    """Bug-19673."""
    router = FactRouter(_CHANNEL_FACTS)
    install_modely(monkeypatch, router)
    _pin_model_version(monkeypatch, router)
    rows, _bar, where = rows.partition("|")
    data = parse_dataset(await execute(
        f"WITH MEMBER [Measures].[X] AS '{formula.format(m='[Measures].[base_amount]')}' "
        f"SELECT {{[Measures].[X]}} ON 0, {rows} ON 1 FROM [modely]" + (f" WHERE ({where})" if where else ""),
    ))
    assert refusal in (data.fault or "")


@pytest.mark.asyncio
@pytest.mark.parametrize("operator", ["/", "-"])
@pytest.mark.parametrize("reference, rows, where, refusal", [
    ("CurrentMember.Parent", "", _WEB, None),
    ("CurrentMember.Parent", f"Hierarchize(DrilldownLevel({{{_GEO}.[All]}}))", _WEB, None),
    ("CurrentMember.Parent", "", f"{_GEO}.[Country].&[DE], {_WEB}", "asks for the parent of the Geography Channel member"),
    ("[Country].&[AE]", "", f"{{({_GEO}.[Country].&[DE], {_WEB}), ({_GEO}.[Country].&[DE], {_STORE})}}",
     "ties that hierarchy to another field of the same column"),
], ids=["no-parent", "no-parent-above-its-levels", "parent-in-slicer", "tied-fields"])
async def test_a_reference_without_a_member_follows_mdx_or_is_refused(
    monkeypatch, operator, reference, rows, where, refusal,
):
    """Bug-19671: a hierarchy that is not on an axis gave a share or difference of 1."""
    amount = "[Measures].[base_amount]"
    member = f"({amount}, {_GEO}.{reference})"
    own = f"({amount} - {member})" if operator == "/" and "AE" in reference else amount
    install_modely(monkeypatch, FactRouter(_CHANNEL_FACTS))
    data = parse_dataset(await execute(
        f"WITH MEMBER [Measures].[X] AS '{own} {operator} {member}' "
        f"SELECT {{{amount}, [Measures].[X]}} ON 0{', ' + rows + ' ON 1' if rows else ''} FROM [modely] WHERE ({where})",
    ))
    if refusal:
        assert refusal in (data.fault or "")
    else:
        assert data.fault is None, data.fault
        value, result = data.grid()[0]
        # MDX: a value less NULL is the value, and a value over NULL is empty.
        assert result == (value if operator == "-" else None)


@pytest.mark.asyncio
async def test_a_filter_over_a_ranked_set_is_refused_before_query(monkeypatch):
    """Filter(TopCount(...)) filters the ranked members. SQL filters before it
    ranks, so it would rank the filtered population and return members MDX
    excludes (here AE, which is not in the top two)."""
    data, router = await _answer(
        monkeypatch,
        "SELECT {[Measures].[base_amount]} ON 0, "
        f"Filter(TopCount({_COUNTRY}.Members, 2, [Measures].[base_amount]), "
        "[Measures].[base_amount] < 700) ON 1 FROM [modely]",
    )
    assert data.fault and "Filter() over TopCount" in data.fault
    assert router.sql == []



_ALL_WITH_MEMBERS = [
    (f"{{{_GEO}.[All], {_GEO}.[Country].&[AE]}}",
     [(f"{_GEO}.[All]", {}), (f"{_GEO}.[Country].&[AE]", {"country_code": "AE"})]),
    (f"Head({{DrilldownLevel({{{_GEO}.[All]}})}}, 2)",
     [(f"{_GEO}.[All]", {}), (f"{_GEO}.[Country].&[AE]", {"country_code": "AE"})]),
    (f"{{{_GEO}.[Country].&[GB], {_GEO}.[All], {_GEO}.[City].&[DE]&[Springfield]}}",
     [(f"{_GEO}.[Country].&[GB]", {"country_code": "GB"}), (f"{_GEO}.[All]", {}),
      (f"{_GEO}.[City].&[DE]&[Springfield]",
       {"country_code": "DE", "city_name": "Springfield"})]),
    (f"{{{_GEO}.[All], {_GEO}.[City].&[Berlin]}}",
     [(f"{_GEO}.[All]", {}),
      (f"{_GEO}.[City].&[DE]&[Berlin]", {"country_code": "DE", "city_name": "Berlin"})]),
    (f"{{{_COUNTRY}.[DE], {_COUNTRY}.[All]}}",
     [(flat_member_name(_COUNTRY, "DE"), {"country_code": "DE"}), (f"{_COUNTRY}.[All]", {})]),
    (f"{{{_GEO}.[All], {_GEO}.[Country].Members}}",
     [(f"{_GEO}.[All]", {})] + [
         (f"{_GEO}.[Country].&[{c}]", {"country_code": c}) for c in ("AE", "DE", "GB")]),
    (f"Hierarchize({{{_GEO}.[Country].&[GB], {_GEO}.[All], {_GEO}.[Country].&[AE]}})",
     [(f"{_GEO}.[All]", {}), (f"{_GEO}.[Country].&[AE]", {"country_code": "AE"}),
      (f"{_GEO}.[Country].&[GB]", {"country_code": "GB"})]),
    (f"{{{_COUNTRY}.[All], {_COUNTRY}.[country_code].Members}}",
     [(f"{_COUNTRY}.[All]", {})] + [
         (flat_member_name(_COUNTRY, c), {"country_code": c}) for c in ("AE", "DE", "GB")]),
    (f"{{{_GEO}.[Country].&[GB], {_GEO}.[City].&[DE]&[Berlin]}}",
     [(f"{_GEO}.[Country].&[GB]", {"country_code": "GB"}),
      (f"{_GEO}.[City].&[DE]&[Berlin]", {"country_code": "DE", "city_name": "Berlin"})]),
    (f"{{{_GEO}.[Country].Members, {_GEO}.[City].Members}}",
     [(f"{_GEO}.[Country].&[{c}]", {"country_code": c}) for c in ("AE", "DE", "GB")] + [
         (f"{_GEO}.[City].&[{c}]&[{t}]", {"country_code": c, "city_name": t}) for c, t in _CITIES]),
] + [
    # Bug-19634: a full path of plain keys names the number it spells.
    (axis.format(year=f"{_YEARS}.[Year].&[2025]", quarter=f"{_YEARS}.[Quarter].&[2025]&[1]"),
     [(canonical_member_uname(_YEARS, level, keys, is_multi_level=True),
       dict(zip(("business_date_year", "business_date_quarter"), keys))) for level, keys in members])
    for axis, members in (
        ("{{{year}, {quarter}}}", [("Year", [2025]), ("Quarter", [2025, 1])]),
        ("Hierarchize({{{quarter}, {year}}})", [("Year", [2025]), ("Quarter", [2025, 1])]),
        ("{{{quarter}, {year}}}", [("Quarter", [2025, 1]), ("Year", [2025])]),
    )
]


class _FactsWithAnEmptyCountry(FactRouter):
    """The country ZZ is a member of the model and has no fact row."""

    def __init__(self, *, truncated=False, city_of_de=None):
        empty = [("ZZ", "Nowhere")] + ([("DE", city_of_de)] if city_of_de else [])
        super().__init__([*_FACTS, *(
            dict.fromkeys(_FACTS[0]) | {"country_code": country, "city_name": city, "channel_name": "Web"}
            for country, city in empty
        )])
        self.facts = FactRouter(_FACTS)
        self.truncated = truncated

    async def __call__(self, *, sql, **kwargs):
        if "base_amount" not in sql:
            return await super().__call__(sql=sql, **kwargs)
        self.facts.measure_aggregations = self.measure_aggregations
        return {**await self.facts(sql=sql, **kwargs), "truncated": self.truncated}


@pytest.mark.asyncio
@pytest.mark.parametrize("axis, expected", _ALL_WITH_MEMBERS)
async def test_an_all_member_listed_with_lower_members_keeps_each_member_and_its_value(
    monkeypatch, axis, expected,
):
    """Bug-11681: as in SSAS, the All member is the grand total and each other
    listed member, of whatever level, keeps its own row and value, in the
    order written (hierarchy order under Hierarchize)."""
    data, _router = await _answer(
        monkeypatch,
        f"SELECT {{[Measures].[base_amount]}} ON 0, {axis} ON 1 FROM [modely]",
    )
    assert data.fault is None
    assert data.unames("Axis1") == [(uname,) for uname, _where in expected]
    assert [float(data.cells[i]) for i in range(len(expected))] == [
        _total(**where) for _uname, where in expected
    ]

    # Bug-19629: a member without data stands in its place with an empty cell,
    # as when its level is asked alone, and NON EMPTY leaves it out.
    empty = [(f"{_GEO}.[Country].&[ZZ]", {"country_code": "ZZ"}),
             (f"{_GEO}.[City].&[ZZ]&[Nowhere]", {"country_code": "ZZ", "city_name": "Nowhere"})]
    if _COUNTRY in axis:
        empty = [(flat_member_name(_COUNTRY, "ZZ"), {"country_code": "ZZ"})]
    with_empty = list(expected)
    if ".Members" in axis:
        for uname, where in empty:
            level = [i for i, (_u, other) in enumerate(with_empty) if other.keys() == where.keys()]
            if level:
                with_empty.insert(level[-1] + 1, (uname, where))
    elif axis.endswith("[AE]}"):
        axis = axis.replace("[AE]", "[ZZ]")
        with_empty = [expected[0], empty[0]]
    for prefix in ("", "NON EMPTY "):
        router = _FactsWithAnEmptyCountry()
        install_modely(monkeypatch, router)
        statement = f"SELECT {{[Measures].[base_amount]}} ON 0, {prefix}{axis} ON 1 FROM [modely]"
        data = parse_dataset(await execute(statement))
        assert data.fault is None, data.fault
        shown = [(u, w) for u, w in with_empty if not prefix or w.get("country_code") != "ZZ"]
        assert data.unames("Axis1") == [(uname,) for uname, _where in shown]
        assert data.grid() == [
            [None if where.get("country_code") == "ZZ" else str(_total(**where))] for _uname, where in shown
        ]

    # A cut-off answer cannot tell which member has no data.
    router = _FactsWithAnEmptyCountry(truncated=True)
    install_modely(monkeypatch, router)
    cut_off = parse_dataset(await execute(statement))
    assert cut_off.fault and "requires complete member results" in cut_off.fault


_LONDON = f"{_GEO}.[City].&[GB]&[London]"
_CITY_LEVEL, _COUNTRY_LEVEL = f"{_GEO}.[City].Members", f"{_GEO}.[Country].Members"
_CITY_FIELD = "[Dimensions].[city_name].[city_name]"
_ALL_CITIES = ["Dubai", "Berlin", "Potsdam", "Springfield", "London", "Springfield", "Nowhere"]
_CITY_NAMES = ["Berlin", "Dubai", "London", "Nowhere", "Potsdam", "Springfield"]


@pytest.mark.asyncio
@pytest.mark.parametrize("axis, slicer, listed, with_data", [
    (_CITY_LEVEL, "", _ALL_CITIES, ["Dubai", "Berlin", "Springfield", "London", "Springfield"]),
    (_CITY_LEVEL, f"{_COUNTRY}.[country_code].&[DE]", ["Berlin", "Potsdam", "Springfield"], ["Berlin", "Springfield"]),
    (_CITY_LEVEL, f"{_GEO}.[Country].&[DE]", ["Berlin", "Potsdam", "Springfield"], ["Berlin", "Springfield"]),
    (_CITY_LEVEL, f"{_CITY_FIELD}.&[London]", ["London"], ["London"]),
    (_CITY_LEVEL, f"{_YEARS}.[Year].&[2025]", _ALL_CITIES, ["Dubai", "Berlin", "Springfield", "London", "Springfield"]),
    (_COUNTRY_LEVEL, f"{_GEO}.[Country].&[DE]", ["DE"], ["DE"]),
    (_COUNTRY_LEVEL, f"{_GEO}.[City].&[GB]&[London]", ["GB"], ["GB"]),
    (f"{_CITY_FIELD}.Members", f"{_COUNTRY}.[country_code].&[DE]", _CITY_NAMES, ["Berlin", "Springfield"]),
    (f"{_CITY_FIELD}.Members", f"{_CITY_FIELD}.&[London]", ["London"], ["London"]),
], ids=["level", "parent-field", "parent-level", "own-column", "other-hierarchy", "own-level", "lower-level",
        "field-other-field", "field-itself"])
async def test_a_level_lists_its_members_without_data_within_its_own_selections(
    monkeypatch, axis, slicer, listed, with_data,
):
    """Bug-19637, Bug-19650: a lower level left out its members without data, and
    a filter on the listed column listed the members it had left out. Bug-19663:
    Head, Tail, Subset and Order left those members out again."""
    where = f"WHERE ({slicer})" if slicer else ""
    for expression, expected in (
        (axis, listed), (f"NON EMPTY {axis}", with_data), (f"NonEmpty({axis}, [Measures].[base_amount])", with_data),
        (f"Head({axis}, 99)", listed), (f"Tail({axis}, 2)", listed[-2:]), (f"Subset({axis}, 1, 9)", listed[1:]),
        (f"NON EMPTY Head({axis}, 99)", with_data), (f"Order({axis}, [Measures].[base_amount], BDESC)", None),
    ):
        install_modely(monkeypatch, _FactsWithAnEmptyCountry(city_of_de="Potsdam"))
        data = parse_dataset(await execute(
            f"SELECT {{[Measures].[base_amount]}} ON 0, {expression} ON 1 FROM [modely] {where}"
        ))
        assert data.fault is None, data.fault
        shown = data.captions("Axis1")
        if expected is None:
            assert sorted(shown) == sorted((name,) for name in listed)
        else:
            assert shown == [(name,) for name in expected]
        assert [row[0] is not None for row in data.grid()] == [name in with_data for (name,) in shown]


@pytest.mark.asyncio
@pytest.mark.parametrize("axis, expected", [
    ("{F.&[ZZ],F.&[QQ],F.&[AE]}", ["ZZ", "AE"]), ("{F.[ZZ],F.[AE]}", ["ZZ", "AE"]), ("F.&[AE]", ["AE"]),
    ("{F.&[ZZ]}", ["ZZ"]),
    ("NON EMPTY {F.&[ZZ],F.&[AE]}", ["AE"]), (f"{{{_GEO}.[City].&[ZZ]&[Nowhere],{_LONDON}}}", ["Nowhere", "London"]),
], ids=["keys", "names", "with-data", "none-with-data", "non-empty", "lower-level"])
@pytest.mark.parametrize("other, slicer", [
    ("{[Measures].[base_amount]}", ""),
    ("[Dimensions].[channel_name].[channel_name].Members", "WHERE ([Measures].[base_amount])"),
], ids=["measure", "field"])
async def test_a_written_list_keeps_its_members_without_data(monkeypatch, axis, expected, other, slicer):
    """Bug-19663: a member without data disappeared from a list that names it.
    Bug-19667: and the axes were empty when no listed member has data."""
    install_modely(monkeypatch, _FactsWithAnEmptyCountry())
    data = parse_dataset(await execute(
        f"SELECT {other} ON 0, {axis.replace('F.', _COUNTRY + '.[country_code].')} ON 1 FROM [modely] {slicer}"
    ))
    assert data.fault is None, data.fault
    assert data.captions("Axis1") == [(name,) for name in expected]
    assert [row[0] is not None for row in data.grid()] == [name not in ("ZZ", "Nowhere") for name in expected]


@pytest.mark.asyncio
@pytest.mark.parametrize("country, countries, cities", [
    (f"{_COUNTRY}.[country_code].Members", ["AE", "DE", "GB", "ZZ"], _ALL_CITIES),
    (f"NON EMPTY {_COUNTRY}.[country_code].Members", ["AE", "DE", "GB"], _ALL_CITIES),
    (f"{{{_COUNTRY}.[country_code].&[DE]}}", ["DE"], ["Berlin", "Springfield"]),
], ids=["whole-field", "non-empty-field", "listed-field"])
async def test_a_level_beside_its_parent_field_adds_no_member_to_a_written_list(
    monkeypatch, country, countries, cities,
):
    """Bug-19637: members without data come on both axes only where both are whole."""
    install_modely(monkeypatch, _FactsWithAnEmptyCountry(city_of_de="Potsdam"))
    data = parse_dataset(await execute(
        f"SELECT {country} ON 0, {_CITY_LEVEL} ON 1 FROM [modely] WHERE ([Measures].[base_amount])"
    ))
    assert data.fault is None, data.fault
    assert [position[0] for position in data.captions("Axis0")] == countries
    assert [position[0] for position in data.captions("Axis1")] == cities


@pytest.mark.asyncio
async def test_a_level_over_the_member_limit_is_refused_like_a_field(monkeypatch):
    from types import SimpleNamespace
    from src.dax import xmla_server

    settings = xmla_server._get_settings()
    limited = SimpleNamespace(**{**{name: getattr(settings, name) for name in type(settings).model_fields},
                                 "MEMBER_DISCOVERY_LIMIT": 3})
    monkeypatch.setattr(xmla_server, "_get_settings", lambda: limited)
    faults = []
    for axis in (_CITY_LEVEL, f"{_CITY_FIELD}.Members"):
        install_modely(monkeypatch, _FactsWithAnEmptyCountry())
        faults.append(parse_dataset(await execute(
            f"SELECT {{[Measures].[base_amount]}} ON 0, {axis} ON 1 FROM [modely] WHERE ({_YEARS}.[Year].&[2025])"
        )).fault)
    assert faults[0] == faults[1] and "member domain requires a complete set" in faults[0]


@pytest.mark.asyncio
async def test_an_ambiguous_short_member_listed_with_the_all_member_is_refused(monkeypatch):
    """Bug-11734: Springfield is a city of DE and of GB. Written by its own
    key alone, the cube and hierarchy do not fix which one is meant, so the
    statement is refused naming both full paths, never answered without it."""
    data, _router = await _answer(
        monkeypatch,
        f"SELECT {{[Measures].[base_amount]}} ON 0, "
        f"{{{_GEO}.[All], {_GEO}.[City].&[Springfield]}} ON 1 FROM [modely]",
    )
    assert data.fault and "ambiguous" in data.fault
    assert f"{_GEO}.[City].&[DE]&[Springfield]" in data.fault
    assert f"{_GEO}.[City].&[GB]&[Springfield]" in data.fault

    # The same member written in full and by its own key alone is one member.
    data, _router = await _answer(
        monkeypatch,
        f"SELECT {{[Measures].[base_amount]}} ON 0, {{{_GEO}.[All], "
        f"{_GEO}.[City].&[DE]&[Berlin], {_GEO}.[City].&[Berlin]}} ON 1 FROM [modely]",
    )
    assert data.fault is None
    berlin = f"{_GEO}.[City].&[DE]&[Berlin]"
    assert data.unames("Axis1") == [(f"{_GEO}.[All]",), (berlin,), (berlin,)]


@pytest.mark.asyncio
async def test_listed_members_of_several_levels_keep_a_calculated_slicer_member(monkeypatch):
    """Bug-11735: the members of each level are read with the statement's own
    calculated members, so a slicer naming one of them is answered."""
    data, _router = await _answer(
        monkeypatch,
        "WITH MEMBER [Measures].[Twice] AS '[Measures].[base_amount] * 2' "
        f"SELECT {{{_GEO}.[All], {_GEO}.[Country].&[GB]}} ON 0 FROM [modely] "
        "WHERE ([Measures].[Twice])",
    )
    assert data.fault is None
    assert data.unames("Axis0") == [(f"{_GEO}.[All]",), (f"{_GEO}.[Country].&[GB]",)]
    assert [float(data.cells[i]) for i in range(2)] == pytest.approx(
        [2 * _total(), 2 * _total(country_code="GB")]
    )


@pytest.mark.asyncio
async def test_listed_members_of_several_levels_in_a_refused_statement_read_nothing(monkeypatch):
    """Bug-11737: a statement refused for another reason reads nothing from
    the source, even when one axis lists members of several levels."""
    data, router = await _answer(
        monkeypatch,
        f"SELECT {{{_GEO}.[All], {_GEO}.[Country].&[GB]}} ON 0, "
        "[No Such Set] ON 1 FROM [modely] WHERE ([Measures].[base_amount])",
    )
    assert data.fault and "No Such Set is not defined" in data.fault
    assert router.sql == []


@pytest.mark.asyncio
async def test_an_all_member_listed_with_a_member_keeps_the_other_axis_and_slicer(monkeypatch):
    data, _router = await _answer(
        monkeypatch,
        f"SELECT {{{_YEARS}.[Year].&[2025], {_YEARS}.[Year].&[2026]}} ON 0, "
        f"NON EMPTY {{{_GEO}.[All], {_GEO}.[Country].&[GB]}} ON 1 FROM [modely] "
        "WHERE ([Measures].[base_amount], [Dimensions].[channel_name].[Web])",
    )
    assert data.fault is None
    assert data.unames("Axis0") == [
        (canonical_member_uname(_YEARS, "Year", [year], is_multi_level=True),) for year in (2025, 2026)
    ]
    assert data.unames("Axis1") == [(f"{_GEO}.[All]",), (f"{_GEO}.[Country].&[GB]",)]
    assert [float(data.cells[i]) for i in range(4)] == [
        _total(business_date_year=2025), _total(business_date_year=2026),
        _total(business_date_year=2025, country_code="GB"),
        _total(business_date_year=2026, country_code="GB"),
    ]
    # Bug-19669: a total keeps its place beside a field that is one of the
    # hierarchy's levels, listed with a member or alone, and the other way round.
    channels, cities = "[Dimensions].[channel_name]", "[Dimensions].[city_name]"
    names = ("Berlin", "Dubai", "London", "Springfield")
    for columns, rows, expected_columns, expected in (
        (f"{channels}.[channel_name].Members", [f"{_GEO}.[All]", f"{_GEO}.[Country].&[DE]"],
         [f"{channels}.[Web]"], [[_total()], [_total(country_code="DE")]]),
        (f"{channels}.[channel_name].Members", [f"{_GEO}.[All]"], [f"{channels}.[Web]"], [[_total()]]),
        (f"{cities}.[city_name].Members", [f"{_GEO}.[All]"], [flat_member_name(cities, name) for name in names],
         [[_total(city_name=name) for name in names]]),
        (f"{_GEO}.[City].Members", [f"{cities}.[All]"], None,
         [[_total(country_code=country, city_name=city) for country, city in (
             ("AE", "Dubai"), ("DE", "Berlin"), ("DE", "Springfield"), ("GB", "London"), ("GB", "Springfield"))]]),
    ):
        data, _router = await _answer(
            monkeypatch, f"SELECT {columns} ON 0, {{{', '.join(rows)}}} ON 1 FROM [modely] "
            "WHERE ([Measures].[base_amount])")
        assert data.fault is None, data.fault
        if expected_columns is not None:
            assert data.unames("Axis0") == [(name,) for name in expected_columns]
        assert data.unames("Axis1") == [(name,) for name in rows]
        assert [[float(value) for value in row] for row in data.grid()] == expected


@pytest.mark.asyncio
async def test_sparse_mixed_level_selection_does_not_expand_unselected_members(monkeypatch):
    from src.dax import xmla_server

    facts = _FACTS + [dict(_FACTS[0], city_name=f"unselected-{i}", base_amount=1) for i in range(100)]
    router = FactRouter(facts)
    install_modely(monkeypatch, router)
    returned = []

    async def bounded_router(**kwargs):
        result = await router(**kwargs)
        returned.append(result)
        # Model the existing response cap: an unrestricted deep expansion
        # cannot answer this small selection under the ordinary result budget.
        if len(result["rows"]) > 6:
            raise ValueError("source result exceeds its response budget")
        return result

    monkeypatch.setattr(xmla_server, "execute_query", bounded_router)
    data = parse_dataset(await execute(
        f"SELECT {{[Measures].[base_amount]}} ON 0, "
        f"{{{_GEO}.[All], {_GEO}.[City].&[DE]&[Berlin]}} ON 1 FROM [modely]"
    ))
    assert data.fault is None, data.fault
    assert data.unames("Axis1") == [(f"{_GEO}.[All]",), (f"{_GEO}.[City].&[DE]&[Berlin]",)]
    assert [float(data.cells[i]) for i in range(2)] == [_total() + 100, _total(country_code="DE", city_name="Berlin")]
    assert max(len(result["rows"]) for result in returned) <= 6


@pytest.mark.asyncio
@pytest.mark.parametrize("member_axis", [0, 1])
@pytest.mark.parametrize("axis_format", ["TupleFormat", "ClusterFormat"])
@pytest.mark.parametrize("city_first", [False, True])
async def test_sparse_hierarchize_orders_contrasting_parents_and_cells(
    monkeypatch, member_axis, axis_format, city_first,
):
    from src.dax import xmla_server

    facts = [
        {"country_code": "DE", "city_name": "Berlin", "base_amount": 11.0},
        {"country_code": "GB", "city_name": "London", "base_amount": 22.0},
    ] + [
        {"country_code": f"ZZ{i:03}", "city_name": f"unrelated-{i}", "base_amount": 1.0}
        for i in range(100)
    ]
    router = FactRouter(facts)
    install_modely(monkeypatch, router)
    returned = []

    async def bounded_router(**kwargs):
        result = await router(**kwargs)
        returned.append(result)
        if len(result["rows"]) > 6:
            raise ValueError("source result exceeds its six-row response budget")
        return result

    monkeypatch.setattr(xmla_server, "execute_query", bounded_router)
    measure_axis = 1 - member_axis
    city = f"{_GEO}.[City].&[GB]&[London]"
    country = f"{_GEO}.[Country].&[DE]"
    selected = f"{city}, {country}" if city_first else f"{country}, {city}"
    data = parse_dataset(await execute(
        f"SELECT {{[Measures].[base_amount]}} ON {measure_axis}, "
        f"Hierarchize({{{selected}, {_GEO}.[All]}}) ON {member_axis} FROM [modely]",
        axis_format=axis_format,
    ))
    assert data.fault is None, data.fault
    expected = [(f"{_GEO}.[All]",), (f"{_GEO}.[Country].&[DE]",),
                (f"{_GEO}.[City].&[GB]&[London]",)]
    assert data.unames(f"Axis{member_axis}") == expected
    assert [float(data.cells[i]) for i in range(3)] == [133.0, 11.0, 22.0]
    assert returned
    assert all(len(result["rows"]) <= 6 for result in returned)


@pytest.mark.asyncio
async def test_sparse_hierarchize_batches_many_ancestor_lookups(monkeypatch):
    from src.dax import xmla_server

    facts = [
        {"country_code": f"C{i:02}", "city_name": f"City{i:02}",
         "base_amount": float(i + 1)}
        for i in range(12)
    ]
    install_modely(monkeypatch, FactRouter(facts))
    statements = []
    original_executor = xmla_server._governed_statement_executor

    def recording_executor(*args, **kwargs):
        execute_statement = original_executor(*args, **kwargs)

        async def record(statement, **options):
            statements.append(statement)
            return await execute_statement(statement, **options)

        return record

    monkeypatch.setattr(xmla_server, "_governed_statement_executor", recording_executor)
    cities = ", ".join(f"{_GEO}.[City].&[C{i:02}]&[City{i:02}]" for i in range(12))
    data = parse_dataset(await execute(
        f"SELECT {{[Measures].[base_amount]}} ON 0, "
        f"Hierarchize({{{_GEO}.[All], {cities}}}) ON 1 FROM [modely]",
    ))
    assert data.fault is None, data.fault
    assert len(data.unames("Axis1")) == 13
    parent_batches = [
        statement for statement in statements
        if statement.count(".[Country].&[") >= 12 and " ON 0 FROM " in statement
    ]
    assert len(parent_batches) == 1, statements
    assert all(f".[Country].&[C{i:02}]" in parent_batches[0] for i in range(12))


@pytest.mark.asyncio
@pytest.mark.parametrize("member_axis", [0, 1])
@pytest.mark.parametrize("axis_format", ["TupleFormat", "ClusterFormat"])
async def test_mixed_level_exact_key_precedes_colliding_caption(
    monkeypatch, member_axis, axis_format,
):
    facts = [
        {"country_code": "GB", "city_name": "London", "base_amount": 7.0},
        {"country_code": "Hardware", "city_name": "Store", "base_amount": 13.0},
    ]
    router = _install_declared_caption_router(
        monkeypatch, facts, country_captions={"GB": "Hardware", "Hardware": "Other"},
        city_captions={"London": "London", "Store": "Store"},
    )
    measure_axis = 1 - member_axis
    data = parse_dataset(await execute(
        f"SELECT {{[Measures].[base_amount]}} ON {measure_axis}, "
        f"{{{_GEO}.[All], {_GEO}.[Country].&[GB], {_GEO}.[Country].&[Hardware]}} "
        f"ON {member_axis} FROM [modely]", axis_format=axis_format,
    ))
    assert data.fault is None, data.fault
    assert data.unames(f"Axis{member_axis}") == [
        (f"{_GEO}.[All]",), (f"{_GEO}.[Country].&[GB]",),
        (f"{_GEO}.[Country].&[Hardware]",),
    ], (data.unames(f"Axis{member_axis}"), router.sql)
    assert [float(data.cells[i]) for i in range(3)] == [20.0, 7.0, 13.0]


@pytest.mark.asyncio
@pytest.mark.parametrize("member_axis", [0, 1])
@pytest.mark.parametrize("axis_format", ["TupleFormat", "ClusterFormat"])
async def test_mixed_level_short_city_key_precedes_colliding_caption(
    monkeypatch, member_axis, axis_format,
):
    facts = [
        {"country_code": "GB", "city_name": "London", "base_amount": 7.0},
        {"country_code": "DE", "city_name": "BER", "base_amount": 13.0},
    ]
    _install_declared_caption_router(
        monkeypatch, facts, country_captions={"GB": "Britain", "DE": "Germany"},
        city_captions={"London": "London", "BER": "London"},
    )
    measure_axis = 1 - member_axis
    short_key = f"{_GEO}.[City].&[London]"
    data = parse_dataset(await execute(
        f"SELECT {{[Measures].[base_amount]}} ON {measure_axis}, "
        f"{{{_GEO}.[All], {short_key}}} ON {member_axis} FROM [modely]",
        axis_format=axis_format,
    ))
    assert data.fault is None, data.fault
    assert data.unames(f"Axis{member_axis}") == [
        (f"{_GEO}.[All]",),
        (f"{_GEO}.[City].&[GB]&[London]",),
    ]
    assert [float(data.cells[i]) for i in range(2)] == [20.0, 7.0]


@pytest.mark.asyncio
@pytest.mark.parametrize("member_axis", [0, 1])
async def test_mixed_case_metadata_matches_but_source_keys_remain_exact(monkeypatch, member_axis):
    facts = [
        {"country_code": "GB", "city_name": "London", "base_amount": 17.0},
    ]
    install_modely(monkeypatch, FactRouter(facts))
    measure_axis = 1 - member_axis
    mixed_case = "[hierarchies].[geography channel].[city].&[GB]&[London]"
    data = parse_dataset(await execute(
        f"SELECT {{[Measures].[base_amount]}} ON {measure_axis}, "
        f"{{{_GEO}.[All], {mixed_case}}} ON {member_axis} FROM [modely]",
    ))
    assert data.fault is None, data.fault
    returned = data.unames(f"Axis{member_axis}")
    assert len(returned) == 2
    from src.dax.member_uname import parse_member_uname
    returned_hierarchy, returned_level, _grammar, returned_keys = parse_member_uname(returned[1][0])
    assert returned_hierarchy.casefold() == _GEO.casefold()
    assert returned_level.casefold() == "city"
    assert returned_keys == ["GB", "London"]
    assert [float(data.cells[i]) for i in range(2)] == [17.0, 17.0]

    wrong_key = "[hierarchies].[geography channel].[city].&[GB]&[london]"
    unknown = parse_dataset(await execute(
        f"SELECT {{[Measures].[base_amount]}} ON {measure_axis}, "
        f"{{{_GEO}.[All], {wrong_key}}} ON {member_axis} FROM [modely]",
    ))
    assert unknown.fault and "could not be resolved" in unknown.fault.lower()


@pytest.mark.asyncio
@pytest.mark.parametrize("member_axis", [0, 1])
@pytest.mark.parametrize("axis_format", ["TupleFormat", "ClusterFormat"])
async def test_mixed_level_legacy_caption_resolves_to_canonical_identity(
    monkeypatch, member_axis, axis_format,
):
    facts = [
        {"country_code": "GB", "city_name": "London", "base_amount": 8.0},
        {"country_code": "DE", "city_name": "Berlin", "base_amount": 3.0},
    ]
    router = _install_declared_caption_router(
        monkeypatch, facts, country_captions={"GB": "United Kingdom", "DE": "Germany"},
        city_captions={"London": "London", "Berlin": "Berlin"},
    )
    measure_axis = 1 - member_axis
    data = parse_dataset(await execute(
        f"SELECT {{[Measures].[base_amount]}} ON {measure_axis}, "
        f"{{{_GEO}.[All], {_GEO}.[Country].&[United Kingdom]}} ON {member_axis} FROM [modely]",
        axis_format=axis_format,
    ))
    assert data.fault is None, (data.fault, router.sql)
    assert data.unames(f"Axis{member_axis}") == [(f"{_GEO}.[All]",), (f"{_GEO}.[Country].&[GB]",)]
    assert [float(data.cells[i]) for i in range(2)] == [11.0, 8.0]


@pytest.mark.asyncio
@pytest.mark.parametrize("axis_format", ["TupleFormat", "ClusterFormat"])
async def test_mixed_level_full_path_disambiguates_duplicate_captions_and_unknown_faults(
    monkeypatch, axis_format,
):
    facts = [
        {"country_code": "DE", "city_name": "Springfield", "base_amount": 5.0},
        {"country_code": "GB", "city_name": "Springfield", "base_amount": 9.0},
    ]
    _install_declared_caption_router(
        monkeypatch, facts, country_captions={"GB": "United Kingdom", "DE": "Germany"},
        city_captions={"Springfield": "Springfield"},
    )
    measure_axis = 0
    member_axis = 1
    data = parse_dataset(await execute(
        f"SELECT {{[Measures].[base_amount]}} ON {measure_axis}, "
        f"{{{_GEO}.[All], {_GEO}.[City].&[GB]&[Springfield]}} ON {member_axis} FROM [modely]",
        axis_format=axis_format,
    ))
    assert data.fault is None, data.fault
    assert data.unames("Axis1") == [(f"{_GEO}.[All]",), (f"{_GEO}.[City].&[GB]&[Springfield]",)]
    assert [float(data.cells[i]) for i in range(2)] == [14.0, 9.0]

    ambiguous = parse_dataset(await execute(
        f"SELECT {{[Measures].[base_amount]}} ON 0, "
        f"{{{_GEO}.[All], {_GEO}.[City].&[Springfield]}} ON 1 FROM [modely]",
        axis_format=axis_format,
    ))
    assert ambiguous.fault and "ambiguous" in ambiguous.fault.lower()

    unknown_body = await execute(
        f"SELECT {{[Measures].[base_amount]}} ON 0, "
        f"{{{_GEO}.[All], {_GEO}.[Country].&[Atlantis]}} ON 1 FROM [modely]",
        axis_format=axis_format,
    )
    unknown = parse_dataset(unknown_body)
    assert unknown.fault and "could not be resolved" in unknown.fault.lower()
    assert "XMLAnalysisError.0xc10e0002" in unknown_body


@pytest.mark.asyncio
@pytest.mark.parametrize("member_axis", [0, 1])
async def test_sparse_hierarchize_mixed_level_selection_stays_bounded(monkeypatch, member_axis):
    from src.dax import xmla_server

    facts = _FACTS + [dict(_FACTS[0], city_name=f"unselected-{i}", base_amount=1) for i in range(120)]
    router = FactRouter(facts)
    install_modely(monkeypatch, router)
    returned = []

    async def bounded_router(**kwargs):
        result = await router(**kwargs)
        returned.append(result)
        if len(result["rows"]) > 6:
            raise ValueError("source result exceeds its six-row response budget")
        return result

    monkeypatch.setattr(xmla_server, "execute_query", bounded_router)
    measure_axis = 1 - member_axis
    data = parse_dataset(await execute(
        f"SELECT {{[Measures].[base_amount]}} ON {measure_axis}, "
        f"Hierarchize({{{_GEO}.[All], {_GEO}.[City].&[DE]&[Berlin]}}) ON {member_axis} FROM [modely]"
    ))
    assert data.fault is None, data.fault
    assert data.unames(f"Axis{member_axis}") == [
        (f"{_GEO}.[All]",), (f"{_GEO}.[City].&[DE]&[Berlin]",),
    ]
    assert [float(data.cells[i]) for i in range(2)] == [
        _total() + 120, _total(country_code="DE", city_name="Berlin"),
    ]
    assert returned
    assert max(len(result["rows"]) for result in returned) <= 6


@pytest.mark.asyncio
async def test_resolved_mixed_level_member_without_a_value_row_is_never_dropped(monkeypatch):
    from src.dax import xmla_server

    router = FactRouter(_FACTS)
    install_modely(monkeypatch, router)

    async def missing_values(**kwargs):
        result = await router(**kwargs)
        if "base_amount" in result["columns"]:
            result["rows"] = [r for r in result["rows"] if r.get("city_name") != "Berlin"]
        return result

    monkeypatch.setattr(xmla_server, "execute_query", missing_values)
    data = parse_dataset(await execute(
        f"SELECT {{[Measures].[base_amount]}} ON 0, "
        f"{{{_GEO}.[All], {_GEO}.[City].&[DE]&[Berlin]}} ON 1 FROM [modely]"
    ))
    assert data.fault is None, data.fault
    assert data.unames("Axis1") == [(f"{_GEO}.[All]",), (f"{_GEO}.[City].&[DE]&[Berlin]",)]
    assert data.grid() == [[str(_total())], [None]]

    # A calculation has its value there, as for the same member in a whole level.
    plus = "WITH MEMBER [Measures].[Plus] AS '[Measures].[base_amount] + 1' "
    listed = f"{{{_GEO}.[All], {_GEO}.[City].&[DE]&[Berlin]}}"
    data = parse_dataset(await execute(f"{plus}SELECT {{[Measures].[Plus]}} ON 0, {listed} ON 1 FROM [modely]"))
    assert data.fault is None, data.fault
    assert [float(row[0]) for row in data.grid()] == [_total() + 1, 1.0]

    # Bug-19667: also beside a year without data, where two members without data meet.
    for rows, expected in (
        (f"{{{_GEO}.[All], {_GEO}.[City].&[ZZ]&[Nowhere]}}", [("All Geography Channel", {}), ("Nowhere", None)]),
        (f"{_COUNTRY}.[country_code].Members", [
            *((country, {"country_code": country}) for country in ("AE", "DE", "GB")), ("ZZ", None)]),
    ):
        install_modely(monkeypatch, _FactsWithAnEmptyCountry())
        data = parse_dataset(await execute(
            f"{plus}SELECT {{{_YEARS}.[Year].Members}} ON 0, {rows} ON 1 FROM [modely] WHERE ([Measures].[Plus])"
        ))
        assert data.fault is None, data.fault
        assert data.captions("Axis0") == [("2025",), ("2026",), ("(blank)",)]
        assert data.captions("Axis1") == [(name,) for name, _facts in expected]
        assert [[float(value) for value in row] for row in data.grid()] == [
            [1.0] * 3 if facts is None else
            [_total(business_date_year=year, **facts) + 1 for year in (2025, 2026)] + [1.0]
            for _name, facts in expected
        ]


@pytest.mark.asyncio
@pytest.mark.parametrize("axis_format", ["TupleFormat", "ClusterFormat"])
async def test_mixed_levels_on_both_axes_keep_cross_axis_cells_and_duplicates(monkeypatch, axis_format):
    """Bug-11823: canonical subtotal members survive both wire formats."""
    data, _router = await _answer(
        monkeypatch,
        f"SELECT {{{_YEARS}.[All], {_YEARS}.[Year].&[2025]}} ON 0, "
        f"{{{_GEO}.[City].&[DE]&[Berlin], {_GEO}.[All], {_GEO}.[City].&[DE]&[Berlin]}} ON 1 "
        "FROM [modely] WHERE ([Measures].[base_amount])",
        axis_format=axis_format,
    )
    assert data.fault is None, data.fault
    assert data.unames("Axis0") == [(f"{_YEARS}.[All]",), (canonical_member_uname(_YEARS, "Year", [2025], is_multi_level=True),)]
    assert data.unames("Axis1") == [(f"{_GEO}.[City].&[DE]&[Berlin]",), (f"{_GEO}.[All]",),
                                    (f"{_GEO}.[City].&[DE]&[Berlin]",)]
    berlin = _total(country_code="DE", city_name="Berlin")
    berlin_2025 = _total(country_code="DE", city_name="Berlin", business_date_year=2025)
    assert [float(data.cells[i]) for i in range(6)] == [
        berlin, berlin_2025, _total(), _total(business_date_year=2025), berlin, berlin_2025,
    ]


@pytest.mark.asyncio
async def test_mixed_levels_keep_source_average_at_each_requested_grain(monkeypatch):
    router = FactRouter(_FACTS)
    install_modely(monkeypatch, router, measures=[{"name": "base_amount", "default_agg": "avg"}])
    data = parse_dataset(await execute(
        f"SELECT {{[Measures].[base_amount]}} ON 0, "
        f"{{{_GEO}.[All], {_GEO}.[Country].&[GB], {_GEO}.[City].&[DE]&[Berlin]}} ON 1 FROM [modely]"
    ))
    assert data.fault is None, data.fault
    assert [float(data.cells[i]) for i in range(3)] == [
        _total() / len(_FACTS), _total(country_code="GB") / 4,
        _total(country_code="DE", city_name="Berlin") / 2,
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("aggregation", ["sum", "avg"])
@pytest.mark.parametrize("measure_axis", [0, 1])
async def test_mixed_level_calculation_uses_original_grand_total_context(
    monkeypatch, aggregation, measure_axis,
):
    router = FactRouter(_FACTS)
    install_modely(monkeypatch, router, measures=[{"name": "base_amount", "default_agg": aggregation}])
    data = parse_dataset(await execute(
        "WITH MEMBER [Measures].[PctGT] AS '[Measures].[base_amount] / "
        f"([Measures].[base_amount], {_GEO}.[All])' "
        f"SELECT {{[Measures].[PctGT]}} ON {measure_axis}, "
        f"{{{_GEO}.[All], {_GEO}.[Country].&[GB]}} ON {1 - measure_axis} FROM [modely]"
    ))
    assert data.fault is None, data.fault
    assert data.unames(f"Axis{1 - measure_axis}") == [
        (f"{_GEO}.[All]",), (f"{_GEO}.[Country].&[GB]",),
    ]
    numerator = _total(country_code="GB") / (4 if aggregation == "avg" else 1)
    denominator = _total() / (len(_FACTS) if aggregation == "avg" else 1)
    assert [float(data.cells[i]) for i in range(2)] == pytest.approx([1.0, numerator / denominator])


@pytest.mark.asyncio
@pytest.mark.parametrize("member_axis", [0, 1])
async def test_absent_qualified_member_faults_instead_of_substituting_another_parent(monkeypatch, member_axis):
    install_modely(monkeypatch, FactRouter(_FACTS))
    body = await execute(
        f"SELECT {{[Measures].[base_amount]}} ON {1 - member_axis}, "
        f"{{{_GEO}.[All], {_GEO}.[City].&[DE]&[Berlin], "
        f"{_GEO}.[City].&[GB]&[Berlin]}} ON {member_axis} FROM [modely]",
    )
    data = parse_dataset(body)
    assert data.fault and "could not be resolved" in data.fault.lower()
    assert "XMLAnalysisError.0xc10e0002" in body


@pytest.mark.asyncio
@pytest.mark.parametrize("member_axis", [0, 1])
@pytest.mark.parametrize("all_nil", [False, True])
@pytest.mark.parametrize("prune_axes", [(), (0,), (1,), (0, 1)])
async def test_mixed_level_non_empty_is_applied_once_after_assembly(
    monkeypatch, member_axis, all_nil, prune_axes,
):
    facts = [dict(row, base_amount=None if all_nil or row["city_name"] == "Berlin"
                  else row["base_amount"]) for row in _FACTS]
    router = FactRouter(facts)
    install_modely(monkeypatch, router)
    expressions = {member_axis: f"{{{_GEO}.[All], {_GEO}.[City].&[DE]&[Berlin]}}",
                   1 - member_axis: "{[Measures].[base_amount]}"}
    axes = ", ".join(("NON EMPTY " if axis in prune_axes else "")
                     + expressions[axis] + f" ON {axis}" for axis in (0, 1))
    data = parse_dataset(await execute(f"SELECT {axes} FROM [modely]"))
    assert data.fault is None, data.fault
    expected_members = [] if all_nil and member_axis in prune_axes else [(f"{_GEO}.[All]",)]
    if member_axis not in prune_axes:
        expected_members.append((f"{_GEO}.[City].&[DE]&[Berlin]",))
    assert data.unames(f"Axis{member_axis}") == expected_members
    expected_measures = [] if all_nil and 1 - member_axis in prune_axes else [("[Measures].[base_amount]",)]
    assert data.unames(f"Axis{1 - member_axis}") == expected_measures
    if all_nil:
        assert all(value is None for value in data.cells.values())
    else:
        assert float(data.cells[0]) == _total() - _total(country_code="DE", city_name="Berlin")
        assert data.cells.get(1) is None


@pytest.mark.asyncio
async def test_mixed_level_incomplete_cellset_is_an_error(monkeypatch):
    from src.dax import xmla_server
    from src.dax.mdx_filter_tree import CELL_DATA_RE

    build = xmla_server.build_real_execute_response

    def without_cells(*args, **kwargs):
        return CELL_DATA_RE.sub("", build(*args, **kwargs))

    monkeypatch.setattr(xmla_server, "build_real_execute_response", without_cells)
    data, _router = await _answer(
        monkeypatch,
        f"SELECT {{[Measures].[base_amount]}} ON 0, "
        f"NON EMPTY {{{_GEO}.[All], {_GEO}.[Country].&[GB]}} ON 1 FROM [modely]",
    )
    assert data.fault and "incomplete Execute response" in data.fault


@pytest.mark.asyncio
@pytest.mark.parametrize("measure_axis", [0, 1])
@pytest.mark.parametrize("with_calculation", [False, True])
async def test_mixed_level_repeated_measures_keep_occurrence_order(
    monkeypatch, measure_axis, with_calculation,
):
    names = ["base_amount", "Twice", "base_amount"] if with_calculation else ["base_amount"] * 2
    prelude = ("WITH MEMBER [Measures].[Twice] AS '[Measures].[base_amount] * 2' "
               if with_calculation else "")
    measures = ", ".join(f"[Measures].[{name}]" for name in names)
    data, _router = await _answer(
        monkeypatch,
        prelude + f"SELECT {{{measures}}} ON {measure_axis}, "
        f"{{{_GEO}.[All], {_GEO}.[Country].&[GB]}} ON {1 - measure_axis} FROM [modely]",
    )
    assert data.fault is None, data.fault
    assert data.unames(f"Axis{measure_axis}") == [(f"[Measures].[{name}]",) for name in names]
    totals = [_total(), _total(country_code="GB")]
    expected = [[total * (2 if name == "Twice" else 1) for name in names] for total in totals]
    if measure_axis == 1:
        expected = list(zip(*expected))
    assert [float(data.cells[i]) for i in range(len(names) * 2)] == [v for row in expected for v in row]


@pytest.mark.asyncio
@pytest.mark.parametrize("measure_axis", [0, 1])
@pytest.mark.parametrize("percentage", [False, True])
async def test_mixed_level_named_reference_keeps_original_member_context(monkeypatch, measure_axis, percentage):
    reference = f"([Measures].[base_amount], {_GEO}.[Country].&[DE])"
    difference = f"[Measures].[base_amount] - {reference}"
    formula = f"({difference}) / {reference}" if percentage else difference
    data, _router = await _answer(monkeypatch,
        f"WITH MEMBER [Measures].[Diff] AS '{formula}' "
        f"SELECT {{[Measures].[Diff]}} ON {measure_axis}, "
        f"{{{_GEO}.[All], {_GEO}.[Country].&[GB]}} ON {1 - measure_axis} FROM [modely]")
    assert data.fault is None, data.fault
    base = _total(country_code="DE")
    expected = [_total() - base, _total(country_code="GB") - base]
    if percentage:
        expected = [value / base for value in expected]
    assert [float(data.cells[i]) for i in range(2)] == pytest.approx(expected)


@pytest.mark.asyncio
async def test_mixed_level_named_reference_preserves_independent_coordinates(monkeypatch):
    data, _router = await _answer(monkeypatch,
        "WITH MEMBER [Measures].[Diff] AS '[Measures].[base_amount] - "
        f"([Measures].[base_amount], {_GEO}.[Country].&[DE])' "
        f"SELECT {{{_YEARS}.[Year].&[2025], {_YEARS}.[Year].&[2026]}} ON 0, "
        f"{{{_GEO}.[All], {_GEO}.[Country].&[GB]}} ON 1 FROM [modely] "
        "WHERE ([Measures].[Diff])")
    assert data.fault is None, data.fault
    assert [float(data.cells[i]) for i in range(4)] == [373.0, 673.0, 40.0, 40.0]


@pytest.mark.asyncio
@pytest.mark.parametrize("measure_axis", [0, 1])
@pytest.mark.parametrize("percentage", [False, True])
async def test_ancestor_reference_replaces_descendant_coordinates(monkeypatch, measure_axis, percentage):
    """Bug-11988: Country DE replaces GB/London, including its City coordinate."""
    reference = f"([Measures].[base_amount], {_GEO}.[Country].&[DE])"
    difference = f"[Measures].[base_amount] - {reference}"
    formula = f"({difference}) / {reference}" if percentage else difference
    data, _router = await _answer(monkeypatch,
        f"WITH MEMBER [Measures].[Diff] AS '{formula}' "
        f"SELECT {{[Measures].[Diff]}} ON {measure_axis}, "
        f"{{{_GEO}.[All], {_GEO}.[City].&[GB]&[London]}} ON {1 - measure_axis} FROM [modely]")
    assert data.fault is None, data.fault
    base = _total(country_code="DE")
    expected = [_total() - base, _total(country_code="GB", city_name="London") - base]
    if percentage:
        expected = [value / base for value in expected]
    assert [float(data.cells[i]) for i in range(2)] == pytest.approx(expected)


@pytest.mark.asyncio
async def test_ancestor_reference_keeps_independent_year_coordinates(monkeypatch):
    """Bug-11988: removing descendant pins must not remove another hierarchy."""
    data, _router = await _answer(monkeypatch,
        "WITH MEMBER [Measures].[Diff] AS '[Measures].[base_amount] - "
        f"([Measures].[base_amount], {_GEO}.[Country].&[DE])' "
        f"SELECT {{{_YEARS}.[Year].&[2025], {_YEARS}.[Year].&[2026]}} ON 0, "
        f"{{{_GEO}.[All], {_GEO}.[City].&[GB]&[London]}} ON 1 FROM [modely] "
        "WHERE ([Measures].[Diff])")
    assert data.fault is None, data.fault
    expected = [_total(business_date_year=year) - _total(business_date_year=year, country_code="DE")
                for year in (2025, 2026)]
    expected += [_total(business_date_year=year, country_code="GB", city_name="London")
                 - _total(business_date_year=year, country_code="DE") for year in (2025, 2026)]
    assert [float(data.cells[i]) for i in range(4)] == pytest.approx(expected)


@pytest.mark.asyncio
@pytest.mark.parametrize("measure_axis", [0, 1])
@pytest.mark.parametrize("split", [False, True])
@pytest.mark.parametrize("nonempty", [False, True])
async def test_empty_named_reference_keeps_nonempty_difference(monkeypatch, measure_axis, split, nonempty):
    """Bug-11989/Bug-12017: collection and aliased ordinary peers share NULL semantics."""
    facts = [{"country_code": "GB", "base_amount": 80.0},
             {"country_code": "DE", "base_amount": None}]
    router = FactRouter(facts)
    install_modely(monkeypatch, router)
    members = f"{{{_GEO}.[All], {_GEO}.[Country].&[GB]}}" if split else f"{_GEO}.[Country].Members"
    data = parse_dataset(await execute(
        "WITH MEMBER [Measures].[Diff] AS '[Measures].[base_amount] - "
        f"([Measures].[base_amount], {_GEO}.[Country].&[DE])' "
        f"SELECT {{[Measures].[Diff]}} ON {measure_axis}, "
        f"{'NON EMPTY ' if nonempty else ''}{members} ON {1 - measure_axis} FROM [modely]"))
    assert data.fault is None, data.fault
    positions = data.unames(f"Axis{1 - measure_axis}")
    gb_index = positions.index((f"{_GEO}.[Country].&[GB]",))
    assert float(data.cells[gb_index]) == 80
    if split:
        assert float(data.cells[positions.index((f"{_GEO}.[All]",))]) == 80


@pytest.mark.asyncio
@pytest.mark.parametrize("measure_axis", [0, 1])
@pytest.mark.parametrize("percentage", [False, True])
@pytest.mark.parametrize("hierarchy", [_GEO, _COUNTRY])
@pytest.mark.parametrize("split", [False, True])
async def test_all_member_reference_is_a_resolved_unpinned_coordinate(monkeypatch, measure_axis, percentage, hierarchy, split):
    """Bug-11991: All has no member-value pins, but is a valid reference."""
    reference = f"([Measures].[base_amount], {hierarchy}.[All])"
    formula = f"[Measures].[base_amount] - {reference}"
    if percentage:
        formula = f"({formula}) / {reference}"
    gb = f"{hierarchy}.[Country].&[GB]" if hierarchy == _GEO else f"{hierarchy}.[GB]"
    members = f"{{{hierarchy}.[All], {gb}}}" if split else f"{hierarchy}.[Country].Members" if hierarchy == _GEO else f"{hierarchy}.Members"
    data, _router = await _answer(monkeypatch,
        f"WITH MEMBER [Measures].[Diff] AS '{formula}' "
        f"SELECT {{[Measures].[Diff]}} ON {measure_axis}, "
        f"{members} ON {1-measure_axis} FROM [modely]")
    assert data.fault is None, data.fault
    expected = ([0, _total(country_code="GB") - _total()] if split else
                [_total(country_code=country) - _total() for country in ("AE", "DE", "GB")])
    if percentage:
        expected = [value / _total() for value in expected]
    assert [float(data.cells[i]) for i in range(len(expected))] == pytest.approx(expected)


@pytest.mark.asyncio
async def test_all_reference_clears_descendants_and_preserves_independent_years(monkeypatch):
    """Bug-11991: a root reference clears Geo, retaining the current Year."""
    data, _router = await _answer(monkeypatch,
        "WITH MEMBER [Measures].[Diff] AS '[Measures].[base_amount] - "
        f"([Measures].[base_amount], {_GEO}.[All])' "
        f"SELECT {{{_YEARS}.[Year].&[2025], {_YEARS}.[Year].&[2026]}} ON 0, "
        f"{{{_GEO}.[All], {_GEO}.[City].&[GB]&[London]}} ON 1 FROM [modely] "
        "WHERE ([Measures].[Diff])")
    assert data.fault is None, data.fault
    expected = [0, 0] + [_total(business_date_year=year, country_code="GB", city_name="London")
                         - _total(business_date_year=year) for year in (2025, 2026)]
    assert [float(data.cells[i]) for i in range(4)] == pytest.approx(expected)


@pytest.mark.asyncio
async def test_unknown_all_reference_is_not_treated_as_unpinned(monkeypatch):
    data, _router = await _answer(monkeypatch,
        "WITH MEMBER [Measures].[Diff] AS '[Measures].[base_amount] - "
        "([Measures].[base_amount], [Missing].[Missing].[All])' "
        "SELECT {[Measures].[Diff]} ON 0, "
        f"{{{_GEO}.[All], {_GEO}.[Country].&[GB]}} ON 1 FROM [modely]")
    assert data.fault is not None
    assert "re-query" in data.fault.lower()
    assert "retry" in data.fault.lower()
    assert "Missing" not in data.fault
    assert data.cells == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("measure_axis", [0, 1])
@pytest.mark.parametrize("selection", ["country", "city", "mixed"])
@pytest.mark.parametrize("reference", ["All", "DE"])
@pytest.mark.parametrize("subcube", [False, True])
async def test_explicit_reference_replaces_selected_hierarchy_filters(
    monkeypatch, measure_axis, selection, reference, subcube,
):
    """Bug-12018: coordinate replacement precedes filter SQL rendering."""
    country = f"{_GEO}.[Country].&[GB]"
    city = f"{_GEO}.[City].&[GB]&[London]"
    members = {"country": country, "city": city, "mixed": f"{country}, {city}"}[selection]
    ref = f"{_GEO}.[All]" if reference == "All" else f"{_GEO}.[Country].&[DE]"
    source = (f"(SELECT {{{_GEO}.[Country].&[GB], {_GEO}.[Country].&[DE]}} "
              "ON 0 FROM [modely])" if subcube else "[modely]")
    data, _router = await _answer(monkeypatch,
        "WITH MEMBER [Measures].[Diff] AS '[Measures].[base_amount] - "
        f"([Measures].[base_amount], {ref})' "
        f"SELECT {{[Measures].[Diff]}} ON {measure_axis}, {{{members}}} ON {1-measure_axis} "
        f"FROM {source} WHERE ({_YEARS}.[Year].&[2026])")
    assert data.fault is None, data.fault
    denominator = (_total(business_date_year=2026, country_code="DE") if reference == "DE"
                   else sum(row["base_amount"] for row in _FACTS
                            if row["business_date_year"] == 2026
                            and (not subcube or row["country_code"] in ("GB", "DE"))))
    expected = [_total(business_date_year=2026, country_code="GB") - denominator]
    city_value = _total(business_date_year=2026, country_code="GB", city_name="London") - denominator
    if selection == "city":
        expected = [city_value]
    elif selection == "mixed":
        expected.append(city_value)
    assert [float(data.cells[i]) for i in range(len(expected))] == pytest.approx(expected)


@pytest.mark.asyncio
@pytest.mark.parametrize("member_axis", [0, 1])
@pytest.mark.parametrize("sparse", [False, True])
@pytest.mark.parametrize("kind", ["rank", "ordinal", "running"])
@pytest.mark.parametrize("partitioned", [False, True])
@pytest.mark.parametrize("subcube", [False, True])
async def test_level_calculations_use_governed_peers_beyond_display(
    monkeypatch, member_axis, sparse, kind, partitioned, subcube,
):
    """Bug-12019/Bug-12025: numeric and ordinal Rank use the named level."""
    from src.dax import xmla_server

    router = FactRouter(_FACTS)
    install_modely(monkeypatch, router)

    async def pinned_router(**kwargs):
        return {**await router(**kwargs), "executed_deployed_version_id": "version-1",
                "executed_deploy_epoch": 1}

    monkeypatch.setattr(xmla_server, "execute_query", pinned_router)

    async def member_context(_model, dimension, *_args, **_kwargs):
        return {"members": [{"value": value, "key": value, "caption": str(value)}
                            for value in sorted({row[dimension] for row in _FACTS})],
                "complete": True, "executed_deployed_version_id": "version-1", "executed_deploy_epoch": 1}

    monkeypatch.setattr(xmla_server, "get_dimension_members", member_context)
    current = f"{_GEO}.CurrentMember"
    peers = f"{current}.Level.Members"
    formula = (f"Rank({current}, {peers})" if kind == "ordinal" else
               f"Rank({current}, {peers}, [Measures].[base_amount])" if kind == "rank" else
               f"Sum(Head({peers}, Rank({current}, {peers})), [Measures].[base_amount])")
    members = (f"{{{_GEO}.[All], {_GEO}.[Country].&[DE]}}" if sparse else
               f"{{{_GEO}.[All], {_GEO}.[Country].Members}}" if partitioned else f"{_GEO}.[Country].Members")
    if subcube and not sparse:
        members = f"{{{_GEO}.[All], {_GEO}.[Country].&[DE], {_GEO}.[Country].&[GB]}}"
    other = f"{{{_YEARS}.[Year].&[2025], {_YEARS}.[Year].&[2026]}}" if partitioned else "{[Measures].[Result]}"
    source = (f"(SELECT {{{_GEO}.[Country].&[GB], {_GEO}.[Country].&[DE]}} ON 0 FROM [modely])"
              if subcube else "[modely]")
    data = parse_dataset(await execute(
        f"WITH MEMBER [Measures].[Result] AS '{formula}' "
        f"SELECT {members} ON {member_axis}, {other} ON {1-member_axis} FROM {source} "
        + ("WHERE ([Measures].[Result])" if partitioned else "")))
    assert data.fault is None, (data.fault, router.sql)
    de = data.unames(f"Axis{member_axis}").index((f"{_GEO}.[Country].&[DE]",))
    width = len(data.unames("Axis0"))
    for index, year in enumerate((2025, 2026) if partitioned else (None,)):
        ordinal = index * width + de if member_axis == 0 else de * width + index
        scope = {"business_date_year": year} if year else {}
        expected = 2 if kind == "rank" else (1 if subcube else 2) if kind == "ordinal" else sum(_total(country_code=c, **scope) for c in (("DE",) if subcube else ("AE", "DE")))
        assert float(data.cells[ordinal]) == pytest.approx(expected)
    if sparse:
        for index, year in enumerate((2025, 2026) if partitioned else (None,)):
            ordinal = index * width if member_axis == 0 else index
            scope = {"business_date_year": year} if year else {}
            total = sum(_total(country_code=c, **scope) for c in (("DE", "GB") if subcube else ("AE", "DE", "GB")))
            assert float(data.cells[ordinal]) == (total if kind == "running" else 1)


@pytest.mark.asyncio
@pytest.mark.parametrize("member_axis", [0, 1])
@pytest.mark.parametrize("kind", ["rank", "ordinal", "running"])
@pytest.mark.parametrize("partitioned", [False, True])
@pytest.mark.parametrize("selected", ["Berlin", "Springfield"])
async def test_level_peers_keep_full_member_paths_across_parents(monkeypatch, member_axis, kind, partitioned, selected):
    """Bug-12026: ancestors identify City members; Year partitions them."""
    from src.dax import xmla_server

    router = FactRouter(_FACTS)
    install_modely(monkeypatch, router)

    async def pinned_router(**kwargs):
        return {**await router(**kwargs), "executed_deployed_version_id": "version-1", "executed_deploy_epoch": 1}

    async def members(_model, dimension, *_args, **_kwargs):
        return {"members": [{"key": value, "value": value} for value in sorted({row[dimension] for row in _FACTS})],
                "complete": True, "executed_deployed_version_id": "version-1", "executed_deploy_epoch": 1}

    monkeypatch.setattr(xmla_server, "execute_query", pinned_router)
    monkeypatch.setattr(xmla_server, "get_dimension_members", members)
    current = f"{_GEO}.CurrentMember"
    peers = f"{current}.Level.Members"
    formula = (f"Rank({current}, {peers})" if kind == "ordinal" else
               f"Rank({current}, {peers}, [Measures].[base_amount])" if kind == "rank" else
               f"Sum(Head({peers}, Rank({current}, {peers})), [Measures].[base_amount])")
    other = f"{{{_YEARS}.[Year].&[2025], {_YEARS}.[Year].&[2026]}}" if partitioned else "{[Measures].[Result]}"
    country = "DE" if selected == "Berlin" else "GB"
    data = parse_dataset(await execute(
        f"WITH MEMBER [Measures].[Result] AS '{formula}' SELECT "
        f"{{{_GEO}.[All], {_GEO}.[City].&[{country}]&[{selected}]}} ON {member_axis}, {other} ON {1-member_axis} "
        "FROM [modely] " + ("WHERE ([Measures].[Result])" if partitioned else "")))
    assert data.fault is None, (data.fault, router.sql)
    width = len(data.unames("Axis0"))
    for index, year in enumerate((2025, 2026) if partitioned else (None,)):
        ordinal = index * width + 1 if member_axis == 0 else width + index
        scope = {"business_date_year": year} if year else {}
        expected = ((4 if selected == "Berlin" else 1) if kind == "rank" else
                    (2 if selected == "Berlin" else 5) if kind == "ordinal" else
                    _total(country_code="AE", **scope) + _total(country_code="DE", city_name="Berlin", **scope)
                    if selected == "Berlin" else _total(**scope))
        assert float(data.cells[ordinal]) == pytest.approx(expected)


@pytest.mark.asyncio
@pytest.mark.parametrize("member_axis", [0, 1])
@pytest.mark.parametrize("mixed", [False, True])
@pytest.mark.parametrize("partitioned", [False, True])
@pytest.mark.parametrize("navigation,offset", [("PrevMember", -1), ("NextMember", 1), ("Lag(2)", -2), ("Lead(2)", 2)])
@pytest.mark.parametrize("percentage", [False, True])
async def test_relative_members_use_complete_paths_across_parents(
    monkeypatch, member_axis, mixed, partitioned, navigation, offset, percentage,
):
    """Bug-12121: ancestor keys identify City; only Year partitions its cells."""
    from src.dax import xmla_server

    router = FactRouter(_FACTS)
    install_modely(monkeypatch, router)

    async def pinned_router(**kwargs):
        return {**await router(**kwargs), "executed_deployed_version_id": "version-1", "executed_deploy_epoch": 1}

    async def members(_model, dimension, *_args, **_kwargs):
        return {"members": [{"value": value, "key": value} for value in sorted({row[dimension] for row in _FACTS})],
                "complete": True, "executed_deployed_version_id": "version-1", "executed_deploy_epoch": 1}

    monkeypatch.setattr(xmla_server, "execute_query", pinned_router)
    monkeypatch.setattr(xmla_server, "get_dimension_members", members)
    base = "[Measures].[base_amount]"
    reference = f"({base}, {_GEO}.CurrentMember.{navigation})"
    formula = f"({base} - {reference}) / {reference}" if percentage else f"{base} - {reference}"
    cities = ", ".join(f"{_GEO}.[City].&[{country}]&[{city}]" for country, city in _CITIES)
    selection = f"{{{_GEO}.[All], {cities}}}" if mixed else f"{{{cities}}}"
    other = f"{_YEARS}.[Year].Members" if partitioned else "{[Measures].[Result]}"
    data = parse_dataset(await execute(
        f"WITH MEMBER [Measures].[Result] AS '{formula}' SELECT {selection} ON {member_axis}, "
        f"{other} ON {1-member_axis} FROM [modely] " + ("WHERE ([Measures].[Result])" if partitioned else "")))
    assert data.fault is None, (data.fault, router.sql)
    width = len(data.unames("Axis0"))
    for year_index, year in enumerate((2025, 2026) if partitioned else (None,)):
        scope = {"business_date_year": year} if year else {}
        for index, (country, city) in enumerate(_CITIES):
            value = _total(country_code=country, city_name=city, **scope)
            predecessor = index + offset
            previous = (_total(country_code=_CITIES[predecessor][0], city_name=_CITIES[predecessor][1], **scope)
                        if 0 <= predecessor < len(_CITIES) else 0)
            expected = (value - previous) / previous if percentage and previous else None if percentage else value - previous
            member_index = index + int(mixed)
            ordinal = year_index * width + member_index if member_axis == 0 else member_index * width + year_index
            if expected is None:
                assert data.cells.get(ordinal) is None
            else:
                assert float(data.cells[ordinal]) == pytest.approx(expected), (country, city, year, data.cells, router.sql)


@pytest.mark.asyncio
@pytest.mark.parametrize("member_axis", [0, 1])
async def test_relative_member_paths_share_the_axis_null_key_representation(monkeypatch, member_axis):
    """Bug-12134: raw SQL NULL and its published blank member share one coordinate."""
    from src.dax import xmla_server

    router = FactRouter([
        {"country_code": "AE", "city_name": None, "base_amount": 10},
        {"country_code": "DE", "city_name": "None", "base_amount": 40},
        {"country_code": "GB", "city_name": "C", "base_amount": 90},
    ])
    install_modely(monkeypatch, router)

    async def pinned_router(**kwargs):
        return {**await router(**kwargs), "executed_deployed_version_id": "version-1", "executed_deploy_epoch": 1}

    monkeypatch.setattr(xmla_server, "execute_query", pinned_router)
    data = parse_dataset(await execute(
        "WITH MEMBER [Measures].[D] AS '[Measures].[base_amount] - "
        f"([Measures].[base_amount], {_GEO}.CurrentMember.PrevMember)' "
        f"SELECT {_GEO}.[City].Members ON {member_axis}, {{[Measures].[D]}} ON {1-member_axis} FROM [modely]"))
    assert data.fault is None, (data.fault, router.sql)
    assert data.unames(f"Axis{member_axis}") == [
        (canonical_member_uname(_GEO, "City", ["AE", None], is_multi_level=True),),
        (canonical_member_uname(_GEO, "City", ["DE", "None"], is_multi_level=True),),
        (f"{_GEO}.[City].&[GB]&[C]",),
    ]
    assert [float(data.cells[index]) for index in range(3)] == [10, 30, 50]


@pytest.mark.asyncio
@pytest.mark.parametrize("member_axis", [0, 1])
@pytest.mark.parametrize("kind", ["ordinal", "numeric", "running"])
@pytest.mark.parametrize("level", ["Country", "City"])
@pytest.mark.parametrize("partitioned", [False, True])
async def test_level_peers_include_members_empty_under_independent_slicer(
    monkeypatch, member_axis, kind, level, partitioned,
):
    """Bug-12033: facts supply values, not the membership of Level.Members."""
    from src.dax import xmla_server

    facts = [
        {"country_code": country, "city_name": "shared", "business_date_year": year,
         "base_amount": value}
        for country, year, value in (("AE", 2025, -20.0), ("DE", 2026, 50.0),
                                     ("GB", 2025, -10.0), ("GB", 2026, None))
    ]
    router = FactRouter(facts)
    install_modely(monkeypatch, router)

    async def pinned_router(**kwargs):
        return {**await router(**kwargs), "executed_deployed_version_id": "version-1",
                "executed_deploy_epoch": 1}

    async def members(_model, dimension, *_args, **_kwargs):
        return {"members": [{"key": key, "value": key} for key in sorted({row[dimension] for row in facts})],
                "complete": True, "executed_deployed_version_id": "version-1", "executed_deploy_epoch": 1}

    monkeypatch.setattr(xmla_server, "execute_query", pinned_router)
    monkeypatch.setattr(xmla_server, "get_dimension_members", members)
    current = f"{_GEO}.CurrentMember"
    peers = f"{current}.Level.Members"
    formula = (f"Rank({current}, {peers})" if kind == "ordinal" else
               f"Rank({current}, {peers}, [Measures].[base_amount])" if kind == "numeric" else
               f"Sum(Head({peers}, Rank({current}, {peers})), [Measures].[base_amount])")
    gb = f"{_GEO}.[{level}].&[GB]" + ("&[shared]" if level == "City" else "")
    other = (f"{{{_YEARS}.[Year].&[2025], {_YEARS}.[Year].&[2026]}}" if partitioned
             else "{[Measures].[Result]}")
    data = parse_dataset(await execute(
        f"WITH MEMBER [Measures].[Result] AS '{formula}' SELECT "
        f"{{{_GEO}.[All], {gb}}} ON {member_axis}, {other} ON {1-member_axis} "
        "FROM [modely] WHERE " + ("([Measures].[Result])" if partitioned
                                   else f"({_YEARS}.[Year].&[2025])")))
    assert data.fault is None, (data.fault, router.sql)
    assert data.unames(f"Axis{member_axis}") == [(f"{_GEO}.[All]",), (gb,)]
    width = len(data.unames("Axis0"))
    for index, year in enumerate((2025, 2026) if partitioned else (2025,)):
        ordinal = index * width + 1 if member_axis == 0 else width + index
        expected = 3 if kind == "ordinal" else 2 if kind == "numeric" else -30 if year == 2025 else 50
        assert float(data.cells[ordinal]) == expected
        all_ordinal = index * width if member_axis == 0 else index
        all_expected = (-30 if year == 2025 else 50) if kind == "running" else 1
        assert float(data.cells[all_ordinal]) == all_expected


@pytest.mark.asyncio
@pytest.mark.parametrize("member_axis", [0, 1])
@pytest.mark.parametrize("hops", [0, 1, 2])
@pytest.mark.parametrize("unused", [False, True])
async def test_level_rank_dependencies_keep_the_selected_calculation_population(monkeypatch, member_axis, hops, unused):
    """Bug-12034: referencing ordinal Rank does not change its peer context."""
    from src.dax import xmla_server

    router = FactRouter(_FACTS)
    install_modely(monkeypatch, router)

    async def pinned_router(**kwargs):
        return {**await router(**kwargs), "executed_deployed_version_id": "version-1",
                "executed_deploy_epoch": 1}

    monkeypatch.setattr(xmla_server, "execute_query", pinned_router)
    definitions = (f"WITH MEMBER [Measures].[R] AS 'Rank({_GEO}.CurrentMember, "
                   f"{_GEO}.CurrentMember.Level.Members)' "
                   "MEMBER [Measures].[One] AS '[Measures].[R] + 1' "
                   "MEMBER [Measures].[Two] AS '[Measures].[One] + 1' ")
    measure = "base_amount" if unused else ("R", "One", "Two")[hops]
    data = parse_dataset(await execute(
        definitions + f"SELECT {{[Measures].[{measure}]}} ON {1-member_axis}, "
        f"{{{_GEO}.[All], {_GEO}.[Country].&[GB]}} ON {member_axis} FROM [modely]"))
    assert data.fault is None, (data.fault, router.sql)
    expected = [_total(), _total(country_code="GB")] if unused else [1 + hops, 3 + hops]
    assert [float(data.cells[i]) for i in range(2)] == expected
    domain_queries = [sql for sql in router.sql if '"country_code"' in sql and "LIMIT" in sql]
    assert bool(domain_queries) is not unused


@pytest.mark.asyncio
@pytest.mark.parametrize("member_axis", [0, 1])
@pytest.mark.parametrize("split", [False, True])
@pytest.mark.parametrize("hops", [1, 2])
@pytest.mark.parametrize("kind", ["rank", "running", "difference", "pct_difference", "index", "relative"])
async def test_calculation_contexts_resolve_chained_operands(
    monkeypatch, member_axis, split, hops, kind,
):
    """Bug-12045/Bug-12049: display, peers and references share dependency/grain rules."""
    from src.dax import xmla_server

    facts = [dict(row, chargeback_amount=float(index + 1)) for index, row in enumerate(_FACTS)]
    router = FactRouter(facts)
    install_modely(monkeypatch, router)

    async def pinned_router(**kwargs):
        return {**await router(**kwargs), "executed_deployed_version_id": "version-1",
                "executed_deploy_epoch": 1}

    async def members(_model, dimension, *_args, **_kwargs):
        return {"members": [{"key": key, "value": key} for key in sorted({row[dimension] for row in _FACTS})],
                "complete": True, "executed_deployed_version_id": "version-1", "executed_deploy_epoch": 1}

    monkeypatch.setattr(xmla_server, "execute_query", pinned_router)
    monkeypatch.setattr(xmla_server, "get_dimension_members", members)
    operand = "Twice" if hops == 1 else "FourTimes"
    measure = f"[Measures].[{operand}]"
    current = f"{_GEO}.CurrentMember"
    peers = f"{current}.Level.Members"
    reference = f"({measure}, {_GEO}.[Country].&[DE])"
    difference = f"{measure} - {reference}"
    formula = {
        "rank": f"Rank({current}, {peers}, {measure})",
        "running": f"Sum(Head({peers}, Rank({current}, {peers})), {measure})",
        "difference": difference,
        "pct_difference": f"({difference}) / {reference}",
        "index": f"{measure} / Avg(Descendants({_GEO}.[All], {_GEO}.[Country]), {measure}) * 100",
        "relative": f"{measure} - ({measure}, {current}.PrevMember)",
    }[kind]
    selection = (f"{{{_GEO}.[All], {_GEO}.[Country].&[DE]}}" if split
                 else f"{_GEO}.[Country].Members")
    data = parse_dataset(await execute(
        "WITH MEMBER [Measures].[Twice] AS '[Measures].[base_amount] * 2' "
        "MEMBER [Measures].[FourTimes] AS '[Measures].[Twice] * 2 + [Measures].[chargeback_amount]' "
        f"MEMBER [Measures].[Result] AS '{formula}' "
        f"SELECT {selection} ON {member_axis}, {{[Measures].[Result]}} ON {1-member_axis} "
        f"FROM [modely] WHERE ({_YEARS}.[Year].&[2025])"))
    assert data.fault is None, (data.fault, router.sql)
    countries = ["DE"] if split else ["AE", "DE", "GB"]
    width = len(data.unames("Axis0"))

    def operand_amount(country=None):
        selected = [row for row in facts if row["business_date_year"] == 2025
                    and (country is None or row["country_code"] == country)]
        return sum(row["base_amount"] * 2**hops
                   + (row["chargeback_amount"] if hops == 2 else 0) for row in selected)

    for country in countries:
        position = data.unames(f"Axis{member_axis}").index((f"{_GEO}.[Country].&[{country}]",))
        ordinal = position if member_axis == 0 else position * width
        amount = operand_amount(country)
        ref_amount = operand_amount("DE")
        previous = {"AE": None, "DE": "AE", "GB": "DE"}[country]
        expected = {
            "rank": {"AE": 3, "DE": 2, "GB": 1}[country],
            "running": sum(operand_amount(c) for c in ("AE", "DE", "GB") if c <= country),
            "difference": amount - ref_amount,
            "pct_difference": (amount - ref_amount) / ref_amount,
            "index": amount / (operand_amount() / 3) * 100,
            "relative": amount if previous is None else amount - operand_amount(previous),
        }[kind]
        if expected is None:
            assert data.cells.get(ordinal) is None
        else:
            assert float(data.cells[ordinal]) == pytest.approx(expected)
    if split:
        total, reference_amount = operand_amount(), operand_amount("DE")
        all_expected = {
            "rank": 1, "running": total, "difference": total - reference_amount,
            "pct_difference": (total - reference_amount) / reference_amount,
            "index": 300, "relative": total,
        }[kind]
        assert float(data.cells[0]) == pytest.approx(all_expected)
    assert not any('"Twice"' in sql or '"FourTimes"' in sql for sql in router.sql)


@pytest.mark.asyncio
@pytest.mark.parametrize("percentage", [False, True])
@pytest.mark.parametrize("session_definition", [False, True])
@pytest.mark.parametrize("used", ["unused", "direct", "transitive"])
async def test_only_reachable_difference_definitions_contribute_reference_reads(
    monkeypatch, tmp_path, percentage, session_definition, used,
):
    """Bug-12046: an unused unavailable operand cannot fail an unrelated report."""
    from src.dax import session_store, xmla_server

    router = FactRouter(_FACTS)
    install_modely(monkeypatch, router)

    async def pinned_router(**kwargs):
        return {**await router(**kwargs), "executed_deployed_version_id": "version-1",
                "executed_deploy_epoch": 1}

    monkeypatch.setattr(xmla_server, "execute_query", pinned_router)
    base = "Unavailable" if used == "unused" else "base_amount"
    reference = f"([Measures].[{base}], {_COUNTRY}.[DE])"
    formula = f"[Measures].[{base}] - {reference}"
    if percentage:
        formula = f"({formula}) / {reference}"
    definition = f"MEMBER [Measures].[Comparison] AS '{formula}' "
    wrapper = "MEMBER [Measures].[Wrapped] AS '[Measures].[Comparison] + 1' "
    selected = {"unused": "base_amount", "direct": "Comparison", "transitive": "Wrapped"}[used]
    statement = (f"SELECT {{[Measures].[{selected}]}} ON 0, {_COUNTRY}.Members ON 1 FROM [modely]")
    session_id = "r42-difference-definition"
    if session_definition:
        monkeypatch.setenv("XMLA_SESSION_CACHE_PATH", str(tmp_path / "sessions.json"))
        session_store._reset_for_tests()
        await session_store.put(session_id, "token", principal=("acme-demo", "2cef7279-0641-4406-9676-8d93ccc8b7b3"))
    try:
        if session_definition:
            for member in (definition, wrapper):
                created = await execute("CREATE SESSION " + member, session_id=session_id)
                assert "Fault" not in created
        else:
            statement = "WITH " + definition + wrapper + statement
        data = parse_dataset(await execute(statement, session_id=session_id))
        assert data.fault is None, (data.fault, router.sql)
        amounts = [_total(country_code=country) for country in ("AE", "DE", "GB")]
        reference_amount = _total(country_code="DE")
        expected = amounts if used == "unused" else [
            ((value - reference_amount) / reference_amount if percentage else value - reference_amount)
            + (1 if used == "transitive" else 0) for value in amounts
        ]
        assert [float(data.cells[i]) for i in range(3)] == pytest.approx(expected)
        # The country members the axis shows without NON EMPTY are read once;
        # every other read is a value read.
        value_reads = [sql for sql in router.sql if '"base_amount"' in sql]
        assert len(router.sql) == len(value_reads) + 1, router.sql
        if used == "unused":
            assert len(value_reads) == 1
        else:
            assert len(value_reads) > 1
        assert not any("Unavailable" in sql for sql in router.sql)
    finally:
        if session_definition:
            session_store._reset_for_tests()


@pytest.mark.asyncio
@pytest.mark.parametrize("member_axis", [0, 1])
@pytest.mark.parametrize("mixed", [False, True])
@pytest.mark.parametrize("ordinal_only", [False, True])
@pytest.mark.parametrize("measured", [False, True])
async def test_non_empty_member_assembly_obeys_the_response_value_contract(
    monkeypatch, member_axis, mixed, ordinal_only, measured,
):
    """Bug-12047: measureless/ordinal browsing retains empty member positions."""
    router = FactRouter([{"country_code": "AE", "base_amount": None},
                         {"country_code": "DE", "base_amount": 10.0}])
    install_modely(monkeypatch, router)
    selected = [f"{_GEO}.[Country].&[AE]"]
    if mixed:
        selected.insert(0, f"{_GEO}.[All]")
    axes = [f"NON EMPTY {{{', '.join(selected)}}} ON {member_axis}"]
    if measured:
        axes.append(f"{{[Measures].[base_amount]}} ON {1-member_axis}")
    statement = "SELECT " + ", ".join(axes) + " FROM [modely]"
    if ordinal_only:
        statement += " CELL PROPERTIES CELL_ORDINAL"
    data = parse_dataset(await execute(statement))
    assert data.fault is None, data.fault
    expected = selected if not measured else selected[:-1]
    assert data.unames(f"Axis{member_axis}") == [(member,) for member in expected]
    if not measured:
        assert all(value is None for value in data.cells.values())
        assert not any("base_amount" in sql for sql in router.sql)
    elif mixed:
        assert float(data.cells[0]) == 10


@pytest.mark.asyncio
@pytest.mark.parametrize("member_axis", [0, 1])
async def test_full_level_rank_control_keeps_independent_hierarchy_axis(monkeypatch, member_axis):
    """Bug-12027: plain-axis fallback keeps a selected Year's declared level."""
    from src.dax import xmla_server

    router = FactRouter(_FACTS)
    install_modely(monkeypatch, router)

    async def pinned_router(**kwargs):
        return {**await router(**kwargs), "executed_deployed_version_id": "version-1", "executed_deploy_epoch": 1}

    async def members(_model, dimension, *_args, **_kwargs):
        return {"members": [{"key": value, "value": value, "caption": str(value)}
                            for value in sorted({row[dimension] for row in _FACTS})],
                "complete": True, "executed_deployed_version_id": "version-1", "executed_deploy_epoch": 1}

    monkeypatch.setattr(xmla_server, "execute_query", pinned_router)
    monkeypatch.setattr(xmla_server, "get_dimension_members", members)
    data = parse_dataset(await execute(
        "WITH MEMBER [Measures].[Result] AS "
        f"'Rank({_GEO}.CurrentMember, {_GEO}.CurrentMember.Level.Members, [Measures].[base_amount])' "
        f"SELECT {_GEO}.[Country].Members ON {member_axis}, "
        f"{{{_YEARS}.[Year].&[2025], {_YEARS}.[Year].&[2026]}} ON {1-member_axis} "
        "FROM [modely] WHERE ([Measures].[Result])"))
    assert data.fault is None, data.fault
    width = len(data.unames("Axis0"))
    for country_index, rank in enumerate((3, 2, 1)):
        for year_index in range(2):
            ordinal = year_index * width + country_index if member_axis == 0 else country_index * width + year_index
            assert float(data.cells[ordinal]) == rank


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["truncated", "deployment", "missing_measure",
                                     "domain_truncated", "domain_deployment", "domain_missing_key",
                                     "domain_missing_member"])
async def test_level_peer_query_must_return_complete_same_deployment_values(monkeypatch, failure):
    from src.dax import xmla_server

    router = FactRouter(_FACTS)
    install_modely(monkeypatch, router)

    async def peer_router(**kwargs):
        result = {**await router(**kwargs), "executed_deployed_version_id": "version-1",
                  "executed_deploy_epoch": 1}
        if 'SUM("base_amount")' in kwargs["sql"] and '"country_code"' in kwargs["sql"] and "WHERE" not in kwargs["sql"]:
            if failure == "truncated":
                result["truncated"] = True
            elif failure == "deployment":
                result["executed_deploy_epoch"] = 2
            elif failure == "missing_measure":
                result["columns"].remove("base_amount")
        if "LIMIT" in kwargs["sql"]:
            if failure == "domain_truncated":
                result["truncated"] = True
            elif failure == "domain_deployment":
                result["executed_deploy_epoch"] = 2
            elif failure == "domain_missing_key":
                result["rows"][0].pop("country_code")
            elif failure == "domain_missing_member":
                result["rows"].pop(0)
        return result

    monkeypatch.setattr(xmla_server, "execute_query", peer_router)
    data = parse_dataset(await execute(
        "WITH MEMBER [Measures].[Rank] AS "
        f"'Rank({_GEO}.CurrentMember, {_GEO}.CurrentMember.Level.Members, [Measures].[base_amount])' "
        f"SELECT {{[Measures].[Rank]}} ON 0, {{{_GEO}.[All], {_GEO}.[Country].&[DE]}} ON 1 FROM [modely]"))
    reason = "requires complete member results" if failure.endswith("truncated") else "peer set"
    assert data.fault and reason in data.fault
    assert data.cells == {}


@pytest.mark.asyncio
async def test_complete_level_peer_context_respects_its_member_budget(monkeypatch):
    from src.dax import xmla_server

    router = FactRouter(_FACTS)
    install_modely(monkeypatch, router)

    async def pinned_router(**kwargs):
        return {**await router(**kwargs), "executed_deployed_version_id": "version-1", "executed_deploy_epoch": 1}

    monkeypatch.setattr(xmla_server, "execute_query", pinned_router)
    monkeypatch.setattr(xmla_server._get_settings(), "MEMBER_DISCOVERY_LIMIT", 4)
    data = parse_dataset(await execute(
        "WITH MEMBER [Measures].[R] AS "
        f"'Rank({_GEO}.CurrentMember, {_GEO}.CurrentMember.Level.Members)' SELECT "
        f"{{{_GEO}.[All], {_GEO}.[Country].&[DE]}} ON 0, "
        f"{{{_YEARS}.[Year].&[2025], {_YEARS}.[Year].&[2026]}} ON 1 "
        "FROM [modely] WHERE ([Measures].[R])"))
    assert data.fault and "MEMBER_DISCOVERY_LIMIT" in data.fault
    assert data.cells == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("member_axis", [0, 1])
@pytest.mark.parametrize("selection", ["ordinary", "expanded", "explicit"])
@pytest.mark.parametrize("repeated_leaf", [False, True])
async def test_mixed_member_indexes_preserve_exact_keys_and_ancestor_paths(
    monkeypatch, member_axis, selection, repeated_leaf,
):
    """Bug-12020: source data keys AA and aa are separate members."""
    facts = [{"country_code": country, "city_name": "shared", "base_amount": value}
             for country, value in (("AA", 10.0), ("aa", 20.0))]
    router = FactRouter(facts)
    install_modely(monkeypatch, router)
    level = "City" if repeated_leaf else "Country"
    names = [f"{_GEO}.[{level}].&[{country}]" + ("&[shared]" if repeated_leaf else "")
             for country in ("AA", "aa")]
    members = f"{_GEO}.[{level}].Members"
    expected_names = names
    expected_values = [10, 20]
    if selection != "ordinary":
        members = f"{{{_GEO}.[All], " + (members if selection == "expanded" else ", ".join(names)) + "}"
        expected_names = [f"{_GEO}.[All]", *names]
        expected_values = [30, *expected_values]
    data = parse_dataset(await execute(
        f"SELECT {{[Measures].[base_amount]}} ON {1-member_axis}, {members} ON {member_axis} FROM [modely]"))
    assert data.fault is None, data.fault
    assert data.unames(f"Axis{member_axis}") == [(name,) for name in expected_names]
    assert [float(data.cells[i]) for i in range(len(expected_values))] == expected_values


@pytest.mark.asyncio
@pytest.mark.parametrize("member_axis", [0, 1])
@pytest.mark.parametrize("numeric", [False, True])
@pytest.mark.parametrize("selection", ["ordinary", "expanded", "level_expanded", "explicit"])
async def test_hierarchize_keeps_governed_sibling_order(monkeypatch, member_axis, numeric, selection):
    """Bug-12023/Bug-12024: both Members spellings keep All and native order."""
    keys = [10, 2] if numeric else ["10", "2"]
    router = FactRouter([{"country_code": keys[0], "base_amount": 20.0},
                         {"country_code": keys[1], "base_amount": 10.0}])
    install_modely(monkeypatch, router)
    members = f"{_COUNTRY}.Members"
    if selection == "expanded":
        members = f"{{{_COUNTRY}.[All], {members}}}"
    elif selection == "level_expanded":
        members = f"{{{_COUNTRY}.[All], {_COUNTRY}.[country_code].Members}}"
    elif selection == "explicit":
        members = f"{{{_COUNTRY}.[All], {_COUNTRY}.[{keys[1]}], {_COUNTRY}.[{keys[0]}]}}"
    data = parse_dataset(await execute(
        f"SELECT {{[Measures].[base_amount]}} ON {1-member_axis}, Hierarchize({members}) ON {member_axis} FROM [modely]"))
    assert data.fault is None, data.fault
    order = sorted(keys)
    expected_names = [(canonical_member_uname(_COUNTRY, "country_code", [key], is_multi_level=False),) for key in order]
    values = [10, 20] if numeric else [20, 10]
    if selection != "ordinary":
        expected_names.insert(0, (f"{_COUNTRY}.[All]",))
        values.insert(0, 30)
    assert data.unames(f"Axis{member_axis}") == expected_names
    assert [float(data.cells[i]) for i in range(len(values))] == values


@pytest.mark.asyncio
@pytest.mark.parametrize("member_axis", [0, 1])
@pytest.mark.parametrize("numeric", [False, True])
async def test_hierarchize_places_each_parent_before_its_governed_children(monkeypatch, member_axis, numeric):
    keys = [10, 2] if numeric else ["10", "2"]
    facts = [{"country_code": key, "city_name": city, "base_amount": amount}
             for key, city, amount in ((keys[0], "20", 20.0), (keys[1], "3", 10.0))]
    router = FactRouter(facts)
    install_modely(monkeypatch, router)
    data = parse_dataset(await execute(
        f"SELECT {{[Measures].[base_amount]}} ON {1-member_axis}, "
        f"Hierarchize({{{_GEO}.[City].Members, {_GEO}.[All], {_GEO}.[Country].Members}}) ON {member_axis} FROM [modely]"))
    assert data.fault is None, data.fault
    expected = [(f"{_GEO}.[All]",)]
    values = [30]
    for row in sorted(facts, key=lambda row: row["country_code"]):
        country, city, amount = row["country_code"], row["city_name"], row["base_amount"]
        expected.extend([
            (canonical_member_uname(_GEO, "Country", [country], is_multi_level=True),),
            (canonical_member_uname(_GEO, "City", [country, city], is_multi_level=True),),
        ])
        values.extend([amount, amount])
    assert data.unames(f"Axis{member_axis}") == expected
    assert [float(data.cells[i]) for i in range(len(values))] == values


_ONE_EXPANDED = f"DrilldownMember({{{{DrilldownLevel({{{_GEO}.[All]}})}}}}, {{{_GEO}.[Country].&[DE]}})"


@pytest.mark.asyncio
@pytest.mark.parametrize("axis, grand_total", [
    (_ONE_EXPANDED, True),
    (f"DrilldownMember({{{{DrilldownLevel({{{_GEO}.[All]}},,,INCLUDE_CALC_MEMBERS)}}}}, "
     f"{{{_GEO}.[Country].&[DE]}},,,INCLUDE_CALC_MEMBERS)", True),
    (f"DrilldownMember({{{{{_GEO}.[Country].Members}}}}, {{{_GEO}.[Country].&[DE]}})", False),
], ids=["with-total", "calculated-member-flag", "without-total"])
async def test_expanding_one_member_keeps_the_grand_total_of_the_set(monkeypatch, axis, grand_total):
    """Bug-19600: compared with a real Analysis Services engine."""
    data, router = await _answer(
        monkeypatch, f"SELECT NON EMPTY Hierarchize({axis}){_PROPS} ON 0 FROM [modely] WHERE ([Measures].[base_amount])",
    )
    assert data.fault is None, (data.fault, router.sql)
    expected = [
        ("AE", _total(country_code="AE")), ("DE", _total(country_code="DE")),
        ("Berlin", _total(city_name="Berlin")),
        ("Springfield", _total(country_code="DE", city_name="Springfield")),
        ("GB", _total(country_code="GB")),
    ]
    if grand_total:
        expected.insert(0, ("All Geography Channel", _total()))
    actual = zip((caption for caption, in data.captions("Axis0")), map(float, data.grid()[0]), strict=True)
    assert list(actual) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("axis, opened", [
    (f"DrilldownLevel({{{_GEO}.[City].Members}})", None),
    (f"DrilldownMember({{{{{_GEO}.[City].Members}}}}, {{{_GEO}.[City].&[DE]&[Berlin]}})", [("DE", "Berlin")]),
], ids=["whole-level", "one-member"])
@pytest.mark.parametrize("member", ["base_amount", "Share"])
async def test_expanding_a_lower_level_does_not_add_the_levels_above(monkeypatch, axis, opened, member):
    """Bug-19610: the set holds the cities and what is below them, no country."""
    data, router = await _answer(
        monkeypatch,
        f"WITH MEMBER [Measures].[Share] AS '[Measures].[base_amount] / ([Measures].[base_amount], {_GEO}.CurrentMember.Parent)' "
        f"SELECT {{[Measures].[{member}]}} ON 0, Hierarchize({axis}){_PROPS} ON 1 FROM [modely]",
    )
    assert data.fault is None, (data.fault, router.sql)
    expected = []
    for country, city in _CITIES:
        value = _total(country_code=country, city_name=city)
        expected.append((city, value / _total(country_code=country) if member == "Share" else value))
        if opened is None or (country, city) in opened:
            expected.append(("Web", 1 if member == "Share" else value))
    actual = [(caption, float(cell)) for (caption,), (cell,) in zip(data.captions("Axis1"), data.grid(), strict=True)]
    assert actual == [(caption, pytest.approx(value)) for caption, value in expected]


@pytest.mark.asyncio
@pytest.mark.parametrize("axis, countries_only", [
    (f"DrilldownLevel({{{_GEO}.[All]}})", True),
    (_ONE_EXPANDED, False),
    (f"DrilldownLevel({{DrilldownLevel({{{_GEO}.[All]}})}},{_GEO}.[Country])", False),
], ids=["collapsed", "one-expanded", "two-levels"])
@pytest.mark.parametrize("reference", ["CurrentMember.Parent", "[All]"], ids=["parent", "total"])
async def test_a_share_is_the_same_whether_a_member_is_expanded_or_not(
    monkeypatch, axis, countries_only, reference,
):
    """Bug-19601, Bug-19607: a share is defined at every level, and the part of
    the report that is not shown still belongs to the total."""
    data, router = await _answer(
        monkeypatch,
        f"WITH MEMBER [Measures].[Share] AS '[Measures].[base_amount] / ([Measures].[base_amount], {_GEO}.{reference})' "
        f"SELECT {{[Measures].[Share]}} ON 0, {axis} ON 1 FROM [modely]",
    )
    assert data.fault is None, (data.fault, router.sql)
    shares, country = [], None
    for (caption,), (cell,) in zip(data.captions("Axis1"), data.grid(), strict=True):
        if caption == "All Geography Channel":
            expected = None if reference != "[All]" else 1
        elif caption in ("AE", "DE", "GB"):
            country = caption
            expected = _total(country_code=country) / _total()
        else:
            expected = _total(country_code=country, city_name=caption) / (
                _total() if reference == "[All]" else _total(country_code=country)
            )
        shares.append(caption)
        assert cell is None if expected is None else float(cell) == pytest.approx(expected), caption
    assert shares[0] == "All Geography Channel"
    assert ("Berlin" in shares) is not countries_only


@pytest.mark.asyncio
async def test_a_share_of_the_total_with_one_member_of_an_outer_field_expanded(monkeypatch):
    """Bug-19607 for two ordinary fields."""
    outer, inner = "[country_code].[country_code]", "[city_name].[city_name]"
    data, router = await _answer(
        monkeypatch,
        "WITH MEMBER [Measures].[Share] AS '[Measures].[base_amount] / "
        f"([Measures].[base_amount], {outer}.[All], {inner}.[All])' SELECT {{[Measures].[Share]}} ON 0, "
        f"DrilldownMember(CrossJoin({{{outer}.[All],{outer}.[country_code].Members}},{{({inner}.[All])}}),"
        f"{{{outer}.[country_code].&[DE]}},{inner}) ON 1 FROM [modely]",
    )
    assert data.fault is None, (data.fault, router.sql)
    shares = {captions: cell and float(cell) for captions, (cell,) in zip(data.captions("Axis1"), data.grid(), strict=True)}
    assert shares["DE", "Dubai"] is None  # a city without data in this country
    assert shares["DE", "Berlin"] == pytest.approx(_total(city_name="Berlin") / _total())
    assert shares["DE", "All city_name"] == pytest.approx(_total(country_code="DE") / _total())


@pytest.mark.asyncio
@pytest.mark.parametrize("members, order", [
    (f"{{{_COUNTRY}.[GB],{_COUNTRY}.[DE]}}", ["GB", "DE"]),
    (f"Hierarchize({{{_COUNTRY}.[GB],{_COUNTRY}.[DE]}})", ["DE", "GB"]),
    (f"TopCount({_COUNTRY}.[country_code].Members, 2, [Measures].[base_amount])", ["GB", "DE"]),
    (f"Filter({_COUNTRY}.[country_code].Members, [Measures].[base_amount] > LIMIT)", ["DE", "GB"]),
], ids=["fixed", "hierarchy-order", "top", "filter"])
@pytest.mark.parametrize("list_first", [False, True])
@pytest.mark.parametrize("aggregation", ["sum", "max"])
async def test_a_list_beside_a_drilled_field_has_the_totals_of_that_field(
    monkeypatch, members, order, list_first, aggregation,
):
    """Bug-19635: each member of the list has its own governed total over the
    other field, which is never added up from the rows shown."""
    facts = [
        # A maximum over both channels is not the sum of the two maxima.
        {**row, "channel_name": channel, "base_amount": row["base_amount"] + 100}
        for row in _FACTS for channel in ("Store", "Web")
    ]
    router = FactRouter(facts)
    install_modely(monkeypatch, router, measures=[
        {**measure, "default_agg": aggregation} for measure in modely_measures()
    ])
    channel = "Hierarchize({DrilldownLevel({[Dimensions].[channel_name].[All]},,,INCLUDE_CALC_MEMBERS)})"
    members = members.replace("LIMIT", "310" if aggregation == "max" else "1500")
    sets = [members, channel] if list_first else [channel, members]
    data = parse_dataset(await execute(
        f"SELECT NON EMPTY CrossJoin({','.join(sets)}){_PROPS} ON 0 FROM [modely] WHERE ([Measures].[base_amount])",
    ))
    assert data.fault is None, (data.fault, router.sql)

    def value(country, name):
        amounts = [row["base_amount"] for row in facts
                   if row["country_code"] == country and name in ("All channel_name", row["channel_name"])]
        return max(amounts) if aggregation == "max" else sum(amounts)

    channels = ["All channel_name", "Store", "Web"]
    pairs = [(c, n) for c in order for n in channels] if list_first else [(c, n) for n in channels for c in order]
    expected = [((c, n) if list_first else (n, c), value(c, n)) for c, n in pairs]
    actual = list(zip(data.captions("Axis0"), map(float, data.grid()[0]), strict=True))
    assert actual == [(captions, float(number)) for captions, number in expected]


@pytest.mark.asyncio
@pytest.mark.parametrize("sets, expected", [
    (f"DrilldownLevel({{{_GEO}.[All]}}),{_COUNTRY}.[country_code].Members",
     [("All Geography Channel", c) for c in ("AE", "DE", "GB")] + [(c, c) for c in ("AE", "DE", "GB")]),
    (f"DrilldownLevel({{{_GEO}.[All]}}),{{{_COUNTRY}.[DE]}}", [("All Geography Channel", "DE"), ("DE", "DE")]),
    (f"{_COUNTRY}.[country_code].Members,{_GEO}.[City].Members",
     [("AE", "Dubai"), ("DE", "Berlin"), ("DE", "Springfield"), ("GB", "London"), ("GB", "Springfield")]),
    (f"Hierarchize(AddCalculatedMembers({{DrilldownLevel({{{_GEO}.[All]}})}})),"
     f"Hierarchize(AddCalculatedMembers({{DrilldownLevel({{{_COUNTRY}.[All]}})}}))",
     [("All Geography Channel", c) for c in ("All country_code", "AE", "DE", "GB")]
     + [(c, second) for c in ("AE", "DE", "GB") for second in ("All country_code", c)]),
    (f"DrilldownLevel({{{_COUNTRY}.[All]}}),DrilldownLevel({{{_GEO}.[All]}})",
     [("All country_code", c) for c in ("All Geography Channel", "AE", "DE", "GB")]
     + [(c, second) for c in ("AE", "DE", "GB") for second in ("All Geography Channel", c)]),
    (f"{_COUNTRY}.[country_code].Members,{_GEO}.[Country].Members", [(c, c) for c in ("AE", "DE", "GB")]),
], ids=["drilled-members", "drilled-list", "lower-level", "both-drilled", "both-drilled-field-first", "first-level"])
async def test_a_field_beside_a_hierarchy_with_the_same_column_keeps_its_place(monkeypatch, sets, expected):
    """Bug-19639: the field was left out, and each position had one member for two fields."""
    data, router = await _answer(
        monkeypatch,
        f"SELECT NON EMPTY CrossJoin({sets}) ON 0 FROM [modely] WHERE ([Measures].[base_amount])",
    )
    assert data.fault is None, (data.fault, router.sql)

    def value(first, second):
        return sum(row["base_amount"] for row in _FACTS
                   if all(name.startswith("All ") or name in (row["country_code"], row["city_name"])
                          for name in (first, second)))

    assert list(zip(data.captions("Axis0"), map(float, data.grid()[0]), strict=True)) == [
        (captions, float(value(*captions))) for captions in expected
    ]


_FIELD_LIST = f"{_COUNTRY}.[country_code].Members"
_LEVEL_LIST = f"{_GEO}.[Country].Members"
_EVERY_COUNTRY = [{"country_code": country} for country in ("AE", "DE", "GB")]


@pytest.mark.asyncio
@pytest.mark.parametrize("hierarchy_first", [True, False])
@pytest.mark.parametrize("level, field, level_members, field_members", [
    (_LEVEL_LIST, _FIELD_LIST, _EVERY_COUNTRY, _EVERY_COUNTRY),
    (_LEVEL_LIST, f"{{{_COUNTRY}.[All],{_FIELD_LIST}}}", _EVERY_COUNTRY, [{}, *_EVERY_COUNTRY]),
    (f"{{{_GEO}.[All],{_LEVEL_LIST}}}", _FIELD_LIST, [{}, *_EVERY_COUNTRY], _EVERY_COUNTRY),
    (f"DrilldownLevel({{{_GEO}.[All]}})", f"DrilldownLevel({{{_COUNTRY}.[All]}})",
     [{}, *_EVERY_COUNTRY], [{}, *_EVERY_COUNTRY]),
    (f"{_GEO}.[Channel].Members", _FIELD_LIST,
     [{"country_code": c, "city_name": t, "channel_name": "Web"} for c, t in _CITIES], _EVERY_COUNTRY),
    (_LEVEL_LIST, f"{{{_COUNTRY}.[country_code].&[DE]}}", _EVERY_COUNTRY[1:2], _EVERY_COUNTRY[1:2]),
    (_LEVEL_LIST, f"TopCount({_FIELD_LIST},2,[Measures].[base_amount])",
     _EVERY_COUNTRY[:0:-1], _EVERY_COUNTRY[:0:-1]),
    (_LEVEL_LIST, f"Filter({_FIELD_LIST},[Measures].[base_amount]>500)", _EVERY_COUNTRY[1:], _EVERY_COUNTRY[1:]),
    (f"DrilldownLevel({{{_GEO}.[All]}})", f"Filter({_FIELD_LIST},[Measures].[base_amount]>500)",
     [{}, *_EVERY_COUNTRY[1:]], _EVERY_COUNTRY[1:]),
], ids=["lists", "field-total", "hierarchy-total", "both-totals", "third-level", "listed-member",
        "top-count", "filter", "filter-beside-totals"])
async def test_a_field_and_a_hierarchy_level_of_one_column_fill_both_axes(
    monkeypatch, level, field, level_members, field_members, hierarchy_first,
):
    """Bug-19651: one of the two axes came back empty, without a message."""
    axes = [(level, level_members, "All Geography Channel"), (field, field_members, "All country_code")]
    (columns, across, all_across), (rows, down, all_down) = axes if hierarchy_first else axes[::-1]
    data, router = await _answer(
        monkeypatch,
        f"SELECT NON EMPTY {columns} ON 0, NON EMPTY {rows} ON 1 FROM [modely] WHERE ([Measures].[base_amount])",
    )
    assert data.fault is None, (data.fault, router.sql)

    def names(members, total):
        return [(list(member.values())[-1] if member else total,) for member in members]

    def value(first, second):
        if any(first[column] != second[column] for column in first.keys() & second.keys()):
            return None
        return str(_total(**first, **{k: v for k, v in second.items() if k not in first}))

    assert data.captions("Axis0") == names(across, all_across)
    assert data.captions("Axis1") == names(down, all_down)
    assert data.grid() == [[value(row, column) for column in across] for row in down]


_FIELD_DE = f"{_COUNTRY}.[country_code].&[DE]"
_LEVEL_GB, _LEVEL_AE = (f"{_GEO}.[Country].&[{country}]" for country in ("GB", "AE"))


@pytest.mark.asyncio
@pytest.mark.parametrize("hierarchy_first", [True, False])
@pytest.mark.parametrize("level, field, level_members, field_members, met", [
    (_LEVEL_GB, _FIELD_DE, ["GB"], ["DE"], []),
    (_LONDON, _FIELD_DE, ["London"], ["DE"], []),
    (f"{_LEVEL_GB},{_LEVEL_AE}", f"{_FIELD_DE},{_COUNTRY}.[country_code].&[GB]", ["GB", "AE"], ["DE", "GB"],
     [("GB", "GB")]),
    (f"{_LEVEL_GB},{_LONDON}", f"{_FIELD_DE},{_COUNTRY}.[country_code].&[GB]", ["GB", "London"], ["DE", "GB"],
     [("GB", "GB"), ("London", "GB")]),
    (f"{_GEO}.[All],{_LEVEL_GB}", _FIELD_DE, ["All Geography Channel", "GB"], ["DE"],
     [("All Geography Channel", "DE")]),
], ids=["no-common-member", "lower-level", "one-common-member", "two-levels", "with-total"])
@pytest.mark.parametrize("non_empty", [False, True])
async def test_two_lists_of_one_column_keep_their_own_members(
    monkeypatch, level, field, level_members, field_members, met, non_empty, hierarchy_first,
):
    """Bug-19654: both axes showed the members of both lists, or only the other list's."""
    prefix = "NON EMPTY " if non_empty else ""
    first, second = (level, field) if hierarchy_first else (field, level)
    data, router = await _answer(
        monkeypatch,
        f"SELECT {prefix}{{{first}}} ON 0, {prefix}{{{second}}} ON 1 FROM [modely] WHERE ([Measures].[base_amount])",
    )
    assert data.fault is None, (data.fault, router.sql)
    if non_empty:
        level_members = [name for name in level_members if any(name == pair[0] for pair in met)]
        field_members = [name for name in field_members if any(name == pair[1] for pair in met)]

    def value(level_name, field_name):
        if (level_name, field_name) not in met:
            return None
        return str(_total(city_name="London") if level_name == "London" else _total(country_code=field_name))

    across, down = (level_members, field_members) if hierarchy_first else (field_members, level_members)
    assert (data.captions("Axis0"), data.captions("Axis1")) == ([(c,) for c in across], [(r,) for r in down])
    assert data.grid() == [
        [value(*((c, r) if hierarchy_first else (r, c))) for c in across] for r in down
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("rows", [
    f"CrossJoin({{{_LEVEL_GB}}},[Dimensions].[channel_name].[channel_name].Members)",
    f"{{{_LEVEL_GB}.Children}}",
], ids=["crossed", "children"])
async def test_two_lists_of_one_column_that_cannot_be_kept_apart_are_refused(monkeypatch, rows):
    """Bug-19654, Bug-19661: members that nobody listed, or two empty axes without a message."""
    data, router = await _answer(
        monkeypatch, f"SELECT {{{_FIELD_DE}}} ON 0, {rows} ON 1 FROM [modely] WHERE ([Measures].[base_amount])",
    )
    assert "members of 'country_code'" in data.fault
    assert router.sql == []


@pytest.mark.asyncio
@pytest.mark.parametrize("columns, rows, name", [
    (f"{_GEO}.[Country].Members", f"{_GEO}.[City].Members", "[Hierarchies].[Geography Channel]"),
    (f"{_GEO}.[Country].&[DE]", f"CrossJoin({_CHANNELS},{{{_LEVEL_GB}.Children}})", "[Hierarchies].[Geography Channel]"),
    (f"{{{_FIELD_DE}}}", f"NON EMPTY {{{_COUNTRY}.[country_code].&[GB]}}", "[Dimensions].[country_code]"),
    (f"{_COUNTRY}.[country_code].Members", f"Head({_COUNTRY}.[country_code].Members,2)", "[Dimensions].[country_code]"),
], ids=["two-levels", "crossed-children", "field-members", "field-cut"])
async def test_one_hierarchy_on_two_axes_is_refused(monkeypatch, columns, rows, name):
    """Bug-19662: rows showed the values of both members of one name."""
    data, _router = await _answer(
        monkeypatch, f"SELECT {columns} ON 0, {rows} ON 1 FROM [modely] WHERE ([Measures].[base_amount])",
    )
    assert f"The hierarchy {name} is on more than one axis" in (data.fault or "")


@pytest.mark.asyncio
@pytest.mark.parametrize("rows", [
    f"NonEmpty({_CHANNELS},{{{_FIELD_DE}}}*{{[Measures].[base_amount]}})",
    f"TopCount({_CHANNELS},1,([Measures].[base_amount],{_FIELD_DE}))",
], ids=["non-empty", "top-count"])
async def test_a_hierarchy_named_only_in_a_condition_is_not_on_the_axis(rows):
    from src.dax.mdx_set_functions import hierarchy_on_two_axes

    statement = f"SELECT {{{_COUNTRY}.[country_code].Members}} ON 0, %s ON 1 FROM [modely]"
    assert hierarchy_on_two_axes(statement % rows) is None
    assert hierarchy_on_two_axes(statement % f"CrossJoin({rows},{{{_FIELD_DE}}})") is not None


_COUNTRY_TOTALS = [("AE", _total(country_code="AE")), ("DE", _total(country_code="DE")), ("GB", _total(country_code="GB"))]


@pytest.mark.asyncio
@pytest.mark.parametrize("listed, total", [
    (f"{{{_COUNTRY}.[All],{_COUNTRY}.[country_code].Members}}", "All country_code"),
    (f"{{{_COUNTRY}.[(All)].Members,{_COUNTRY}.[country_code].Members}}", "All country_code"),
    (f"{{{_GEO}.[All],{_GEO}.[Country].Members}}", "All Geography Channel"),
    # Bug-19700: the total written with its level was lost.
    (f"{{{_COUNTRY}.[(All)].[All],{_COUNTRY}.[country_code].Members}}", "All country_code"),
    (f"{{{_GEO}.[(All)].[All],{_GEO}.[Country].Members}}", "All Geography Channel"),
], ids=["field", "all-level", "hierarchy", "field-level-and-member", "hierarchy-level-and-member"])
@pytest.mark.parametrize("axis, kept", [
    ("LISTED", slice(None)), (f"CrossJoin(LISTED,{_CHANNELS})", slice(None)),
    ("Head(LISTED,2)", slice(2)), ("Tail(LISTED,4)", slice(-4, None)), ("Tail(LISTED,1)", slice(-1, None)),
], ids=["alone", "crossed", "head", "tail-with-total", "tail"])
async def test_a_total_listed_with_its_level_stays_inside_another_set(monkeypatch, listed, total, axis, kept):
    """Bug-19632: the total disappeared without a message."""
    data, router = await _answer(
        monkeypatch,
        f"SELECT {{[Measures].[base_amount]}} ON 0, {axis.replace('LISTED', listed)} ON 1 FROM [modely]",
    )
    assert data.fault is None, (data.fault, router.sql)
    assert [(row[0], float(cells[0])) for row, cells in zip(data.captions("Axis1"), data.grid(), strict=True)] == [
        (total, _total()), *_COUNTRY_TOTALS][kept]


@pytest.mark.asyncio
@pytest.mark.parametrize("listed", [
    f"{{{_COUNTRY}.[country_code].Members,{_COUNTRY}.[All]}}", f"{{{_COUNTRY}.[All],{_COUNTRY}.[DE]}}",
    f"{{{_GEO}.[All],{_GEO}.[City].Members}}", f"{{{_GEO}.[Country].Members,{_GEO}.[City].Members}}",
], ids=["total-last", "total-and-member", "total-and-lower-level", "two-levels"])
async def test_other_lists_of_several_levels_inside_another_set_are_refused(monkeypatch, listed):
    data, router = await _answer(
        monkeypatch,
        f"SELECT {{[Measures].[base_amount]}} ON 0, CrossJoin({listed},{_CHANNELS}) ON 1 FROM [modely]",
    )
    assert "several levels inside another set" in (data.fault or ""), (data.captions("Axis1"), router.sql)


_CHANNEL = "[Dimensions].[channel_name]"
# AE has no API and GB no Store, so the source order of the channels differs per country.
_CHANNEL_FACTS = [
    {**row, "channel_name": channel, "base_amount": row["base_amount"] * factor}
    for row in _FACTS for channel, factor in (("API", 2), ("Store", 3), ("Web", 1))
    if (row["country_code"], channel) not in (("AE", "API"), ("GB", "Store"))
]
_WRITTEN = ("GB", "AE", "DE")
_WEB_FIRST = "{" + ",".join(f"{_CHANNEL}.&[{name}]" for name in ("Web", "Store", "API")) + "}"
_BY_WEB = [("GB", "Web"), ("GB", "API"), ("AE", "Web"), ("AE", "Store"), ("DE", "Web"), ("DE", "Store"), ("DE", "API")]
_BY_API = [("GB", "API"), ("GB", "Web"), ("AE", "Store"), ("AE", "Web"), ("DE", "API"), ("DE", "Store"), ("DE", "Web")]
_ONLY = [(country,) for country in _WRITTEN]
# Bug-19547: the crossed set also holds the pairs without data, which NON EMPTY leaves out after the cut.
_ALL_BY_WEB = [(country, channel) for country in _WRITTEN for channel in ("Web", "Store", "API")]
_ALL_BY_API = [(country, channel) for country in _WRITTEN for channel in ("API", "Store", "Web")]


async def _written_answer(monkeypatch, statement: str):
    router = FactRouter(_CHANNEL_FACTS)
    install_modely(monkeypatch, router)
    return parse_dataset(await execute(statement)), router


def _channel_sum(position) -> float:
    return float(sum(
        row["base_amount"] for row in _CHANNEL_FACTS
        if all(name in (row["country_code"], row["channel_name"]) for name in position)
    ))


@pytest.mark.asyncio
@pytest.mark.parametrize("member", [f"{_GEO}.[Country].&[%s]", f"{_GEO}.[%s]", f"{_COUNTRY}.&[%s]"],
                         ids=["hierarchy-key", "hierarchy-caption", "field"])
@pytest.mark.parametrize("sets, expected", [
    ("{L}", _ONLY),
    ("Distinct({L})", _ONLY),
    ("Filter({L},[Measures].[base_amount]>0)", _ONLY),
    ("Union({A},{B})", _ONLY),
    ("Union({A},{B},ALL)", _ONLY),
    ("Hierarchize({L})", sorted(_ONLY)),
    ("CrossJoin({L},{C})", _BY_WEB),
    ("{L}*{C}", _BY_WEB),
    ("CrossJoin({L},{N}.[channel_name].Members)", _BY_API),
    ("CrossJoin({L},Hierarchize({C}))", _BY_API),
    ("Hierarchize(CrossJoin({L},{C}))", sorted(_BY_API)),
    ("CrossJoin({C},{L})", [(c, w) for c in ("Web", "Store", "API") for w in _WRITTEN if (w, c) in _BY_WEB]),
    ("Head({L},2)", _ONLY[:2]),
    ("Head(CrossJoin({L},{C}),1)", _BY_WEB[:1]),
    ("{Head(CrossJoin({L},{C}),2)}", [pair for pair in _ALL_BY_WEB[:2] if pair in _BY_WEB]),
    ("Tail(CrossJoin({L},{C}),1)", _BY_WEB[-1:]),
    ("Subset(CrossJoin({L},{C}),1,2)", [pair for pair in _ALL_BY_WEB[1:3] if pair in _BY_WEB]),
    ("Head(Filter({L},[Measures].[base_amount]>0),1)", _ONLY[:1]),
])
async def test_a_written_set_keeps_its_order(monkeypatch, member, sets, expected):
    """Bug-19653: the axis had the source order, and a cut of a CrossJoin selected another member."""
    names = [member % country for country in _WRITTEN]
    for mark, text in (("{L}", "{" + ",".join(names) + "}"), ("{A}", "{" + names[0] + "}"),
                       ("{B}", "{" + ",".join(names[1:]) + "}"), ("{C}", _WEB_FIRST), ("{N}", _CHANNEL)):
        sets = sets.replace(mark, text)
    data, router = await _written_answer(
        monkeypatch, f"SELECT NON EMPTY {sets} ON 0 FROM [modely] WHERE ([Measures].[base_amount])",
    )
    assert data.fault is None, (data.fault, router.sql)
    assert list(zip(data.captions("Axis0"), map(float, data.grid()[0]), strict=True)) == [
        (position, _channel_sum(position)) for position in expected
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("sets", ["CrossJoin(CrossJoin({H},{N}),{F})", "CrossJoin({H},{F},{N})"])
async def test_a_field_beside_two_written_lists_of_one_column_keeps_its_order(monkeypatch, sets):
    """Bug-19665: the channels stood in the order in which the first countries of the source have them."""
    for mark, text in (("{H}", f"{_GEO}.[Country]"), ("{F}", _COUNTRY)):
        sets = sets.replace(mark, "{" + ",".join(f"{text}.&[{country}]" for country in _WRITTEN) + "}")
    data, router = await _written_answer(
        monkeypatch, f"SELECT {sets.replace('{N}', f'{_CHANNEL}.[channel_name].Members')} ON 0 "
        "FROM [modely] WHERE ([Measures].[base_amount])",
    )
    assert data.fault is None, (data.fault, router.sql)
    channel = 1 if sets.startswith("CrossJoin(CrossJoin") else 2
    assert [(position[0], position[channel]) for position in data.captions("Axis0")] == _ALL_BY_API
    assert [None if cell is None else float(cell) for cell in data.grid()[0]] == [
        _channel_sum(position) if position in _BY_API else None for position in _ALL_BY_API
    ]


@pytest.mark.asyncio
async def test_a_written_list_of_a_lower_level_keeps_its_numbers(monkeypatch):
    """Bug-19653: two cities of one name keep their own numbers when the list is put in order."""
    cities = (("GB", "Springfield"), ("DE", "Springfield"), ("AE", "Dubai"))
    listed = ",".join(f"{_GEO}.[City].&[{country}]&[{city}]" for country, city in cities)
    data, router = await _written_answer(
        monkeypatch,
        f"SELECT NON EMPTY CrossJoin({{{listed}}},{_WEB_FIRST}) ON 0 FROM [modely] WHERE ([Measures].[base_amount])",
    )
    assert data.fault is None, (data.fault, router.sql)
    assert list(zip(data.captions("Axis0"), map(float, data.grid()[0]), strict=True)) == [
        ((city, channel), float(value))
        for country, city in cities for channel in ("Web", "Store", "API")
        if (value := sum(row["base_amount"] for row in _CHANNEL_FACTS if (
            row["country_code"], row["city_name"], row["channel_name"]) == (country, city, channel)))
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("level", [_GEO, f"{_GEO}.[Country]", _COUNTRY, f"{_COUNTRY}.[country_code]"],
                         ids=["hierarchy", "hierarchy-level", "field", "field-level"])
@pytest.mark.parametrize("cut", ["{S}", "Head({S},1)", "Tail({S},1)"])
async def test_a_set_written_with_captions_keeps_its_order(monkeypatch, level, cut):
    """Bug-19653: the written names are captions, and none of them is a key."""
    captions = {"DE": "Germany", "GB": "Britain", "AE": "Emirates"}
    _install_declared_caption_router(
        monkeypatch, _CHANNEL_FACTS, country_captions=captions, city_captions={city: city for _, city in _CITIES},
    )
    crossed = f"CrossJoin({{{','.join(f'{level}.[{caption}]' for caption in captions.values())}}},{_WEB_FIRST})"
    data = parse_dataset(await execute(
        f"SELECT NON EMPTY {cut.replace('{S}', crossed)} ON 0 FROM [modely] WHERE ([Measures].[base_amount])",
    ))
    assert data.fault is None
    pairs = [(country, channel) for country in captions for channel in ("Web", "Store", "API")]
    pairs = pairs[:1] if cut.startswith("Head") else pairs[-1:] if cut.startswith("Tail") else pairs
    expected = [
        ((captions[country], channel), _channel_sum((country, channel)))
        for country, channel in pairs if (country, channel) in _BY_WEB
    ]
    cells = data.grid()[0] if expected else []
    assert list(zip(data.captions("Axis0"), map(float, cells), strict=True)) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("path", [
    f"{_GEO}.[Country].[GB].[Springfield]", f"{_GEO}.[Country].&[GB].[Springfield]",
    f"{_GEO}.&[GB].[Springfield]", f"{_GEO}.[Country].[GB].[City].[Springfield]",
], ids=["captions", "key-then-caption", "key-without-level", "levels-between"])
@pytest.mark.parametrize("statement", [
    "SELECT {{P}} ON 0 FROM [modely] WHERE ([Measures].[base_amount])",
    "SELECT {[Measures].[base_amount]} ON 0 FROM [modely] WHERE ({P})",
    "SELECT {[Measures].[base_amount]} ON 0 FROM (SELECT {{P}} ON 0 FROM [modely])",
    "SELECT {({P},[Measures].[base_amount])} ON 0 FROM [modely]",
], ids=["axis", "slicer", "subselect", "tuple"])
async def test_a_member_written_as_a_path_of_names_is_refused(monkeypatch, statement, path):
    """Bug-19657: only the start of the path was read, so the country answered for the city."""
    data, _router = await _written_answer(monkeypatch, statement.replace("{P}", path))
    assert "path of several names" in (data.fault or "")


@pytest.mark.asyncio
@pytest.mark.parametrize("member, members", [
    (_COUNTRY, f"{_COUNTRY}.[country_code].Members"), (f"{_GEO}.[Country]", f"{_GEO}.[Country].Members"),
], ids=["field", "hierarchy"])
@pytest.mark.parametrize("sets, expected", [
    ("{{DE},Filter({M},{V}<2000)}", ["DE", "AE"]),
    ("{Filter({M},{V}<2000),{DE}}", ["AE", "DE"]),
    ("{{{DE}}}+Filter({M},{V}<2000)", ["DE", "AE"]),
    ("Union({{DE}},Filter({M},{V}<2000))", ["DE", "AE"]),
    ("{Filter({M},{V}<2000),Filter({M},{V}>3000)}", ["AE", "DE"]),
    ("{{DE},Filter({M},{V}>9999)}", ["DE"]),
    ("{{GB},TopCount({M},1,{V})}", ["GB", "DE"]),
    ("Hierarchize({{DE},BottomCount({M},1,{V})})", ["AE", "DE"]),
])
async def test_a_listed_member_stays_beside_a_filtered_or_ranked_set(monkeypatch, member, members, sets, expected):
    """Bug-19642: the condition of one part was applied to the whole axis."""
    for mark, text in (("{M}", members), ("{V}", "[Measures].[base_amount]"),
                       ("{DE}", f"{member}.&[DE]"), ("{GB}", f"{member}.&[GB]")):
        sets = sets.replace(mark, text)
    data, router = await _written_answer(
        monkeypatch, f"SELECT {sets} ON 0 FROM [modely] WHERE ([Measures].[base_amount])",
    )
    assert data.fault is None, (data.fault, router.sql)
    assert list(zip(data.captions("Axis0"), map(float, data.grid()[0]), strict=True)) == [
        ((country,), _channel_sum((country,))) for country in expected
    ]


@pytest.mark.asyncio
async def test_a_total_beside_a_filtered_set_stays_refused(monkeypatch):
    """Bug-19642: only a list of written members is joined with the members of the filtered set."""
    data, _router = await _written_answer(
        monkeypatch,
        f"SELECT {{{_COUNTRY}.[All],Filter({_COUNTRY}.[country_code].Members,[Measures].[base_amount]<2000)}} ON 0 "
        "FROM [modely] WHERE ([Measures].[base_amount])",
    )
    assert "is a total" in (data.fault or "")


_GENERATE_CITIES = f"{{{_GEO}.[City].&[GB]&[Springfield],{_GEO}.[City].&[DE]&[Springfield],{_GEO}.[City].&[AE]&[Dubai]}}"


@pytest.mark.asyncio
@pytest.mark.parametrize("wrap", ["SELECT {S} ON 0", "WITH SET [s] AS {S} SELECT [s] ON 0"], ids=["axis", "set"])
@pytest.mark.parametrize("sets, expected", [
    ("Generate({{GB}},{{DE},{AE}})", ["DE", "AE"]),
    ("Generate({{GB},{DE}},{{DE},{AE}})", ["DE", "AE"]),
    ("Generate({{GB}},{{DE},{AE}},ALL)", ["DE", "AE"]),
    ("Generate({M},{{DE},{AE}})", ["DE", "AE"]),
    ("Generate({{GB}},{M})", ["AE", "DE", "GB"]),
    ("Generate({[Dimensions].[channel_name].&[Web]},{{DE},{AE}})", ["DE", "AE"]),
    ("Generate({{GB}},Generate({{AE}},{{DE},{AE}}))", ["DE", "AE"]),
    ("Generate({{GB},{DE}},{{C}.CurrentMember})", ["DE", "GB"]),
    ("Generate({{GB}}," + _GENERATE_CITIES + ")", ["Springfield", "Springfield", "Dubai"]),
])
async def test_generate_with_an_independent_second_set_returns_that_set(monkeypatch, wrap, sets, expected):
    """Bug-19660: the members of both sets were read as one filter."""
    data, router = await _written_answer(
        monkeypatch, wrap.replace("{S}", _generate_text(sets)) + " FROM [modely] WHERE ([Measures].[base_amount])",
    )
    assert data.fault is None, (data.fault, router.sql)
    assert data.captions("Axis0") == [(name,) for name in expected]


def _generate_text(sets):
    for mark, text in (("{M}", f"{_COUNTRY}.[country_code].Members"), ("{C}", _COUNTRY),
                       *(("{" + key + "}", f"{_COUNTRY}.&[{key}]") for key in ("DE", "GB", "AE"))):
        sets = sets.replace(mark, text)
    return sets


@pytest.mark.asyncio
@pytest.mark.parametrize("sets", [
    "Generate({},{{DE}})",
    "Generate({{GB},{DE}},{{DE},{AE}},ALL)",
    "Generate(Filter({M},[Measures].[base_amount]>9999),{{DE}})",
    "Generate({{GB},{DE}},TopCount([Dimensions].[channel_name].[channel_name].Members,1,[Measures].[base_amount]))",
    "Generate({{GB},{DE}},TopCount({{C}.CurrentMember}*[Dimensions].[channel_name].[channel_name].Members,1,[Measures].[base_amount]))",
])
async def test_a_generate_that_cannot_be_answered_is_refused(monkeypatch, sets):
    """Bug-19660: a form without a right answer names the function instead of losing members."""
    data, _router = await _written_answer(
        monkeypatch, f"SELECT {_generate_text(sets)} ON 0 FROM [modely] WHERE ([Measures].[base_amount])",
    )
    assert "Generate()" in (data.fault or "")


_GB_CITY, _DE_CITY, _AE_CITY = (f"{_GEO}.[City].&[{country}]&[{city}]" for country, city in (
    ("GB", "Springfield"), ("DE", "Springfield"), ("AE", "Dubai")))
_WEB, _STORE = "[Dimensions].[channel_name].&[Web]", "[Dimensions].[channel_name].&[Store]"


async def _joined_answer(monkeypatch, sets):
    data, router = await _written_answer(
        monkeypatch, f"SELECT NON EMPTY {sets} ON 0 FROM [modely] WHERE ([Measures].[base_amount])",
    )
    assert data.fault is None, (data.fault, router.sql)
    return list(zip(data.captions("Axis0"), map(float, data.grid()[0]), strict=True))


def _city_sum(country, city, channel=None):
    return float(sum(
        row["base_amount"] for row in _CHANNEL_FACTS
        if (row["country_code"], row["city_name"]) == (country, city) and channel in (None, row["channel_name"])
    ))


@pytest.mark.asyncio
@pytest.mark.parametrize("sets, cities", [
    (f"{{{_GB_CITY}}}+{{{_DE_CITY},{_AE_CITY}}}", ["GB", "DE", "AE"]),
    (f"{{{_DE_CITY},{_AE_CITY}}}+{{{_GB_CITY}}}", ["DE", "AE", "GB"]),
    (f"{{{_GB_CITY},{_AE_CITY}}}+{{{_DE_CITY},{_AE_CITY}}}", ["GB", "AE", "DE"]),
    (f"{{{_GEO}.[City].&[Dubai]}}+{{{_DE_CITY},{_GB_CITY}}}", ["AE", "DE", "GB"]),
    (f"Hierarchize({{{_GB_CITY}}}+{{{_DE_CITY},{_AE_CITY}}})", ["AE", "DE", "GB"]),
    (f"Head({{{_GB_CITY}}}+{{{_DE_CITY},{_AE_CITY}}},2)", ["GB", "DE"]),
])
async def test_lists_joined_with_plus_keep_every_member(monkeypatch, sets, cities):
    """Bug-19658: each list was a filter of the whole axis, so nothing was left."""
    assert await _joined_answer(monkeypatch, sets) == [
        ((city,), _city_sum(country, city)) for country in cities
        for city in ["Dubai" if country == "AE" else "Springfield"]
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("sets", [
    f"CrossJoin({{{_GB_CITY}}}+{{{_DE_CITY},{_AE_CITY}}},{{{_WEB}}})",
    f"({{{_GB_CITY}}}+{{{_DE_CITY},{_AE_CITY}}})*{{{_WEB}}}",
    f"{{({_GB_CITY},{_WEB})}}+{{({_DE_CITY},{_WEB}),({_AE_CITY},{_WEB})}}",
])
async def test_lists_joined_with_plus_keep_every_member_when_crossed(monkeypatch, sets):
    """Bug-19658"""
    assert await _joined_answer(monkeypatch, sets) == [
        ((city, "Web"), _city_sum(country, city, "Web"))
        for country, city in (("GB", "Springfield"), ("DE", "Springfield"), ("AE", "Dubai"))
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("join", ["Union({a},{b})", "{{a},{b}}", "{a}+{b}"])
@pytest.mark.parametrize("first, second, countries", [
    (_GB_CITY, _DE_CITY, ("GB", "DE")), (_DE_CITY, _GB_CITY, ("DE", "GB")),
], ids=["GB first", "DE first"])
async def test_joined_crossed_lists_keep_their_order_and_members(monkeypatch, join, first, second, countries):
    """Bug-19653: they came in source order, and cities of one name were added together."""
    sets = join.replace("{a}", f"CrossJoin({{{first}}},{{{_WEB},{_STORE}}})").replace(
        "{b}", f"CrossJoin({{{second}}},{{{_WEB},{_STORE}}})")
    expected = {
        "GB": [(("Springfield", "Web"), _city_sum("GB", "Springfield", "Web"))],
        "DE": [(("Springfield", channel), _city_sum("DE", "Springfield", channel)) for channel in ("Web", "Store")],
    }
    assert await _joined_answer(monkeypatch, sets) == [row for country in countries for row in expected[country]]


@pytest.mark.asyncio
@pytest.mark.parametrize("sets, expected", [
    ("{{DE},{M}}", ["DE", "AE", "GB"]),
    ("{{M},{DE}}", ["AE", "DE", "GB"]),
    ("Union({{GB}},{M})", ["GB", "AE", "DE"]),
    ("{{GB}}+{M}", ["GB", "AE", "DE"]),
    ("{{DE},{C}.Members}", ["DE", "AE", "GB"]),
    ("{{DE},NonEmpty({M},[Measures].[base_amount])}", ["DE", "AE", "GB"]),
    ("{{GB},Distinct({M})}", ["GB", "AE", "DE"]),
    ("Hierarchize({{DE},{M}})", ["AE", "DE", "GB"]),
    ("Head({{DE},{M}},2)", ["DE", "AE"]),
    ("Filter({{DE},{M}},[Measures].[base_amount]>1500)", ["DE", "GB"]),
])
async def test_a_listed_member_beside_its_whole_field_keeps_the_others(monkeypatch, sets, expected):
    """Bug-19659: the listed member was a filter of the whole axis."""
    for mark, text in (("{M}", f"{_COUNTRY}.[country_code].Members"), ("{C}", _COUNTRY),
                       ("{DE}", f"{_COUNTRY}.&[DE]"), ("{GB}", f"{_COUNTRY}.&[GB]")):
        sets = sets.replace(mark, text)
    assert await _joined_answer(monkeypatch, sets) == [((c,), _channel_sum((c,))) for c in expected]


@pytest.mark.asyncio
@pytest.mark.parametrize("sets, expected", [
    (f"{{{_GEO}.[Country].&[DE],{_GEO}.[Country].Members}}", ["DE", "AE", "GB"]),
    (f"{{{_GB_CITY},{_GEO}.[City].Members}}", ["Springfield", "Dubai", "Berlin", "Springfield", "London"]),
    (f"{{{_GEO}.[Country].&[DE],{_GEO}.[Country].&[DE].Children}}", ["DE", "Berlin", "Springfield"]),
])
async def test_a_listed_member_beside_a_hierarchy_level_keeps_the_others(monkeypatch, sets, expected):
    """Bug-19659"""
    assert [caption for (caption,), _value in await _joined_answer(monkeypatch, sets)] == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("sets, expected, queries", [
    ("{{M},{B}}", ["AE", "DE", "GB", "Both"], 0), ("{{DE},{M},{B}}", ["DE", "AE", "GB", "Both"], 1),
])
async def test_a_calculated_member_beside_its_whole_field_needs_no_member_list(monkeypatch, sets, expected, queries):
    """Bug-19659: only a member of the data is a filter, so only that one needs the members of the field."""
    from src.dax import mdx_value_filter_sets

    read = []
    evaluated = mdx_value_filter_sets._context_statement
    monkeypatch.setattr(
        mdx_value_filter_sets, "_context_statement",
        lambda *args, **kwargs: read.append(args) or evaluated(*args, **kwargs),
    )
    for mark, text in (("{M}", f"{_COUNTRY}.[country_code].Members"), ("{B}", f"{_COUNTRY}.[Both]"),
                       ("{DE}", f"{_COUNTRY}.&[DE]")):
        sets = sets.replace(mark, text)
    data, router = await _written_answer(
        monkeypatch, f"WITH MEMBER {_COUNTRY}.[Both] AS Aggregate({{{_COUNTRY}.&[DE],{_COUNTRY}.&[GB]}}) "
        f"SELECT {sets} ON 0 FROM [modely] WHERE ([Measures].[base_amount])",
    )
    assert data.fault is None, (data.fault, router.sql)
    assert (data.captions("Axis0"), len(read)) == ([(name,) for name in expected], queries)


@pytest.mark.asyncio
async def test_a_listed_member_beside_its_whole_field_in_the_slicer(monkeypatch):
    """Bug-19659: the total was that of the listed member."""
    data, router = await _written_answer(
        monkeypatch, "SELECT {[Measures].[base_amount]} ON 0 FROM [modely] "
        f"WHERE ({{{_COUNTRY}.&[DE],{_COUNTRY}.[country_code].Members}})",
    )
    assert data.fault is None, (data.fault, router.sql)
    assert float(data.grid()[0][0]) == sum(_channel_sum((c,)) for c in ("AE", "DE", "GB"))


_CITY_LIST = [("GB", "Springfield"), ("DE", "Springfield"), ("AE", "Dubai")]


@pytest.mark.asyncio
@pytest.mark.parametrize("sets", [
    "Hierarchize({L})", "Distinct({L})", "AddCalculatedMembers({L})", "Order({L},[Measures].[base_amount],BDESC)",
    "Filter({L},[Measures].[base_amount]>0)", "NonEmpty({L})", "Union({A},{B})", "Union({A},{B},ALL)", "{P}",
    "Hierarchize(Distinct(Union({A},{B})))",
])
@pytest.mark.parametrize("form", ["{S}", "CrossJoin({S},{C})", "{S}*{C}"])
async def test_same_named_members_stay_apart_inside_a_set_function(monkeypatch, sets, form):
    """Bug-19656: the parent level was not read, so two cities of one name were added together."""
    if form != "{S}" and sets.startswith("Filter"):
        form = "CrossJoin({S},{C})"
    names = [f"{_GEO}.[City].&[{country}]&[{city}]" for country, city in _CITY_LIST]
    for mark, text in (("{L}", "{" + ",".join(names) + "}"), ("{A}", "{" + names[0] + "}"),
                       ("{B}", "{" + ",".join(names[1:]) + "}"),
                       ("{P}", "{" + "+".join("{" + name + "}" for name in names) + "}")):
        sets = sets.replace(mark, text)
    statement = form.replace("{S}", sets).replace("{C}", _WEB_FIRST)
    data, router = await _written_answer(
        monkeypatch, f"SELECT NON EMPTY {statement} ON 0 FROM [modely] WHERE ([Measures].[base_amount])",
    )
    assert data.fault is None, (data.fault, router.sql)
    channels = [None] if form == "{S}" else ["Web", "Store", "API"]
    assert sorted(zip(data.captions("Axis0"), map(float, data.grid()[0]), strict=True)) == sorted(
        ((city,) if channel is None else (city, channel), float(value))
        for country, city in _CITY_LIST for channel in channels
        if (value := sum(row["base_amount"] for row in _CHANNEL_FACTS
                         if (row["country_code"], row["city_name"]) == (country, city)
                         and channel in (None, row["channel_name"])))
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("sets, expected", [
    ("{L}", ["London", "Berlin", "Dubai"]),
    ("CrossJoin({L},{[Dimensions].[channel_name].&[Web]})", ["London", "Berlin", "Dubai"]),
    ("Head(CrossJoin({L},{[Dimensions].[channel_name].&[Web]}),1)", ["London"]),
    ("Tail(CrossJoin({L},{[Dimensions].[channel_name].&[Web]}),1)", ["Dubai"]),
    ("{CrossJoin({L},{[Dimensions].[channel_name].&[Web]}).Item(0)}", ["London"]),
    ("{CrossJoin({L},{[Dimensions].[channel_name].&[Web]}).Item(1)}", ["Berlin"]),
])
async def test_a_key_written_without_its_parent_keeps_its_place(monkeypatch, sets, expected):
    """Bug-19653: such a key was not found among the members, so the source order decided."""
    listed = "{" + ",".join(f"{_GEO}.[City].&[{city}]" for city in ("London", "Berlin", "Dubai")) + "}"
    data, router = await _written_answer(
        monkeypatch,
        f"SELECT NON EMPTY {sets.replace('{L}', listed)} ON 0 FROM [modely] WHERE ([Measures].[base_amount])",
    )
    assert data.fault is None, (data.fault, router.sql)
    assert [position[0] for position in data.captions("Axis0")] == expected
    assert [float(value) for value in data.grid()[0]] == [
        float(sum(row["base_amount"] for row in _CHANNEL_FACTS
                  if row["city_name"] == city and ("Web" not in sets or row["channel_name"] == "Web")))
        for city in expected
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("sets", [
    f"CrossJoin({{{_COUNTRY}.&[DE],{_COUNTRY}.&[AE]}},{_WEB_FIRST})",
    f"{{({_COUNTRY}.&[DE],{_CHANNEL}.&[Web]),({_COUNTRY}.&[AE],{_CHANNEL}.&[Store])}}",
], ids=["crossed", "tuples"])
async def test_excel_finds_the_second_member_of_a_written_set(monkeypatch, sets):
    """Bug-19653: CUBERANKEDMEMBER takes the last position of this answer."""
    data, router = await _written_answer(
        monkeypatch, f"SELECT {{HEAD({sets},2)}} ON 0 FROM [modely] CELL PROPERTIES CELL_ORDINAL",
    )
    assert data.fault is None, (data.fault, router.sql)
    second = ("DE", "Store") if sets.startswith("CrossJoin") else ("AE", "Store")
    assert data.captions("Axis0") == [("DE", "Web"), second]


_TWO_CROSSED_SETS = (
    f"Union(CrossJoin({{{_COUNTRY}.&[GB]}},{{{_CHANNEL}.&[Web],{_CHANNEL}.&[API]}}),"
    f"CrossJoin({{{_COUNTRY}.&[AE]}},{{{_CHANNEL}.&[Web],{_CHANNEL}.&[Store]}}))"
)
_MEMBER_THEN_LEVEL = f"{{{_COUNTRY}.&[GB],{_COUNTRY}.[country_code].Members}}"


@pytest.mark.asyncio
@pytest.mark.parametrize("cut, position", [("Head({S},1)", 0), ("Tail({S},1)", -1), ("Subset({S},1,1)", 1)])
@pytest.mark.parametrize("joined, members", [
    (_TWO_CROSSED_SETS, [("GB", "Web"), ("GB", "API"), ("AE", "Web"), ("AE", "Store")]),
    (_MEMBER_THEN_LEVEL, [("GB",), ("AE",), ("DE",), ("GB",)]),
], ids=["two-crossed-sets", "member-then-level"])
async def test_a_position_in_joined_sets_is_the_written_one(monkeypatch, cut, position, joined, members):
    """Bug-19653, Bug-19659: these joined sets are written out as one list, so a position is known."""
    data, router = await _written_answer(
        monkeypatch,
        f"SELECT {{{cut.replace('{S}', joined)}}} ON 0 FROM [modely] WHERE ([Measures].[base_amount])",
    )
    assert data.fault is None, (data.fault, router.sql)
    assert data.captions("Axis0") == [members[position]]


@pytest.mark.asyncio
@pytest.mark.parametrize("cut", ["Head({S},1)", "Tail({S},1)", "Subset({S},0,1)", "{S}.Item(0)"])
@pytest.mark.parametrize("joined", [
    f"CrossJoin({{({_COUNTRY}.&[GB],{_CHANNEL}.&[Web]),({_COUNTRY}.&[AE],{_CHANNEL}.&[Web])}},{{{_YEARS}.[Year].&[2026],{_YEARS}.[Year].&[2025]}})",
], ids=["tuples-crossed"])
async def test_a_position_in_joined_sets_is_refused(monkeypatch, cut, joined):
    """Bug-19653: the order of such a set is not kept, so a position would be another member."""
    data, _router = await _written_answer(
        monkeypatch,
        f"SELECT {{{cut.replace('{S}', joined)}}} ON 0 FROM [modely] WHERE ([Measures].[base_amount])",
    )
    assert "joins several sets" in (data.fault or "")


_DRILLED_CHANNEL = "DrilldownLevel({[Dimensions].[channel_name].[All]})"


@pytest.mark.asyncio
@pytest.mark.parametrize("nothing", [
    "{}", "{{}}", f"Head({_COUNTRY}.[country_code].Members, 0)",
    f"TopCount({_COUNTRY}.[country_code].Members, 0, [Measures].[base_amount])",
    f"Filter({_COUNTRY}.[country_code].Members, [Measures].[base_amount] > 50000)",
], ids=["written", "nested", "head", "top", "filter"])
@pytest.mark.parametrize("axis", [
    "NOTHING", "CrossJoin([Dimensions].[channel_name].[channel_name].Members,NOTHING)",
    f"CrossJoin({_DRILLED_CHANNEL},NOTHING)", f"CrossJoin(NOTHING,{_DRILLED_CHANNEL})",
], ids=["alone", "field", "drilled", "list-first"])
async def test_a_list_that_selects_nothing_empties_its_axis(monkeypatch, nothing, axis):
    """Bug-19638: the other field was shown alone, with its full numbers."""
    data, router = await _answer(
        monkeypatch,
        f"SELECT {{[Measures].[base_amount]}} ON 0, NON EMPTY {axis.replace('NOTHING', nothing)} ON 1 FROM [modely]",
    )
    assert data.fault is None, (data.fault, router.sql)
    assert data.captions("Axis1") == []
    assert data.grid() == []


@pytest.mark.asyncio
@pytest.mark.parametrize("nothing", ["{}", f"Filter({_COUNTRY}.[country_code].Members, [Measures].[base_amount] > 50000)"], ids=["written", "filter"])
async def test_an_empty_list_crossed_in_the_slicer_is_not_dropped(monkeypatch, nothing):
    """Bug-19638: the slicer kept the other member and gave its numbers."""
    data, router = await _answer(
        monkeypatch,
        "SELECT {[Measures].[base_amount]} ON 0 FROM [modely] "
        f"WHERE (CrossJoin({nothing},{{{_GEO}.[Country].&[DE]}}))",
    )
    assert "is empty for this user" in (data.fault or ""), (data.grid(), router.sql)


_CHILDREN_FILTERS = ["(SELECT FILTER ON 0 FROM [modely])", "[modely] WHERE (FILTER)"]


@pytest.mark.asyncio
@pytest.mark.parametrize("source", _CHILDREN_FILTERS, ids=["subselect", "slicer"])
@pytest.mark.parametrize("children, countries", [
    (f"{_GEO}.[DE].Children", ["DE"]),
    (f"{_GEO}.[Country].&[DE].Children", ["DE"]),
    (f"{_GEO}.[DE].Children, {_GEO}.[GB].Children", ["DE", "GB"]),
    (f"{_GEO}.[DE].Children, {_GEO}.[Channel].&[GB]&[London]&[Web].Children", ["DE"]),
    (f"{_COUNTRY}.[DE].Children", []),
    (f"{_COUNTRY}.[DE].Children, {_COUNTRY}.[GB]", ["GB"]),
], ids=["caption", "key", "two-parents", "with-lowest", "plain-field", "plain-field-and-member"])
async def test_the_children_of_a_member_restrict_the_numbers(monkeypatch, source, children, countries):
    """Bug-19641: a subselect gave the full numbers, a slicer failed."""
    data, router = await _answer(
        monkeypatch,
        "SELECT {[Measures].[base_amount]} ON 0 FROM " + source.replace("FILTER", f"{{{children}}}"),
    )
    assert data.fault is None, (data.fault, router.sql)
    expected = sum(_total(country_code=country) for country in countries)
    assert [float(cell) if cell is not None else None for row in data.grid() for cell in row] == [expected or None]


@pytest.mark.asyncio
@pytest.mark.parametrize("source", _CHILDREN_FILTERS, ids=["subselect", "slicer"])
@pytest.mark.parametrize("related", [
    f"{_GEO}.[DE].FirstChild", f"{_GEO}.[Country].Children", f"{_GEO}.CurrentMember.Children",
    f"{{{_GEO}.[City].Members}}-{{{_GEO}.[DE].Children}}", "[Unknown].[DE].Children",
], ids=["first-child", "level", "current-member", "left-out", "unknown-field"])
async def test_related_members_that_cannot_be_read_are_refused(monkeypatch, source, related):
    data, router = await _answer(
        monkeypatch, "SELECT {[Measures].[base_amount]} ON 0 FROM " + source.replace("FILTER", related),
    )
    assert "could not be determined" in (data.fault or ""), (data.grid(), router.sql)


@pytest.mark.asyncio
@pytest.mark.parametrize("listed, expected", [
    (f"{{{_GEO}.[DE]}}", {"DE": _total(country_code="DE")}),
    (f"{{{_GEO}.[DE].Children}}", {
        city: _total(country_code="DE", city_name=city) for city in ("Berlin", "Springfield")}),
    (f"{{{_GEO}.[Country].[DE].Children}}", {
        city: _total(country_code="DE", city_name=city) for city in ("Berlin", "Springfield")}),
    (f"{{{_GEO}.[All], {_GEO}.[DE]}}", {"All Geography Channel": _total(), "DE": _total(country_code="DE")}),
    (f"Head({{{_GEO}.[GB], {_GEO}.[DE]}}, 1)", {"GB": _total(country_code="GB")}),
], ids=["member", "children", "children-with-level", "with-total", "head"])
async def test_a_hierarchy_member_written_by_caption_is_found_on_an_axis(monkeypatch, listed, expected):
    """Bug-19649: the member gave no rows, its children the full numbers."""
    data, router = await _answer(
        monkeypatch, f"SELECT {{[Measures].[base_amount]}} ON 0, {listed} ON 1 FROM [modely]",
    )
    assert data.fault is None, (data.fault, router.sql)
    assert dict(zip((row[0] for row in data.captions("Axis1")),
                    (float(row[0]) for row in data.grid()), strict=True)) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("listed, message", [
    (f"{_GEO}.[Nope]", "could not be resolved"),
    (f"{_GEO}.[Nope].Children", "could not be resolved"),
    (f"{_GEO}.[Springfield].Children", "could not be resolved"),
    (f"{_GEO}.[City].[Springfield]", "is ambiguous"),
    (f"{_GEO}.[DE].FirstChild", "is not supported"),
    (f"{_GEO}.[Country].&[DE].Parent", "is not supported"),
], ids=["unknown", "unknown-children", "lower-level", "two-parents", "first-child", "parent"])
async def test_an_axis_member_that_is_not_one_known_member_is_refused(monkeypatch, listed, message):
    data, router = await _answer(
        monkeypatch, f"SELECT {{[Measures].[base_amount]}} ON 0, {{{listed}}} ON 1 FROM [modely]",
    )
    assert message in (data.fault or ""), (data.captions("Axis1"), data.grid(), router.sql)


@pytest.mark.asyncio
async def test_a_share_is_not_calculated_for_a_slicer_of_children(monkeypatch):
    """The calculation would take the parent as its current member."""
    data, router = await _answer(
        monkeypatch,
        f"WITH MEMBER [Measures].[S] AS '[Measures].[base_amount]/([Measures].[base_amount],{_GEO}.CurrentMember.Parent)' "
        f"SELECT {{[Measures].[S]}} ON 0 FROM [modely] WHERE ({_GEO}.[DE].Children)",
    )
    assert "could not be determined" in (data.fault or ""), (data.grid(), router.sql)


@pytest.mark.asyncio
async def test_a_slicer_that_adds_an_empty_list_keeps_the_other_members(monkeypatch):
    data, router = await _answer(
        monkeypatch, f"SELECT {{[Measures].[base_amount]}} ON 0 FROM [modely] WHERE ({{}}+{{{_COUNTRY}.[DE]}})",
    )
    assert data.fault is None, (data.fault, router.sql)
    assert float(data.grid()[0][0]) == _total(country_code="DE")


_GEO_SHORT = "[Geography Channel]"
_SHORT_NAME_TOTALS = [[str(_total(country_code=country))] for country in ("AE", "DE", "GB")]


@pytest.mark.asyncio
@pytest.mark.parametrize("full, short, rows, captions, cells", [
    (_GEO, _GEO_SHORT, "{H}.[Country].Members", ["AE", "DE", "GB"], _SHORT_NAME_TOTALS),
    (_GEO, "[geography channel]", "{H}.[All].Children", ["AE", "DE", "GB"], _SHORT_NAME_TOTALS),
    (_GEO, _GEO_SHORT, "{{H}.[Country].[DE]}", ["DE"], [_SHORT_NAME_TOTALS[1]]),
    (_GEO, _GEO_SHORT, "{{H}.[DE]}", ["DE"], [_SHORT_NAME_TOTALS[1]]),
    (_GEO, _GEO_SHORT, "Head({H}.[Country].Members, 1)", ["AE"], [_SHORT_NAME_TOTALS[0]]),
    (_GEO, _GEO_SHORT, 'StrToSet("{H}.[Country].Members")', ["AE", "DE", "GB"], _SHORT_NAME_TOTALS),
    # This form is refused under the full name; the short name is not answered with the total.
    (_GEO, _GEO_SHORT, "{{H}.Levels(1).Members}", None, None),
    (_COUNTRY, "[country_code]", "{H}.Members", ["AE", "DE", "GB"], _SHORT_NAME_TOTALS),
    (_COUNTRY, "[country_code]", "{{H}.[DE]}", ["DE"], [_SHORT_NAME_TOTALS[1]]),
    (_COUNTRY, "[country_code]", "{{H}.[All]}", ["All country_code"], [[str(_total())]]),
])
async def test_a_hierarchy_named_without_its_dimension_answers_as_its_full_name(
    monkeypatch, full, short, rows, captions, cells,
):
    """Bug-19675: an empty axis or the overall total came back without a message."""
    answers = []
    for name in (full, short):
        data, _ = await _answer(
            monkeypatch,
            f"SELECT {{[Measures].[base_amount]}} ON 0, NON EMPTY {rows.replace('{H}', name)} ON 1 FROM [modely]",
        )
        answers.append(data)
    if captions is None:
        assert answers[0].fault and answers[1].fault == answers[0].fault
        return
    for data in answers:
        assert data.fault is None, data.fault
        assert data.captions("Axis1") == [(caption,) for caption in captions]
        assert data.grid() == cells
    assert answers[0].axes == answers[1].axes


@pytest.mark.asyncio
@pytest.mark.parametrize("statement, expected", [
    ("SELECT {[Measures].[base_amount]} ON 0 FROM [modely] WHERE ([Geography Channel].[Country].&[DE])",
     _total(country_code="DE")),
    ("SELECT {[Measures].[base_amount]} ON 0 FROM (SELECT {[Geography Channel].[Country].&[DE]} ON 0 FROM [modely])",
     _total(country_code="DE")),
    ("WITH MEMBER [Measures].[Share] AS '[Measures].[base_amount] / "
     "([Measures].[base_amount], [Geography Channel].[All])' "
     "SELECT {[Measures].[Share]} ON 0, [Geography Channel].[Country].Members ON 1 FROM [modely]",
     [_total(country_code=country) / _total() for country in ("AE", "DE", "GB")]),
    ("WITH SET [S] AS {[Geography Channel].[Country].&[DE]} "
     "SELECT {[Measures].[base_amount]} ON 0, [S] ON 1 FROM [modely]", _total(country_code="DE")),
])
async def test_a_short_hierarchy_name_is_read_in_every_part_of_a_statement(monkeypatch, statement, expected):
    """Bug-19675."""
    data, _ = await _answer(monkeypatch, statement)
    assert data.fault is None, data.fault
    assert [float(value) for row in data.grid() for value in row] == pytest.approx(
        expected if isinstance(expected, list) else [expected])


@pytest.mark.asyncio
@pytest.mark.parametrize("name, caption", [
    (_GEO_SHORT, "All Geography Channel"), (_GEO, "All Geography Channel"),
    ("[country_code]", "All country_code"), (_COUNTRY, "All country_code"),
])
@pytest.mark.parametrize("rows, countries", [
    ("{{H}}", []),
    ("{H}", []),
    ("Hierarchize({{H}})", []),
    ("{{H}, {H}.[DE]}", ["DE"]),
    ("DrilldownLevel({{H}})", ["AE", "DE", "GB"]),
])
@pytest.mark.parametrize("written", ["axis", "WITH SET [S] AS {rows}", "WITH SET [S] AS '{rows}'", "saved"])
async def test_a_hierarchy_name_alone_is_its_all_member(monkeypatch, name, caption, rows, countries, written):
    """Bug-19675, Bug-19686: a hierarchy where a member is expected is its
    default member, on an axis and in the expression of a named set."""
    from src.dax import xmla_server

    rows = rows.replace("{H}", name)

    async def saved_sets(*_args, **_kwargs):
        return [{"id": "s1", "name": "S", "dimension": "country_code", "expression": rows}]

    install_modely(monkeypatch, FactRouter(_FACTS))
    if written == "saved":
        monkeypatch.setattr(xmla_server, "get_model_named_sets", saved_sets)
    declared = written.replace("{rows}", rows) if written.startswith("WITH") else ""
    data = parse_dataset(await execute(
        f"{declared} SELECT {{[Measures].[base_amount]}} ON 0, "
        f"{rows if written == 'axis' else '[S]'} ON 1 FROM [modely]",
    ))
    assert data.fault is None, data.fault
    assert data.captions("Axis1") == [(caption,), *((country,) for country in countries)]
    assert data.grid() == [[str(_total())], *([str(_total(country_code=country))] for country in countries)]


@pytest.mark.asyncio
@pytest.mark.parametrize("name, level", [(_GEO, "Country"), (_COUNTRY, "country_code")])
@pytest.mark.parametrize("listed", ["{{H}.[All]}", "{{H}}", "{{H}.[All], {H}.[DE]}"])
@pytest.mark.parametrize("rows, place", [
    ("Distinct({S})", "inside Distinct()"),
    ("AddCalculatedMembers({S})", "inside AddCalculatedMembers()"),
    ('StrToSet("{S}")', "inside StrToSet()"),
    ("NonEmpty({S}, {[Measures].[base_amount]})", "inside NonEmpty()"),
    ("IIF(1 = 1, {S}, {{H}.[AE]})", "inside IIF()"),
    ("Generate({{H}.[AE]}, {S})", "inside Generate()"),
    ("Union({S}, {{H}.[AE]})", "inside Union()"),
    ("Head(Distinct({S}), 5)", "inside Distinct()"),
    ("{S} + {{H}.[AE]}", "in sets joined with +"),
    ("{{S}, {{H}.[AE]}}", "in a list with another set in braces"),
    ("{{H}.[All], Distinct({{H}.[AE]})}", "in a list with Distinct()"),
    ("{{H}.[All], {H}.[All].Children}", "in a list with .Children"),
    # Bug-19690: the total of the drilled set had the value of DE.
    ("{DrilldownLevel({{H}.[All]}), {{H}.[DE]}}", "inside DrilldownLevel() in a list with chosen members"),
    ("Union(DrilldownLevel({{H}.[All]}), {{H}.[DE]})", "inside DrilldownLevel() in a list with chosen members"),
])
async def test_a_total_listed_in_a_set_function_is_refused(monkeypatch, name, level, listed, rows, place):
    """Bug-19687: the total had one member's name, or was missing."""
    data, _ = await _answer(
        monkeypatch,
        "SELECT {[Measures].[base_amount]} ON 0, "
        f"{rows.replace('{S}', listed).replace('{H}', name)} ON 1 FROM [modely]",
    )
    members = f"{name}.[{level}].Members"
    assert data.fault == (
        f"{name}.[All] is a total and cannot be used {place}. List the total next to the members in "
        f"one plain set, without a function, for example {{{name}.[All], {members}}}, or use {members} "
        "for the members only."
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("name, level, caption", [
    (_GEO, "Country", "All Geography Channel"), (_COUNTRY, "country_code", "All country_code"),
])
@pytest.mark.parametrize("rows, countries", [
    # The list the message of a refusal advises, alone and in the same function.
    ("{{H}.[All], {L}.Members}", ["AE", "DE", "GB"]),
    ("Distinct({{H}.[All], {L}.Members})", ["AE", "DE", "GB"]),
    ("Order({{H}.[All]}, [Measures].[base_amount], BDESC)", []),
    ("DrilldownLevel({{{H}.[All]}},,,INCLUDE_CALC_MEMBERS)", ["AE", "DE", "GB"]),
    ("AddCalculatedMembers(Hierarchize(DrilldownLevel({{H}.[All]})))", ["AE", "DE", "GB"]),
    ("{{H}.[All], DrilldownLevel({{H}.[All]})}", ["AE", "DE", "GB"]),
    ("{DrilldownLevel({{H}.[All]}), {L}.Members}", ["AE", "DE", "GB"]),
    # The function would have to place or drill the total among other members.
    ("Hierarchize({{H}.[All]}, POST)", None),
    ("Hierarchize({{H}.[All], {H}.[DE]}, POST)", None),
    ("DrilldownLevel({{H}.[All], {H}.[DE]})", None),
    ("DrilldownMember({{{H}.[All]}}, {{H}.[All]},,,INCLUDE_CALC_MEMBERS)", None),
    ("ToggleDrillState({{H}.[All]}, {{H}.[All]})", None),
    ("DrillupLevel({{H}.[All]})", None),
    ("DrillupMember(DrilldownLevel({{H}.[All]}), {{H}.[DE]})", None),
])
async def test_a_total_in_an_ordering_or_drill_function_is_answered_or_refused(
    monkeypatch, name, level, caption, rows, countries,
):
    """Bug-19687."""
    data, _ = await _answer(
        monkeypatch,
        "SELECT {[Measures].[base_amount]} ON 0, "
        f"{rows.replace('{H}', name).replace('{L}', f'{name}.[{level}]')} ON 1 FROM [modely]",
    )
    if countries is None:
        assert data.fault and f"is a total and cannot be used inside {rows.partition('(')[0]}()" in data.fault
        return
    assert data.fault is None, data.fault
    assert data.captions("Axis1") == [(caption,), *((country,) for country in countries)]
    assert data.grid() == [[str(_total())], *([str(_total(country_code=country))] for country in countries)]


@pytest.mark.asyncio
@pytest.mark.parametrize("rows, refused", [
    # A single-level field has nothing below DE, and the total was missing.
    (f"DrilldownMember(DrilldownLevel({{{_COUNTRY}.[All]}}), {{{_COUNTRY}.[DE]}})", "inside DrilldownMember()"),
    (f"NonEmpty({{{_GEO}.[Country].Members}}, {{({_GEO}.[All], [Measures].[base_amount])}})", None),
    (f"NonEmpty({{{_COUNTRY}.[country_code].Members}}, {{({_COUNTRY}.[All], [Measures].[base_amount])}})", None),
    (f"NonEmpty({{{_GEO}.[Country].Members}}, {{[Measures].[base_amount]}})", None),
])
async def test_a_total_that_a_function_reads_as_a_field_is_refused(monkeypatch, rows, refused):
    """Bug-19690."""
    data, _ = await _answer(monkeypatch, f"SELECT {{[Measures].[base_amount]}} ON 0, {rows} ON 1 FROM [modely]")
    if refused:
        assert data.fault and f"is a total and cannot be used {refused}. " in data.fault
        return
    assert data.fault is None, data.fault
    assert data.captions("Axis1") == [("AE",), ("DE",), ("GB",)]
    assert data.grid() == [[str(_total(country_code=country))] for country in ("AE", "DE", "GB")]


_TWO_FIELDS = (f"CrossJoin({{{_COUNTRY}.[All],{_COUNTRY}.[country_code].Members}}, "
               "{([Dimensions].[city_name].[All])})")
_LEVEL = f"{_COUNTRY}.[country_code]"


@pytest.mark.asyncio
@pytest.mark.parametrize("targets, expanded", [
    (f"{{-{{{_COUNTRY}.[DE]}}}}", ["AE", "GB"]), (f"{{{_COUNTRY}.[DE]}}", ["DE"]),
], ids=["all-except-one", "one"])
async def test_expanding_an_outer_field_as_excel_sends_it_keeps_every_total(monkeypatch, targets, expanded):
    """Bug-19691: statements recorded from Excel."""
    data, router = await _answer(
        monkeypatch,
        f"SELECT {{[Measures].[base_amount]}} ON 0, NON EMPTY Hierarchize(DrilldownMember({_TWO_FIELDS}, "
        f"{targets}, [Dimensions].[city_name])) ON 1 FROM [modely]",
    )
    assert data.fault is None, (data.fault, router.sql)
    expected = [(("All country_code", "All city_name"), _total())]
    for country in ("AE", "DE", "GB"):
        expected.append(((country, "All city_name"), _total(country_code=country)))
        expected.extend(
            ((country, city), _total(country_code=country, city_name=city))
            for owner, city in _CITIES if owner == country and country in expanded
        )
    assert [(row, float(cell)) for row, (cell,) in zip(data.captions("Axis1"), data.grid(), strict=True)] == expected


_CITY_FIELD = "[Dimensions].[city_name]"
_DE, _BERLIN = f"{_GEO}.[Country].&[DE]", f"{_GEO}.[City].&[DE]&[Berlin]"
_WITH_TOTAL = f"{{{{DrilldownLevel({{{_GEO}.[All]}})}}}}"
_NAME_MEMBERS = "Name the members to expand in its second set"
_WHOLE_LEVEL = "Its first set must be a whole level"
_SECOND_SET = "The second set must name members of a field of the first set"


@pytest.mark.asyncio
@pytest.mark.parametrize("rows, message", [
    *[(f"DrilldownMember({_TWO_FIELDS}, {targets}, {_CITY_FIELD})", _NAME_MEMBERS) for targets in (
        f"{{{_LEVEL}.AllMembers}}", f"{{{_COUNTRY}.[All]}}", "{}", "{-{}}",
        f"{{-{{{_LEVEL}.Members}}}}", f"{{{_LEVEL}.Members}}-{{{_COUNTRY}.[DE]}}", f"-{{{_COUNTRY}.[DE]}}",
        f"{{-{{{_COUNTRY}.[DE]}}, {_COUNTRY}.[AE]}}", f"{{{_COUNTRY}.[All], {_COUNTRY}.[DE]}}",
        f"{{{_COUNTRY}.[All].Children}}",
    )],
    (f"DrilldownMember({_TWO_FIELDS}, {{{_CITY_FIELD}.[Berlin]}}, {_CITY_FIELD})", _SECOND_SET),
    (f"DrilldownMember(CrossJoin({{{_LEVEL}.Members}}, {{{_CITY_FIELD}.[city_name].Members}}), {{{_COUNTRY}.[DE]}}, "
     f"{_CITY_FIELD})", "The first set must hold this field as its total"),
    (f"DrilldownMember(CrossJoin({{{_COUNTRY}.[All], {_COUNTRY}.[DE]}}, {{{_CITY_FIELD}.[All]}}), {{{_COUNTRY}.[DE]}}, "
     f"{_CITY_FIELD})", "lists a total beside chosen members"),
    *[(f"DrilldownMember({first}, {targets})", _NAME_MEMBERS) for first, targets in (
        (_WITH_TOTAL, f"{_GEO}.[Country].Members"), (_WITH_TOTAL, f"{{{_GEO}.[All]}}"),
        (f"{{{_GEO}.[Country].Members}}", f"{_GEO}.[Country].Members"),
        (f"{{{_GEO}.[Country].Members}}", f"{{{_GEO}.[All]}}"),
    )],
    (f"DrilldownMember({{{_GEO}.[Country].Members}}, {{{_COUNTRY}.[DE]}})", _SECOND_SET),
    (f"DrilldownMember({_WITH_TOTAL}, {{{_DE}}}, {_GEO})", _SECOND_SET),
    (f"DrilldownMember({{{_DE}}}, {{{_DE}}})", _WHOLE_LEVEL),
    (f"DrilldownMember(DrilldownMember({{{_DE}}}, {{{_DE}}}), {{{_BERLIN}}})", _WHOLE_LEVEL),
    (f"DrilldownMember({_WITH_TOTAL}, {{{_DE}}}, RECURSIVE)", _WHOLE_LEVEL),
    # Bug-19704.
    (f"DrilldownMember({{{_LEVEL}.Members}}, {{{_COUNTRY}.[DE]}}, {_CITY_FIELD})", "The first set must hold this field as its total"),
    (f"DrilldownMember(DrilldownMember({_TWO_FIELDS}, {{{_COUNTRY}.[DE]}}, {_CITY_FIELD}), {{{_COUNTRY}.[AE]}}, {_CITY_FIELD})",
     "twice in this set"),
    # AE stands above the cities that the inner call added.
    (f"DrilldownMember({_ONE_EXPANDED}, {{{_GEO}.[Country].&[AE]}})", _WHOLE_LEVEL),
])
async def test_an_expansion_that_would_lose_totals_or_members_is_refused(monkeypatch, rows, message):
    """Bug-19691, Bug-19697."""
    data, router = await _answer(monkeypatch, f"SELECT {{[Measures].[base_amount]}} ON 0, {rows} ON 1 FROM [modely]")
    assert "DrilldownMember() " in (data.fault or "") and message in data.fault, (data.fault, data.captions("Axis1"))
    assert router.sql == []


@pytest.mark.asyncio
@pytest.mark.parametrize("rows, message", [
    (f"DrilldownLevel({{{_DE}}})", f"DrilldownLevel() cannot expand chosen members of {_GEO}. List each member and the "
                                   f"members below it instead, as {{{_DE}, {_DE}.Children}}."),
    (f"DrilldownLevel(Filter({{{_GEO}.[Country].Members}}, [Measures].[base_amount] > 500))",
     "as {<member>, <member>.Children}."),
    *[(f"{name}({{{_GEO}.[Country].Members}}, {{{_DE}}})", f"{name}() is not supported. List the members to show")
      for name in ("DrillupMember", "ToggleDrillState")],
    (f"DrillupLevel({{{_GEO}.[City].Members}})", "DrillupLevel() is not supported."),
    (f"NonEmpty({{{_LEVEL}.Members}}, {{({_CITY_FIELD}.&[Nope], [Measures].[base_amount])}})",
     "The member key 'Nope' could not be resolved. Check that a member with this key exists"),
    (f"NonEmpty({{{_LEVEL}.Members}}, {{{_CITY_FIELD}.[Nope]}})", "The member 'Nope' could not be resolved."),
])
async def test_a_set_that_would_answer_other_rows_says_what_to_write(monkeypatch, rows, message):
    """Bug-19704."""
    data, _ = await _answer(monkeypatch, f"SELECT {{[Measures].[base_amount]}} ON 0, {rows} ON 1 FROM [modely]")
    assert message in (data.fault or ""), (data.fault, data.captions("Axis1"))


@pytest.mark.asyncio
@pytest.mark.parametrize("rows, names", [
    (f"{{{_DE}, {_DE}.Children}}", ["DE", "Berlin", "Springfield"]),
    (f"DrilldownLevel({{{_COUNTRY}.[DE]}})", ["DE"]),
    (f"DrilldownLevel({{{_GEO}.[Channel].&[DE]&[Berlin]&[Web]}})", ["Web"]),
], ids=["advised-list", "field", "lowest-level"])
async def test_members_with_nothing_below_them_and_the_advised_list_are_answered(monkeypatch, rows, names):
    """Bug-19704."""
    data, _ = await _answer(monkeypatch, f"SELECT {{[Measures].[base_amount]}} ON 0, {rows} ON 1 FROM [modely]")
    assert data.fault is None, data.fault
    assert data.captions("Axis1") == [(name,) for name in names]


@pytest.mark.asyncio
@pytest.mark.parametrize("rows, total, cities", [
    (f"DrilldownMember({_WITH_TOTAL}, {{{_BERLIN}}})", True, False),
    (f"DrilldownMember({{{_GEO}.[Country].AllMembers}}, {{{_DE}}})", False, True),
    (f"DrilldownMember({_GEO}.[Country].Members, {{{_DE}}})", False, True),
], ids=["member-not-in-the-set", "all-members", "without-braces"])
async def test_expanding_members_of_a_whole_level_keeps_every_row(monkeypatch, rows, total, cities):
    """Bug-19697."""
    data, router = await _answer(monkeypatch, f"SELECT {{[Measures].[base_amount]}} ON 0, {rows} ON 1 FROM [modely]")
    assert data.fault is None, (data.fault, router.sql)
    expected = [("AE", _total(country_code="AE")), ("DE", _total(country_code="DE")), ("GB", _total(country_code="GB"))]
    if total:
        expected.insert(0, ("All Geography Channel", _total()))
    if cities:
        expected[2:2] = [(city, _total(country_code="DE", city_name=city)) for city in ("Berlin", "Springfield")]
    assert [(name, float(cell)) for (name,), (cell,) in zip(data.captions("Axis1"), data.grid(), strict=True)] == expected


@pytest.mark.asyncio
async def test_expanding_an_outer_field_without_its_total_adds_no_total(monkeypatch):
    """Bug-19697."""
    data, router = await _answer(
        monkeypatch,
        f"SELECT {{[Measures].[base_amount]}} ON 0, DrilldownMember(CrossJoin({{{_LEVEL}.Members}}, "
        f"{{({_CITY_FIELD}.[All])}}), {{{_COUNTRY}.[DE]}}, {_CITY_FIELD}) ON 1 FROM [modely]",
    )
    assert data.fault is None, (data.fault, router.sql)
    assert data.captions("Axis1") == [
        ("AE", "All city_name"), ("DE", "All city_name"), ("DE", "Berlin"), ("DE", "Dubai"), ("DE", "London"),
        ("DE", "Springfield"), ("GB", "All city_name"),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("outer, inner, member, rows", [
    ("[Time].[sale_year]", _COUNTRY, "2025", [("2025", "All country_code"), ("2025", "AE"), ("2025", "DE"),
                                             ("2025", "GB"), ("2026", "All country_code")]),
    (_COUNTRY, "[Time].[sale_year]", "DE", [("AE", "All sale_year"), ("DE", "All sale_year"), ("DE", "2025"),
                                            ("DE", "2026"), ("GB", "All sale_year")]),
], ids=["outer", "inner"])
async def test_expanding_beside_a_date_field_keeps_every_total(monkeypatch, outer, inner, member, rows):
    """Bug-19697: a date field is a field like any other."""
    from modely_excel_support import modely_dimensions

    facts = [{**row, "sale_year": row["business_date_year"]} for row in _FACTS]
    router = FactRouter(facts)
    install_modely(monkeypatch, router, dimensions=modely_dimensions() + [
        {"id": "sale_year", "name": "sale_year", "data_type": "integer", "is_time_dim": True, "time_grain": "year"},
    ])
    level = outer.partition(".")[2]
    data = parse_dataset(await execute(
        f"SELECT {{[Measures].[base_amount]}} ON 0, Hierarchize(DrilldownMember(CrossJoin({{{outer}.[All],"
        f"{outer}.{level}.Members}}, {{({inner}.[All])}}), {{{outer}.&[{member}]}}, {inner})) ON 1 FROM [modely]"
    ))
    assert data.fault is None, (data.fault, router.sql)
    assert data.captions("Axis1")[1:] == rows

    def of(key):
        return sum(row["base_amount"] for row in facts if all(
            name.startswith("All ") or name in (str(row["sale_year"]), row["country_code"]) for name in key
        ))

    assert [float(cell) for cell, in data.grid()] == [_total(), *map(of, rows)]


_ACCOUNT = "[Dimensions].[account_type]"
_ACCOUNT_FACTS = [
    {**row, "account_type": account, "channel_name": channel, "base_amount": row["base_amount"] + offset}
    for row in _FACTS
    for offset, (account, channel) in enumerate((("Current", "Web"), ("Savings", "Web"), ("Savings", "Store")))
]


@pytest.mark.asyncio
@pytest.mark.parametrize("outer, target, inner", [
    (f"{{DrilldownLevel({{{_GEO}.[All]}})}}", _DE, _ACCOUNT),
    (f"{{{_GEO}.[Country].Members}}", f"-{{{_DE}}}", _ACCOUNT),
    (f"{{{_ACCOUNT}.[All],{_ACCOUNT}.[account_type].Members}}", f"{_ACCOUNT}.[Current]", _GEO),
], ids=["hierarchy-outside", "all-but-one", "hierarchy-inside"])
async def test_expanding_one_member_beside_a_hierarchy_by_another_field_is_refused(monkeypatch, outer, target, inner):
    """Bug-19698: every member showed its detail and no total. Excel sends none of these."""
    install_modely(monkeypatch, FactRouter(_ACCOUNT_FACTS))
    data = parse_dataset(await execute(
        f"SELECT {{[Measures].[base_amount]}} ON 0, NON EMPTY Hierarchize(DrilldownMember("
        f"CrossJoin({outer}, {{({inner}.[All])}}), {{{target}}}, {inner})) ON 1 FROM [modely]"
    ))
    assert f"DrilldownMember() cannot expand by {inner.split('[')[-1][:-1]} in this set. Expand the field for every member" in (data.fault or ""), (
        data.fault, data.captions("Axis1"))


@pytest.mark.asyncio
async def test_a_hierarchy_opened_at_one_country_below_another_field(monkeypatch):
    """Bug-19698: the statement of a double-click in Excel keeps its answer."""
    router = FactRouter(_ACCOUNT_FACTS)
    install_modely(monkeypatch, router)
    data = parse_dataset(await execute(
        f"SELECT {{[Measures].[base_amount]}} ON 0, NON EMPTY CrossJoin(Hierarchize({{DrilldownLevel({{{_ACCOUNT}.[All]}})}}), "
        f"Hierarchize(DrilldownMember({{{{DrilldownLevel({{{_GEO}.[All]}})}}}}, {{{_DE}}}))) ON 1 FROM [modely]"
    ))
    assert data.fault is None, (data.fault, router.sql)
    expected = []
    for account in (None, "Current", "Savings"):
        rows = [row for row in _ACCOUNT_FACTS if account in (None, row["account_type"])]
        name = account or "All account_type"
        expected.append((name, "All Geography Channel", sum(row["base_amount"] for row in rows)))
        for country in sorted({row["country_code"] for row in rows}):
            below = [row for row in rows if row["country_code"] == country]
            expected.append((name, country, sum(row["base_amount"] for row in below)))
            expected += [(name, city, sum(row["base_amount"] for row in below if row["city_name"] == city))
                         for city in sorted({row["city_name"] for row in below}) if country == "DE"]
    assert [(*names, float(cell)) for names, (cell,) in zip(data.captions("Axis1"), data.grid(), strict=True)] == expected


_CITY = "[Dimensions].[city_name].[city_name].Members"


@pytest.mark.asyncio
@pytest.mark.parametrize("country", [_COUNTRY, _GEO], ids=["field", "hierarchy"])
@pytest.mark.parametrize("rows, kept", [
    (f"NonEmpty({{{_CHANNELS}}}, {{(<C>.[DE], <M>)}})", ["Web"]),
    (f"NonEmpty({{{_CHANNELS}}}, {{<C>.[DE]}}*{{<M>}})", ["Web"]),
    (f"NonEmpty({{{_CHANNELS}}}, {{(<C>.[All], <M>)}})", ["Store", "Web"]),
    (f"NonEmpty({{{_CITY}}}, {{(<C>.[DE], <M>)}})", ["Berlin", "Springfield"]),
    (f"NonEmpty({{{_CITY}}}, CrossJoin({{<C>.[AE],<C>.[DE]}}, {{<M>}}))", ["Berlin", "Dubai", "Springfield"]),
    (f"Order(NonEmpty({{{_CITY}}}, {{(<C>.[DE], <M>)}}), <M>, BDESC)", ["Springfield", "Berlin"]),
    ("NonEmpty({[Dimensions].[channel_name].[Store]}, {(<C>.[DE], <M>)})", []),
], ids=["tuple", "crossed", "total", "cities", "two-members", "ordered", "none-left"])
async def test_the_second_set_of_non_empty_only_decides_which_members_stay(monkeypatch, country, rows, kept):
    """Bug-19692: the values were those of DE, beside a country field that nobody asked for."""
    facts = [
        {**row, "channel_name": channel} for row in _FACTS for channel in ("Store", "Web")
        if channel == "Web" or row["country_code"] != "DE"
    ]
    router = FactRouter(facts)
    install_modely(monkeypatch, router)
    rows = rows.replace("<C>", country).replace("<M>", "[Measures].[base_amount]")
    data = parse_dataset(await execute(f"SELECT {{[Measures].[base_amount]}} ON 0, {rows} ON 1 FROM [modely]"))
    assert data.fault is None, (data.fault, router.sql)
    assert data.captions("Axis1") == [(name,) for name in kept]
    assert [float(cells[0]) for cells in data.grid()] == [
        sum(row["base_amount"] for row in facts if name in (row["channel_name"], row["city_name"])) for name in kept
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("second", [
    f"{_COUNTRY}.[country_code].Members", f"{_GEO}.[Country].Members",
    f"CrossJoin({{{_COUNTRY}.[AE], {_COUNTRY}.[DE]}}, {{[Dimensions].[channel_name].[Store], [Dimensions].[channel_name].[Web]}})",
], ids=["field", "hierarchy", "two-fields"])
async def test_each_member_of_the_second_set_of_non_empty_is_checked_on_its_own_in_one_query(monkeypatch, second):
    """Bug-19696: 40 in each of two countries is above 50 together, and in neither."""
    facts = [
        {**_FACTS[0], "country_code": country, "city_name": country, "account_type": account,
         "channel_name": channel, "base_amount": amount}
        for account, country, channel, amount in (
            ("SPREAD", "AE", "Web", 40.0), ("SPREAD", "DE", "Web", 40.0),
            ("LARGE", "DE", "Web", 60.0), ("SMALL", "AE", "Store", 1.0),
        )
    ]
    router = FactRouter(facts)
    install_modely(monkeypatch, router)
    data = parse_dataset(await execute(
        "WITH MEMBER [Measures].[high] AS IIF([Measures].[base_amount] > 50, 1, NULL) "
        "SELECT {[Measures].[base_amount]} ON 0, "
        f"NonEmpty({{[Dimensions].[account_type].[account_type].Members}}, {second} * {{[Measures].[high]}}) ON 1 FROM [modely]"
    ))
    assert data.fault is None, (data.fault, router.sql)
    assert (data.captions("Axis1"), data.grid()) == ([("LARGE",)], [["60.0"]])
    assert len([sql for sql in router.sql if "country_code" in sql and "account_type" in sql]) == 1, router.sql


@pytest.mark.asyncio
async def test_a_field_in_the_second_set_of_non_empty_and_in_the_slicer_is_refused(monkeypatch):
    """Bug-19692."""
    data, router = await _answer(
        monkeypatch,
        f"SELECT {{[Measures].[base_amount]}} ON 0, NonEmpty({{{_CITY}}}, {{({_COUNTRY}.[DE], [Measures].[base_amount])}}) "
        f"ON 1 FROM [modely] WHERE ({_COUNTRY}.[GB])",
    )
    assert "names a field in its second set that the slicer (WHERE) also selects" in (data.fault or "")
    assert router.sql == []


@pytest.mark.asyncio
@pytest.mark.parametrize("field, level, member", [
    (_COUNTRY, "country_code", f"{_COUNTRY}.[DE]"), (_GEO, "Country", _DE),
], ids=["field", "hierarchy"])
@pytest.mark.parametrize("written", ["{S}", "WITH SET"])
async def test_a_total_and_members_beside_their_own_field_in_non_empty_is_refused(monkeypatch, field, level, member, written):
    """Bug-19695: the message named a member that the statement did not write."""
    rows = f"NonEmpty({{{field}.[All], {field}.[{level}].Members}}, {{({member}, [Measures].[base_amount])}})"
    declared, rows = (f"WITH SET [S] AS {rows} ", "[S]") if written == "WITH SET" else ("", rows)
    data, _ = await _answer(
        monkeypatch, f"{declared}SELECT {{[Measures].[base_amount]}} ON 0, {rows} ON 1 FROM [modely]",
    )
    assert f"NonEmpty() lists members of several levels of {field}" in (data.fault or "")
    assert f"its second set names {member} of the same field" in data.fault


@pytest.mark.asyncio
async def test_ranking_a_non_empty_set_is_refused_with_the_form_that_is_answered(monkeypatch):
    """Bug-19695."""
    kept = f"NonEmpty({_CITY}, {{({_COUNTRY}.[DE], [Measures].[base_amount])}})"
    select = "SELECT {[Measures].[base_amount]} ON 0, {rows} ON 1 FROM [modely]"
    data, _ = await _answer(monkeypatch, select.replace("{rows}", f"TopCount({kept}, 1, [Measures].[base_amount])"))
    assert "It cannot rank a list of members, a NonEmpty() or a CrossJoin()" in (data.fault or "")
    assert "use Head(Order(<set>, <measure>, BDESC), <count>)" in data.fault
    data, _ = await _answer(
        monkeypatch, select.replace("{rows}", f"Head(Order({kept}, [Measures].[base_amount], BDESC), 1)"),
    )
    assert data.fault is None, data.fault
    assert (data.captions("Axis1"), data.grid()) == ([("Springfield",)], [[str(_total(city_name="Springfield"))]])


@pytest.mark.asyncio
async def test_a_drilled_field_crossed_with_chosen_members_of_another_keeps_its_totals(monkeypatch):
    """Bug-19690: the chosen members are not beside the total, but crossed with it."""
    data, _ = await _answer(
        monkeypatch,
        f"SELECT {{[Measures].[base_amount]}} ON 0, {{{_COUNTRY}.[AE], {_COUNTRY}.[DE]}} * "
        "{DrilldownLevel({[Dimensions].[channel_name].[All]})} ON 1 FROM [modely]",
    )
    assert data.fault is None, data.fault
    assert data.captions("Axis1") == [
        (country, channel) for country in ("AE", "DE") for channel in ("All channel_name", "Web")
    ]
    assert data.grid() == [[str(_total(country_code=country))] for country in ("AE", "AE", "DE", "DE")]


@pytest.mark.asyncio
@pytest.mark.parametrize("statement, right", [
    ("SELECT {[Measures].[base_amount]} ON 0, [Foo].[Geography Channel].[All].Children ON 1 FROM [modely]", _GEO),
    ("SELECT {[Measures].[base_amount]} ON 0, DrilldownLevel({[Foo].[Geography Channel].[All]}) ON 1 FROM [modely]",
     _GEO),
    ("WITH SET [S] AS {[Foo].[Geography Channel].[Country].&[DE]} "
     "SELECT {[Measures].[base_amount]} ON 0, [S] ON 1 FROM [modely]", _GEO),
    ("SELECT {[Measures].[base_amount]} ON 0 FROM [modely] WHERE ([Foo].[country_code].&[DE])", _COUNTRY),
])
async def test_a_hierarchy_behind_a_name_the_model_does_not_have_is_refused(monkeypatch, statement, right):
    """Bug-19709: the rows of another level came back without a message."""
    data, _ = await _answer(monkeypatch, statement)
    assert data.fault and "[Foo]." in data.fault and right in data.fault


@pytest.mark.asyncio
@pytest.mark.parametrize("visible", [True, False])
async def test_a_name_of_two_hierarchies_is_refused_when_the_caller_sees_both(monkeypatch, visible):
    """Bug-19675: a field outside the caller's surface does not make a name ambiguous."""
    from modely_excel_support import modely_dimensions, modely_hierarchies
    from src.dax import xmla_server

    dimensions = modely_dimensions() + [{"id": "twin", "name": "Geography Channel"}]
    install_modely(monkeypatch, FactRouter(_FACTS), dimensions=dimensions)

    async def surface(*_args, **_kwargs):
        return {
            "measures": {str(m["id"]) for m in modely_measures()},
            "dimensions": {str(d["id"]) for d in dimensions if visible or d["id"] != "twin"},
            "hierarchies": {str(h["id"]) for h in modely_hierarchies()},
        }

    monkeypatch.setattr(xmla_server, "get_model_field_surface", surface)
    data = parse_dataset(await execute(
        "SELECT {[Measures].[base_amount]} ON 0, [Geography Channel].[Country].Members ON 1 FROM [modely]",
    ))
    if visible:
        assert data.fault and _GEO in data.fault and "[Dimensions].[Geography Channel]" in data.fault
    else:
        assert data.fault is None, data.fault
        assert data.captions("Axis1") == [("AE",), ("DE",), ("GB",)]
        assert data.grid() == _SHORT_NAME_TOTALS
