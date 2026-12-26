"""Bug-9856 / Bug-9857 -- a defined multi-level hierarchy on an Excel axis.

Bug-9856: Excel rendered the Year captions but every value cell was blank.
Three coupled producer defects, all entered through ``_handle_execute`` here
so parsing, rollup detection, the hierarchy alias, axis construction and cell
serialisation are exercised together:

1. the bare ``[H].[H].[Year].Members`` shape named members on a level
   MDSCHEMA_LEVELS never advertised (``[H].[H].[business_date Calendar]``);
2. the Bug-9764 single-level DrilldownLevel named Year ``[H].[H].[2025]``
   while Discover and the expanded shape name it ``[H].[H].[Year].&[2025]``;
3. the hierarchy alias column leaked onto the rollup response and the cell
   ordinals stopped indexing the axis (0,4,8 for three tuples).

Bug-9857: Excel's "Expand Entire Field" sends the two-argument
``DrilldownLevel({[H].[H].[All]}, [H].[H].[Month])``; the level name was
translated as a MEMBER (``WHERE day = 'Month'``).

The contract asserted throughout is the Bug-9771 invariant: Discover and
Execute emit byte-identical member identity.
"""

from __future__ import annotations

from typing import Any
from xml.etree import ElementTree as ET

import pytest

from src.dax import xmla_server
from src.dax.cube_model import build_cube_dimensions
from src.dax.member_uname import canonical_member_uname
from src.dax.mdschema import _rows_members
from test_bug9789_9244_xmla_production_path import (
    _cells_by_ordinal,
    _execute_method,
    _member_identity,
    _members_from_axis,
)

HIER = "[Hierarchies].[business_date Calendar]"
EXCEL = "Microsoft Office Excel"
PROPS = "DIMENSION PROPERTIES PARENT_UNIQUE_NAME,HIERARCHY_UNIQUE_NAME"
WHERE = "WHERE ([Measures].[avg_base_amount]) CELL PROPERTIES VALUE"

CALENDAR_HIER = {
    "name": "business_date Calendar",
    "levels": [
        {"ordinal": 0, "name": "Year", "key_attribute": {"id": "c-year", "source": "physical_column"}},
        {"ordinal": 1, "name": "Month", "key_attribute": {"id": "c-month", "source": "physical_column"}},
        {"ordinal": 2, "name": "Day", "key_attribute": {"id": "c-day", "source": "physical_column"}},
    ],
}
CALENDAR_DIMS = [
    {"name": "business_date_calendar_year", "display_name": "business_date_calendar_year", "source_column_id": "c-year"},
    {"name": "business_date_calendar_month", "display_name": "business_date_calendar_month", "source_column_id": "c-month"},
    {"name": "business_date_calendar_day", "display_name": "business_date_calendar_day", "source_column_id": "c-day"},
]
YEAR_ROWS = [
    {"business_date_calendar_year": "2025", "avg_base_amount": 1805.78},
    {"business_date_calendar_year": "2026", "avg_base_amount": 1822.84},
]
MONTH_ROWS = [
    {"business_date_calendar_year": "2025", "business_date_calendar_month": "1", "avg_base_amount": 1.0},
    {"business_date_calendar_year": "2026", "business_date_calendar_month": "2", "avg_base_amount": 2.0},
]
GRAND = 1816.87


def _statement(axis_set: str) -> str:
    return (
        f"SELECT NON EMPTY Hierarchize(AddCalculatedMembers({{{axis_set}}})) "
        f"{PROPS} ON COLUMNS FROM [m] {WHERE}"
    )


LEVEL_SHAPE = _statement(f"{HIER}.[Year].Members")
DRILL_SHAPE = _statement(f"DrilldownLevel({{{HIER}.[All]}})")
EXPAND_SHAPE = _statement(f"DrilldownLevel({{{HIER}.[All]}}, {HIER}.[Month])")
# The shape Excel actually sends for "Expand Entire Field" on a placed
# hierarchy (ALEX gateway log, 2026-09-04 05:38): the YEAR set drilled one
# level, with no All member in the set.
# Excel doubles the brace pair around the base set; the text below is the
# gateway log line verbatim apart from the hierarchy spelling.
EXCEL_EXPAND_SHAPE = _statement(
    f"DrilldownLevel({{{{{HIER}.[Year].Members}}}},{HIER}.[Year])"
)
NESTED_EXPAND_SHAPE = _statement(
    f"DrilldownLevel(DrilldownLevel({{{HIER}.[Year].Members}},{HIER}.[Year]),{HIER}.[Month])"
)
DAY_ROWS = [
    {"business_date_calendar_year": "2025", "business_date_calendar_month": "1",
     "business_date_calendar_day": "2025-01-05", "avg_base_amount": 5.0},
    {"business_date_calendar_year": "2026", "business_date_calendar_month": "2",
     "business_date_calendar_day": "2026-02-05", "avg_base_amount": 6.0},
]


SPARSE_HIER = {
    "id": "product-hierarchy", "name": "ProductDomain", "levels": [
        {"ordinal": 0, "name": "Root", "key_attribute": {"id": "root", "source": "physical_column"}},
        {"ordinal": 1, "name": "Product", "key_attribute": {"id": "product", "source": "physical_column"}},
    ],
}
SPARSE_DIMS = [
    {"name": "sparse_region", "source_column_id": "region"},
    {"name": "sparse_root", "source_column_id": "root"},
    {"name": "sparse_product", "source_column_id": "product"},
]
SPARSE_ROWS = [
    {"sparse_region": region, "sparse_product": product, "sparse_amount": amount}
    for region, product, amount in [
        ("EU", "P1", 100), ("EU", "P3", 300), ("EU", "P4", 400),
        ("US", "P1", 10), ("US", "P2", 20), ("US", "P3", 30), ("US", "P4", 40),
    ]
]
SPARSE_MDX = (
    "WITH MEMBER [Measures].[Lead2Difference] AS [Measures].[sparse_amount] - "
    "([Measures].[sparse_amount], [Hierarchies].[ProductDomain].CurrentMember.Lead(2)) "
    "MEMBER [Measures].[Lag2Difference] AS [Measures].[sparse_amount] - "
    "([Measures].[sparse_amount], [Hierarchies].[ProductDomain].CurrentMember.Lag(2)) "
    "SELECT {[Measures].[sparse_amount],[Measures].[Lead2Difference],[Measures].[Lag2Difference]} ON COLUMNS, "
    "CrossJoin([Dimensions].[sparse_region].Members,[Hierarchies].[ProductDomain].[Product].Members) ON ROWS FROM [m]"
)


@pytest.fixture
def sparse_gateway(monkeypatch):
    """Bug-11009/11008. Test escape: dense/flat response scaffolds.

    Guard: real Execute parser, translation, relative evaluator, aliases and
    cellset construction; only model/router network I/O is substituted. Tier T3.
    Bug-11008 Test escape: the old context substitute supplied captions without
    the producer's required grouped grain. Keep that producer contract here.
    """
    calls = []
    context = {"executed_deployed_version_id": "version", "executed_deploy_epoch": 1, "truncated": False}

    async def resolve(*args, **kwargs): return "model", "project", {"id": "persona"}, None
    async def slug(*args, **kwargs): return "m"
    async def measures(*args, **kwargs): return [{"name": "sparse_amount", "default_agg": "sum"}]
    async def dimensions(*args, **kwargs): return [dict(d) for d in SPARSE_DIMS]
    async def hierarchies(*args, **kwargs): return [SPARSE_HIER]
    async def empty(*args, **kwargs): return []
    async def trust(*args, **kwargs): return {}
    async def members(*args, **kwargs):
        assert kwargs["persona_id"] == "persona" and kwargs["execution_context"] is True
        return {**context, "complete": True, "members": [{"value": p} for p in ("P1", "P2", "P3", "P4")]}
    async def preview(*args, **kwargs):
        assert kwargs["persona_id"] == "persona" and kwargs["expand_level"] == 1 and kwargs["include_key_path"] is True
        return {"members": [{"key_value": p, "caption": cap, "level_name": "Product", "key_path": ["All products", p]}
                            for p, cap in zip(("P1", "P2", "P3", "P4"), ("shared", "shared", "三", "four"))]}

    async def query(sql, *args, **kwargs):
        import sqlglot
        from sqlglot import exp
        calls.append((sql, kwargs))
        assert kwargs["persona_id"] == "persona"
        tree = sqlglot.parse_one(sql, read="postgres")
        if next(tree.find_all(exp.AggFunc), None) is not None:
            names = [column.name for column in tree.expressions if isinstance(column, exp.Column)]
            result = {**context, "columns": names + ["sparse_amount"],
                      "rows": [{**r, **({"sparse_root": "All products"} if "sparse_root" in names else {})} for r in SPARSE_ROWS]}
            # The router names the members of every caption field it was asked for.
            if "sparse_product" in names and "sparse_product" in (kwargs.get("caption_dimensions") or ()):
                captions = dict(zip(("P1", "P2", "P3", "P4"), ("shared", "shared", "三", "four")))
                result["columns"].append("product_caption")
                result["caption_columns"] = {"sparse_product": "product_caption"}
                for row in result["rows"]:
                    row["product_caption"] = captions[row["sparse_product"]]
            return result
        names = [column.name for column in tree.expressions]
        if "sparse_product" in names:
            result = {**context, "columns": names, "rows": [
                {"sparse_root": "All products", "sparse_product": p}
                for p in ("P1", "P2", "P3", "P4")]}
            group = tree.args.get("group")
            if group is not None and "sparse_product" in [c.name for c in group.expressions]:
                assert kwargs["caption_dimensions"] == ["sparse_product"]
                result["columns"] = names + ["product_caption"]
                result["caption_columns"] = {"sparse_product": "product_caption"}
                for row, caption in zip(result["rows"], ("shared", "shared", "三", "four")):
                    row["product_caption"] = caption
            return result
        assert names == ["sparse_region"], names
        return {**context, "columns": names, "rows": [{"sparse_region": r} for r in ("EU", "US")]}

    for name, fn in [("_resolve_model_id", resolve), ("_resolve_model_slug", slug), ("get_model_measures", measures),
                     ("get_model_dimensions", dimensions), ("get_model_hierarchies", hierarchies),
                     ("get_model_named_sets", empty), ("_fetch_trust_values", trust),
                     ("get_hierarchy_preview", preview),
                     ("get_dimension_members", members), ("execute_query", query)]:
        monkeypatch.setattr(xmla_server, name, fn)
    return calls, context


@pytest.mark.parametrize("non_empty", [False, True])
async def test_plain_sparse_crossjoin_preserves_requested_order_domain_and_canonical_members(sparse_gateway, non_empty):
    statement = SPARSE_MDX.replace("CrossJoin(", "NON EMPTY CrossJoin(") if non_empty else SPARSE_MDX
    response = await xmla_server._handle_execute(
        _execute_method(statement, ""), tenant_slug="demo", jwt_token="token", session_id="sparse-contract",
    )
    body = response.body.decode()
    assert response.status_code == 200 and "Fault" not in body, body
    tuples = _members_from_axis(body, "Axis1")
    expected_keys = [(region, product) for region in ("EU", "US") for product in ("P1", "P2", "P3", "P4")
                     if not (non_empty and (region, product) == ("EU", "P2"))]
    cube = build_cube_dimensions(SPARSE_DIMS, [SPARSE_HIER])
    product_dimension = next(d for d in cube if d["name"] == "ProductDomain")
    product_data = {"ProductDomain": await xmla_server._load_hierarchy_member_data(
        model_id="model", project_id="project", dimension=product_dimension, tenant_slug="demo", jwt_token="token",
        persona_id="persona", restrictions={"LEVEL_UNIQUE_NAME": ["[ProductDomain].[ProductDomain].[Product]"]},
    )}
    discovered = _rows_members("m", [], cube, {}, product_data)
    published = {r["MEMBER_KEY"]: r for r in discovered if r.get("LEVEL_UNIQUE_NAME") == "[Hierarchies].[ProductDomain].[Product]"}
    assert len(tuples) == len(expected_keys)
    for members, (region, product) in zip(tuples, expected_keys):
        assert members[0].findtext("{*}UName") == canonical_member_uname(
            "[Dimensions].[sparse_region]", "sparse_region", [region], is_multi_level=False,
        )
        actual = _member_identity(members[1])
        want = published[product]
        assert actual["uname"] == want["MEMBER_UNIQUE_NAME"]
        assert actual["lname"] == want["LEVEL_UNIQUE_NAME"]
        assert actual["lnum"] == want["LEVEL_NUMBER"]
        assert actual["parent"] == want["PARENT_UNIQUE_NAME"]
        assert members[1].findtext("{*}Caption") == want["MEMBER_CAPTION"]
    # EU has no P2, and its P4 is 400: the difference to two products ahead is 0 - 400.
    amounts = {(row["sparse_region"], row["sparse_product"]): row["sparse_amount"] for row in SPARSE_ROWS}
    assert ("EU", "P2") not in amounts and amounts["EU", "P4"] == 400
    matrix = [(100,-200,100), (None,-400,None), (300,300,200), (400,400,400),
              (10,-20,10), (20,-20,20), (30,30,20), (40,40,20)]
    products = ("P1", "P2", "P3", "P4")
    for index, row in enumerate(matrix):
        region, own = ("EU", "US")[index // 4], index % 4
        for cell, other in ((row[1], own + 2), (row[2], own - 2)):
            pair = [amounts.get((region, products[at])) if 0 <= at < 4 else None for at in (own, other)]
            assert cell == (None if pair == [None, None] else (pair[0] or 0) - (pair[1] or 0))
    if non_empty: matrix.pop(1)
    raw_cells = ET.fromstring(body).findall(".//{*}Cell")
    actual = {int(cell.get("CellOrdinal")): float(cell.findtext("{*}Value"))
              for cell in raw_cells if cell.findtext("{*}Value") not in (None, "")}
    assert actual == {r*3+c: value for r, row in enumerate(matrix) for c,value in enumerate(row) if value is not None}
    assert {int(c.get("CellOrdinal")) for c in raw_cells} == set(range(len(matrix) * 3))
    assert len(raw_cells) == len(matrix) * 3


@pytest.mark.parametrize("change", ["truncated", "version", "epoch", "missing_ancestor", "missing_shape", "denied"])
async def test_plain_sparse_crossjoin_refuses_incomplete_or_denied_member_context(sparse_gateway, monkeypatch, change):
    query = xmla_server.execute_query

    async def altered(sql, *args, **kwargs):
        import sqlglot
        from sqlglot import exp
        result = await query(sql, *args, **kwargs)
        if next(sqlglot.parse_one(sql).find_all(exp.AggFunc), None) is None:
            if change == "denied":
                raise xmla_server.QueryRouterError("Object not available", 403)
            if change == "truncated": result["truncated"] = True
            elif change == "version": result["executed_deployed_version_id"] = "other-version"
            elif change == "epoch": result["executed_deploy_epoch"] = 2
            elif change == "missing_shape": result["columns"] = []
            elif change == "missing_ancestor" and "sparse_root" in result["columns"]:
                for row in result["rows"]: row.pop("sparse_root")
        return result

    monkeypatch.setattr(xmla_server, "execute_query", altered)
    response = await xmla_server._handle_execute(
        _execute_method(SPARSE_MDX, ""), tenant_slug="demo", jwt_token="token", session_id="sparse-context-refusal",
    )
    body = response.body.decode()
    assert response.status_code == (403 if change == "denied" else 200)
    assert "Fault" in body and "CellData" not in body and "<Axis " not in body


async def test_plain_crossjoin_equal_leaf_keys_keep_their_parent_and_cell(sparse_gateway, monkeypatch):
    query = xmla_server.execute_query

    async def repeated(sql, *args, **kwargs):
        result = await query(sql, *args, **kwargs)
        if "sparse_root" in result["columns"]:
            if "sparse_amount" in result["columns"]:
                result["rows"].append({"sparse_region": "EU", "sparse_root": "Other products", "sparse_product": "P1", "sparse_amount": 777})
            else:
                result["rows"].append({"sparse_root": "Other products", "sparse_product": "P1", "product_caption": "shared"})
        return result

    monkeypatch.setattr(xmla_server, "execute_query", repeated)
    statement = "SELECT {[Measures].[sparse_amount]} ON COLUMNS, " + SPARSE_MDX.split("ON COLUMNS, ", 1)[1]
    response = await xmla_server._handle_execute(
        _execute_method(statement, ""), tenant_slug="demo", jwt_token="token", session_id="repeated-parent",
    )
    body = response.body.decode()
    assert "Fault" not in body, body
    tuples = _members_from_axis(body, "Axis1")
    assert len(tuples) == 10
    identities = [_member_identity(t[1]) for t in tuples]
    assert identities[0]["uname"] == "[Hierarchies].[ProductDomain].[Product].&[All products]&[P1]"
    assert identities[4]["uname"] == "[Hierarchies].[ProductDomain].[Product].&[Other products]&[P1]"
    assert identities[4]["parent"] == "[Hierarchies].[ProductDomain].[Root].&[Other products]"
    raw = ET.fromstring(body).findall(".//{*}Cell")
    cells = {int(c.get("CellOrdinal")): float(c.findtext("{*}Value")) for c in raw if c.findtext("{*}Value")}
    assert cells == {0: 100, 2: 300, 3: 400, 4: 777, 5: 10, 6: 20, 7: 30, 8: 40}


async def test_plain_crossjoin_refuses_full_axis_expansion_above_result_limit(sparse_gateway, monkeypatch):
    from src.dax import mdx_execute
    original = mdx_execute.system_snapshot_get
    monkeypatch.setattr(mdx_execute, "system_snapshot_get", lambda key: 7 if key == "result.max_rows" else original(key))
    response = await xmla_server._handle_execute(
        _execute_method(SPARSE_MDX, ""), tenant_slug="demo", jwt_token="token", session_id="bounded-full-axis",
    )
    body = response.body.decode()
    assert "Fault" in body and "CellData" not in body


async def test_plain_crossjoin_null_dimension_key_keeps_its_returned_amount(sparse_gateway, monkeypatch):
    query = xmla_server.execute_query

    async def with_blank(sql, *args, **kwargs):
        result = await query(sql, *args, **kwargs)
        if "sparse_amount" in result["columns"]:
            result["rows"].append({"sparse_region": None, "sparse_root": "All products", "sparse_product": "P2", "sparse_amount": 99})
        elif result["columns"] == ["sparse_region"]:
            result["rows"].append({"sparse_region": None})
        return result

    monkeypatch.setattr(xmla_server, "execute_query", with_blank)
    statement = "SELECT {[Measures].[sparse_amount]} ON COLUMNS, " + SPARSE_MDX.split("ON COLUMNS, ", 1)[1]
    response = await xmla_server._handle_execute(
        _execute_method(statement, ""), tenant_slug="demo", jwt_token="token", session_id="blank-key",
    )
    body = response.body.decode()
    assert "Fault" not in body, body
    tuples = _members_from_axis(body, "Axis1")
    assert len(tuples) == 12
    assert tuples[9][0].findtext("{*}UName") == canonical_member_uname(
        "[Dimensions].[sparse_region]", "sparse_region", [None], is_multi_level=False,
    )
    raw = ET.fromstring(body).findall(".//{*}Cell")
    cells = {int(c.get("CellOrdinal")): float(c.findtext("{*}Value")) for c in raw if c.findtext("{*}Value")}
    assert cells == {0: 100, 2: 300, 3: 400, 4: 10, 5: 20, 6: 30, 7: 40, 9: 99}


@pytest.mark.parametrize("empty_domains", [(), ("Fact",), ("Lookup",), ("Fact", "Lookup")])
@pytest.mark.parametrize("axis", ["ROWS", "COLUMNS"])
@pytest.mark.parametrize("swapped", [False, True])
async def test_crossjoin_complete_domains_preserve_product_and_empty_factors(
    sparse_gateway, monkeypatch, empty_domains, axis, swapped,
):
    """Bug-11037. Test escape: all Cartesian factors were populated.

    Guard: real XMLA Execute and cellset owners with complete, independently
    served member contexts, including LEFT-join NULLs in fact rows. Tier: T3.
    Empty domain is not an unavailable/truncated context or a NULL member.
    """
    import sqlglot
    from sqlglot import exp

    _, context = sparse_gateway
    dims = [{"name": name, "source_column_id": name}
            for name in ("fact_region", "fact_identity", "lookup_label", "lookup_detail")]
    hiers = [
        {"id": name, "name": name, "levels": [
            {"ordinal": n, "name": level,
             "key_attribute": {"id": key, "source": "physical_column"}}
            for n, (level, key) in enumerate(levels)
        ]}
        for name, levels in (
            ("Fact", [("Region", "fact_region"), ("Identity", "fact_identity")]),
            ("Lookup", [("Label", "lookup_label"), ("Detail", "lookup_detail")]),
        )
    ]
    domains = {
        "Fact": [] if "Fact" in empty_domains else [
            {"fact_region": "EU", "fact_identity": "a"},
            {"fact_region": "US", "fact_identity": "b"},
        ],
        "Lookup": [] if "Lookup" in empty_domains else [
            {"lookup_label": "L", "lookup_detail": "x"},
            {"lookup_label": "L", "lookup_detail": "y"},
        ],
    }
    contexts_seen = set()

    async def dimensions(*args, **kwargs): return dims
    async def hierarchies(*args, **kwargs): return hiers
    async def query(sql, *args, **kwargs):
        assert kwargs["persona_id"] == "persona"
        tree = sqlglot.parse_one(sql, read="postgres")
        names = [c.name for c in tree.expressions if isinstance(c, exp.Column)]
        if next(tree.find_all(exp.AggFunc), None) is not None:
            # Populated fact -> empty optional lookup retains fact rows with
            # NULL lookup keys. Those NULLs must not invent lookup members.
            rows = [{**row, **(domains["Lookup"][n] if domains["Lookup"] else
                              {"lookup_label": None, "lookup_detail": None}),
                     "sparse_amount": 7 + n}
                    for n, row in enumerate(domains["Fact"])]
            return {**context, "columns": names + ["sparse_amount"], "rows": rows}
        owner = "Fact" if "fact_region" in names else "Lookup"
        assert names == (["fact_region", "fact_identity"] if owner == "Fact"
                         else ["lookup_label", "lookup_detail"])
        contexts_seen.add(owner)
        return {**context, "columns": names, "rows": domains[owner]}

    monkeypatch.setattr(xmla_server, "get_model_dimensions", dimensions)
    monkeypatch.setattr(xmla_server, "get_model_hierarchies", hierarchies)
    monkeypatch.setattr(xmla_server, "execute_query", query)
    sets = ["[Hierarchies].[Fact].[Identity].Members", "[Hierarchies].[Lookup].[Detail].Members"]
    if swapped:
        sets.reverse()
    cross = f"CrossJoin({','.join(sets)})"
    opposite = "COLUMNS" if axis == "ROWS" else "ROWS"
    statement = (f"SELECT {{[Measures].[sparse_amount]}} ON {opposite}, "
                 f"{cross} ON {axis} FROM [m]")
    response = await xmla_server._handle_execute(
        _execute_method(statement, ""), tenant_slug="demo", jwt_token="token", session_id="empty-domain",
    )
    body = response.body.decode()
    assert response.status_code == 200 and "Fault" not in body, body
    assert contexts_seen == {"Fact", "Lookup"}
    root = ET.fromstring(body)
    axis_name = "Axis1" if axis == "ROWS" else "Axis0"
    product_axis = next(a for a in root.findall(".//{*}Axis") if a.get("name") == axis_name)
    if not empty_domains:
        tuples = product_axis.findall(".//{*}Tuple")
        expected = [
            [f"[Hierarchies].[Fact].[Identity].&[{region}]&[{identity}]",
             f"[Hierarchies].[Lookup].[Detail].&[L]&[{detail}]"]
            for region, identity in (("EU", "a"), ("US", "b")) for detail in ("x", "y")
        ]
        if swapped:
            expected = [expected[n][::-1] for n in (0, 2, 1, 3)]
        assert [[m.findtext("{*}UName") for m in t] for t in tuples] == expected
        cells = root.findall(".//{*}Cell")
        assert [int(c.get("CellOrdinal")) for c in cells] == [0, 1, 2, 3]
        assert [c.findtext("{*}Value") for c in cells] == ["7.0", "", "", "8.0"]
    else:
        assert product_axis.findall(".//{*}Tuple") == []
        assert product_axis.findall(".//{*}Member") == []
        assert root.findall(".//{*}Cell") == []
    assert root.find(".//{*}CellData") is not None



@pytest.fixture
def calendar_gateway(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Patch the model/query boundaries; returns the list of executed SQL."""
    executed: list[str] = []

    async def resolve_model_id(catalog, tenant_slug, jwt_token):
        return "model-1", "project-1", None, None

    async def resolve_model_slug(*_: Any, **__: Any):
        return "m"

    async def measures(*_: Any, **__: Any):
        return [{"name": "avg_base_amount", "default_agg": "avg"}]

    async def dimensions(*_: Any, **__: Any):
        return [dict(d) for d in CALENDAR_DIMS]

    async def hierarchies(*_: Any, **__: Any):
        return [CALENDAR_HIER]

    async def named_sets(*_: Any, **__: Any):
        return []

    async def trust(*_: Any, **__: Any):
        return {}

    async def execute_query(_model_id: str, sql: str, *_: Any, **__: Any):
        if "business_date_calendar_day" in sql:
            return {
                "columns": ["business_date_calendar_year", "business_date_calendar_month", "business_date_calendar_day", "avg_base_amount"],
                "rows": [dict(r) for r in DAY_ROWS],
            }
        if "business_date_calendar_month" in sql:
            return {
                "columns": ["business_date_calendar_year", "business_date_calendar_month", "avg_base_amount"],
                "rows": [dict(r) for r in MONTH_ROWS],
            }
        if "business_date_calendar_year" in sql:
            return {
                "columns": ["business_date_calendar_year", "avg_base_amount"],
                "rows": [dict(r) for r in YEAR_ROWS],
            }
        return {"columns": ["avg_base_amount"], "rows": [{"avg_base_amount": GRAND}]}

    monkeypatch.setattr(xmla_server, "_resolve_model_id", resolve_model_id)
    monkeypatch.setattr(xmla_server, "_resolve_model_slug", resolve_model_slug)
    monkeypatch.setattr(xmla_server, "get_model_measures", measures)
    monkeypatch.setattr(xmla_server, "get_model_dimensions", dimensions)
    monkeypatch.setattr(xmla_server, "get_model_hierarchies", hierarchies)
    monkeypatch.setattr(xmla_server, "get_model_named_sets", named_sets)
    monkeypatch.setattr(xmla_server, "_fetch_trust_values", trust)
    from lattice_fake import lattice_aware

    monkeypatch.setattr(xmla_server, "execute_query", lattice_aware(execute_query, executed))
    return executed


async def _execute(statement: str, session: str) -> str:
    response = await xmla_server._handle_execute(
        _execute_method(statement, EXCEL),
        tenant_slug="demo", jwt_token="token", session_id=session,
    )
    body = response.body.decode("utf-8")
    assert response.status_code == 200
    assert "Fault" not in body, body[:600]
    return body


def _identities(body: str) -> list[dict[str, str]]:
    return [_member_identity(t[0]) for t in _members_from_axis(body, "Axis0")]


def _calendar_member(level: str, *keys: str) -> str:
    return canonical_member_uname(HIER, level, list(keys), is_multi_level=True)


def _discover_identities() -> dict[str, dict[str, str]]:
    """MDSCHEMA_MEMBERS identity for the same cube, keyed by unique name."""
    cube = build_cube_dimensions(CALENDAR_DIMS, [CALENDAR_HIER])
    member_data = {
        "business_date Calendar": {
            "members_by_level": {
                0: [{"name": "2025"}, {"name": "2026"}],
                1: [{"name": "1", "parent": "2025"}, {"name": "2", "parent": "2026"}],
            },
        },
    }
    rows = _rows_members(
        "m", [{"name": "avg_base_amount"}], cube, {}, member_data,
        properties={"SspropInitAppName": EXCEL},
    )
    return {
        r["MEMBER_UNIQUE_NAME"]: r
        for r in rows if r.get("HIERARCHY_UNIQUE_NAME") == HIER
    }


def _assert_matches_discover(identity: dict[str, str]) -> None:
    discover = _discover_identities()
    assert identity["uname"] in discover, (identity["uname"], sorted(discover))
    row = discover[identity["uname"]]
    assert identity["lname"] == row["LEVEL_UNIQUE_NAME"]
    assert identity["lnum"] == row["LEVEL_NUMBER"]
    assert identity["parent"] == (row.get("PARENT_UNIQUE_NAME") or "")


async def test_bug9856_level_members_shape_names_the_advertised_level(
    calendar_gateway: list[str],
) -> None:
    """``[H].[H].[Year].Members`` -- the shape Excel sends when the
    hierarchy is placed -- must name its members on the Year level."""
    body = await _execute(LEVEL_SHAPE, "bug-9856-level")
    members = _identities(body)
    assert [m["uname"] for m in members] == [
        _calendar_member("Year", "2025"), _calendar_member("Year", "2026"),
    ]
    assert {m["lname"] for m in members} == {f"{HIER}.[Year]"}
    assert {m["lnum"] for m in members} == {"1"}
    assert {m["display"] for m in members} == {"1"}  # expandable, no children here
    for m in members:
        _assert_matches_discover(m)
    assert _cells_by_ordinal(body) == {0: 1805.78, 1: 1822.84}


async def test_bug9856_first_level_drilldown_keeps_one_identity_per_member(
    calendar_gateway: list[str],
) -> None:
    """The Bug-9764 single-level drill must name Year exactly as Discover and
    the expanded shape do, and its cells must index the axis (0,1,2)."""
    body = await _execute(DRILL_SHAPE, "bug-9856-drill")
    members = _identities(body)
    assert [m["uname"] for m in members] == [
        f"{HIER}.[All]", _calendar_member("Year", "2025"), _calendar_member("Year", "2026"),
    ]
    assert [m["lnum"] for m in members] == ["0", "1", "1"]
    for m in members[1:]:
        _assert_matches_discover(m)
    # Bug-9856 (3): the hierarchy alias no longer leaks a stray flat
    # dimension into the rollup response -- ordinals are contiguous.
    assert _cells_by_ordinal(body) == {0: GRAND, 1: 1805.78, 2: 1822.84}


@pytest.mark.parametrize("statement", [
    EXPAND_SHAPE,
    f"SELECT {{DrilldownLevel({{{HIER}.[All]}}, {HIER}.[Month])}} ON COLUMNS FROM [m] {WHERE}",
])
async def test_drilldown_level_keeps_all_when_target_level_has_no_member(calendar_gateway, statement):
    """Bug-13698: the All member is outside the target data level."""
    body = await _execute(statement, "all-with-target")
    assert [member["uname"] for member in _identities(body)] == [f"{HIER}.[All]"]
    assert _cells_by_ordinal(body) == {0: GRAND}
    assert len(calendar_gateway) == 1


async def test_bug9857_unknown_level_argument_is_not_guessed(
    calendar_gateway: list[str],
) -> None:
    """A level the hierarchy does not have leaves the statement alone: no
    rollup is registered and no grain is invented."""
    statement = _statement(f"DrilldownLevel({{{HIER}.[All]}}, {HIER}.[Quarter])")
    response = await xmla_server._handle_execute(
        _execute_method(statement, EXCEL),
        tenant_slug="demo", jwt_token="token", session_id="bug-9857-unknown",
    )
    assert response.status_code == 200
    assert not any("business_date_calendar_month" in sql for sql in calendar_gateway)


async def test_bug9857_excel_level_set_expand_serves_year_and_month_without_all(
    calendar_gateway: list[str],
) -> None:
    """Excel's real expand drills the Year set: Year rollups plus Month
    detail, in Hierarchize order, and NO All row -- the set never had one."""
    body = await _execute(EXCEL_EXPAND_SHAPE, "bug-9857-excel-expand")
    for sql in calendar_gateway:
        assert "'Year'" not in sql, sql
    assert not any(
        "business_date_calendar" not in sql for sql in calendar_gateway
    ), "an All-grain query was issued for a set without All"
    members = _identities(body)
    assert [m["uname"] for m in members] == [
        _calendar_member("Year", "2025"),
        _calendar_member("Month", "2025", "1"),
        _calendar_member("Year", "2026"),
        _calendar_member("Month", "2026", "2"),
    ]
    for m in members:
        _assert_matches_discover(m)
    assert _cells_by_ordinal(body) == {0: 1805.78, 1: 1.0, 2: 1822.84, 3: 2.0}


async def test_bug9857_nested_expand_resolves_from_the_inside_out(
    calendar_gateway: list[str],
) -> None:
    """Month then Day: the outer DrilldownLevel wraps the inner one."""
    body = await _execute(NESTED_EXPAND_SHAPE, "bug-9857-nested")
    # The detail and three displayed levels share the governed lattice read.
    assert len(calendar_gateway) == 1
    members = _identities(body)
    assert [m["lnum"] for m in members] == ["1", "2", "3", "1", "2", "3"]
    assert members[2]["uname"] == _calendar_member("Day", "2025", "1", "2025-01-05")
    assert members[2]["parent"] == _calendar_member("Month", "2025", "1")
    assert members[5]["uname"] == _calendar_member("Day", "2026", "2", "2026-02-05")
    assert _cells_by_ordinal(body) == {0: 1805.78, 1: 1.0, 2: 5.0, 3: 1822.84, 4: 2.0, 5: 6.0}


@pytest.mark.parametrize("truncated_detail", [False, True])
async def test_oversized_combined_lattice_retries_without_partial_totals(
    calendar_gateway, monkeypatch, truncated_detail,
):
    """Bugs 14375 and 14059: split only a complete response and fault on incomplete detail."""
    original = xmla_server.execute_query
    calls = []

    async def execute_query(**kwargs):
        sets = kwargs.get("grouping_sets")
        calls.append(sets)
        response = await original(**kwargs)
        if (sets and any("business_date_calendar_day" in grain for grain in sets)) or (
            not sets and truncated_detail
        ):
            response["truncated"] = True
        return response

    monkeypatch.setattr(xmla_server, "execute_query", execute_query)
    response = await xmla_server._handle_execute(
        _execute_method(NESTED_EXPAND_SHAPE, EXCEL),
        tenant_slug="demo", jwt_token="token", session_id="subtotal-result-cap",
    )
    body = response.body.decode()
    assert calls[0] and calls[1] is None
    if truncated_detail:
        assert "complete member results" in body
        assert not _cells_by_ordinal(body)
        assert len(calls) == 2
    else:
        assert len(calls) == 3 and calls[2]
        assert _cells_by_ordinal(body) == {0: 1805.78, 1: 1.0, 2: 5.0, 3: 1822.84, 4: 2.0, 5: 6.0}


async def test_bug9870_bare_lower_level_shape_names_the_path_and_places_each_cell(
    calendar_gateway: list[str],
) -> None:
    """Excel's "expand all" on a placed hierarchy sends the bare
    ``[H].[H].[Month].Members``. Month 1 exists under 2025 and 2026: each is
    its own path-qualified member, parented on its year, with its own cell
    (ALEX 2026-09-04: cities were named by a single key and parented on All,
    so Excel could not place them under their countries)."""
    body = await _execute(_statement(f"{HIER}.[Month].Members"), "bug-9870-level2")
    members = _identities(body)
    assert [m["uname"] for m in members] == [
        _calendar_member("Month", "2025", "1"), _calendar_member("Month", "2026", "2"),
    ]
    assert [m["parent"] for m in members] == [
        _calendar_member("Year", "2025"), _calendar_member("Year", "2026"),
    ]
    for m in members:
        _assert_matches_discover(m)
    assert _cells_by_ordinal(body) == {0: 1.0, 1: 2.0}


# Bug-9873: Excel's expand (+) on a member of a placed hierarchy -- the
# two-argument same-hierarchy DrilldownMember, cumulative targets, nested one
# call deeper per level, and the {-{X}} collapse form.
def _ddm(base: str, targets: str) -> str:
    return _statement(f"DrilldownMember({base}, {{{targets}}})")


async def test_bug9873_expand_one_member_serves_its_children_only(
    calendar_gateway: list[str],
) -> None:
    body = await _execute(
        _ddm(f"{{{{{{{HIER}.[Year].Members}}}}}}", f"{HIER}.[Year].&amp;[2026]"),
        "bug-9873-expand",
    )
    members = _identities(body)
    assert [m["uname"] for m in members] == [
        _calendar_member("Year", "2025"), _calendar_member("Year", "2026"), _calendar_member("Month", "2026", "2"),
    ]
    assert members[2]["parent"] == _calendar_member("Year", "2026")
    assert _cells_by_ordinal(body) == {0: 1805.78, 1: 1822.84, 2: 2.0}
    assert not any(
        "business_date_calendar" not in sql for sql in calendar_gateway
    ), "no All grain for a base set without All"


async def test_bug9873_collapse_form_inverts_the_rule(calendar_gateway: list[str]) -> None:
    body = await _execute(
        _ddm(f"{{{{{{{HIER}.[Year].Members}}}}}}", f"-{{{HIER}.[Year].&amp;[2026]}}"),
        "bug-9873-collapse",
    )
    assert [m["uname"] for m in _identities(body)] == [
        _calendar_member("Year", "2025"), _calendar_member("Month", "2025", "1"), _calendar_member("Year", "2026"),
    ]


async def test_bug9873_nested_expand_two_levels_deep(calendar_gateway: list[str]) -> None:
    inner = f"DrilldownMember({{{{{{{HIER}.[Year].Members}}}}}}, {{{HIER}.[Year].&amp;[2026]}})"
    body = await _execute(
        _statement(f"DrilldownMember({inner}, {{{HIER}.[Month].&amp;[2026]&amp;[2]}})"),
        "bug-9873-nested",
    )
    unames = [m["uname"] for m in _identities(body)]
    assert unames == [
        _calendar_member("Year", "2025"), _calendar_member("Year", "2026"),
        _calendar_member("Month", "2026", "2"), _calendar_member("Day", "2026", "2", "2026-02-05"),
    ], unames
