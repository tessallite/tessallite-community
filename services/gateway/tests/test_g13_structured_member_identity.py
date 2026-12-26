import base64
from datetime import date, datetime, time
from decimal import Decimal
from types import SimpleNamespace
from uuid import UUID

import pytest

from src.dax.member_uname import escape_member_key, member_filter_matches, parse_member_uname
from src.dax.session_cube_names import _GroupedHierarchy
from src.dax.session_cube_query import SessionCubeQuery


def test_governed_group_selection_distinguishes_nested_true_one_and_string_one():
    query = object.__new__(SessionCubeQuery)
    query.other_caption = "Other"
    grouping = {
        "dimension": {"levels": [{"name": "Group", "session_grouping": True}]},
        "declared_groups": {0: [("Boolean group", -1, None,
                                   [(({"flag": True},), True, None)])]},
    }
    assert query.level_values(grouping, ({"flag": True},)) == ["Boolean group"]
    assert query.level_values(grouping, ({"flag": 1},)) == ["Other"]
    assert query.level_values(grouping, ({"flag": "1"},)) == ["Other"]
    array_grouping = {
        "dimension": {"levels": [{"name": "Group", "session_grouping": True}]},
        "declared_groups": {0: [("Boolean array", -1, None,
                                   [(([True],), True, None)])]},
    }
    assert query.level_values(array_grouping, ([True],)) == ["Boolean array"]
    assert query.level_values(array_grouping, ([1],)) == ["Other"]
    assert query.level_values(array_grouping, (["1"],)) == ["Other"]


def test_grouped_child_cardinality_hashes_structured_paths_without_type_aliasing():
    obj = object.__new__(_GroupedHierarchy)
    obj.hierarchy = "[D].[H]"
    obj.levels = [("Parent", True), ("Child", True)]
    obj.grouping = {"dimension": {"name": "D"}, "level_columns": ["parent", "child"]}
    obj.query = SimpleNamespace(populations={"D": [
        {"values": {"parent": {"flag": True}, "child": [1]}},
        {"values": {"parent": {"flag": True}, "child": [2]}},
        {"values": {"parent": {"flag": 1}, "child": [3]}},
    ]})
    encoded_parent = escape_member_key({"flag": True})
    uname = f"[D].[H].[Parent].&[{encoded_parent}]"
    assert obj.child_count(uname) == 2


@pytest.mark.parametrize("key", [42, date(2025, 1, 2)])
def test_grouped_source_wire_keeps_typed_key_without_treating_it_as_level_name(key):
    obj = object.__new__(_GroupedHierarchy)
    obj.hierarchy = "[D].[H]"
    obj.levels = [("Value", False)]
    obj.source_multi = False
    obj.query = SimpleNamespace(other_caption="Other")
    assert parse_member_uname(obj.wire(0, [key]))[3] == [key]


@pytest.mark.asyncio
async def test_mixed_all_axis_keeps_structured_and_boolean_numeric_members_distinct():
    from xml.etree import ElementTree as ET
    from src.dax.member_uname import canonical_member_uname
    from src.dax.mdx_execute import build_real_execute_response
    from src.dax.mdx_set_functions import answer_all_member_axis_sets

    hierarchy = "[Dimensions].[payload]"
    keys = [{"a": 1}, [1], True, 1]
    names = [canonical_member_uname(hierarchy, "payload", [key], is_multi_level=False)
             for key in keys]
    statement = (
        "SELECT {[Measures].[Amount]} ON 0, {"
        + ", ".join([hierarchy + ".[All]", *names]) + "} ON 1 FROM [m]"
    )

    async def execute(query, **_kwargs):
        all_only = ".[All]" in query and not any(name in query for name in names)
        member_axis = 0 if " ON 0" in query and " ON 1" not in query else 1
        internal = "[payload].[payload]"
        member_set = internal + (".[All]" if all_only else ".Members")
        measure_set = "{[Measures].[Amount]}"
        mdx = (f"SELECT {{{member_set}}} ON 0, {measure_set} ON 1 FROM [m]"
               if member_axis == 0 else
               f"SELECT {measure_set} ON 0, {{{member_set}}} ON 1 FROM [m]")
        rows = ([{"Amount": 10}] if all_only else
                [{"payload": key, "Amount": index + 1} for index, key in enumerate(keys)])
        return build_real_execute_response(
            mdx=mdx, catalog="m", columns=["Amount"] if all_only else ["payload", "Amount"],
            rows=rows, measures_meta=[{"name": "Amount", "default_agg": "sum"}],
            dimensions_meta=[{"name": "payload", "data_type": "jsonb"}],
        )

    root = ET.fromstring(await answer_all_member_axis_sets(statement, execute))
    ns = "{urn:schemas-microsoft-com:xml-analysis:mddataset}"
    returned_names = [element.text for element in root.findall(f".//{ns}Axis[@name='Axis1']//{ns}UName")]
    values = [element.text for element in root.findall(f".//{ns}CellData/{ns}Cell/{ns}Value")]
    assert returned_names == [hierarchy + ".[All]", *names]
    assert values == ["10.0", "1.0", "2.0", "3.0", "4.0"]


@pytest.mark.asyncio
@pytest.mark.parametrize("sql", [
    'SELECT DISTINCT member FROM model',
    'SELECT member FROM model GROUP BY member',
])
async def test_structured_dimension_distinct_and_group_by_preserve_typed_values(sql):
    query = object.__new__(SessionCubeQuery)
    raw = [
        {"flag": True}, {"flag": True}, {"flag": 1}, {"flag": "1"},
        [True], [True], [1], ["1"],
    ]
    population = [{
        "values": {"member": value},
        "source_columns": {"member": "member"},
        "path": [("member", value)],
    } for value in raw]
    async def members(_grouping, _execute, _kwargs):
        return population
    query._population = members
    query.groupings = {"Structured": {"level_columns": ["member"]}}
    query.measure_names = set()
    query.columns = {}
    query.member_limit = 32
    query.member_predicate = lambda _selection: "TRUE"
    query.source_metadata = {}
    query._source = lambda *_args, **_kwargs: None
    result = await query.execute(None, sql=sql, grouping_sets=None)
    assert result["columns"] == ["member"]
    assert result["rows"] == [
        {"member": {"flag": True}}, {"member": {"flag": 1}},
        {"member": {"flag": "1"}}, {"member": [True]},
        {"member": [1]}, {"member": ["1"]},
    ]


@pytest.mark.asyncio
async def test_grouped_structured_members_keep_exact_totals_and_other():
    query = object.__new__(SessionCubeQuery)
    query.other_caption = "Other"
    query.measure_names = {"amount"}
    query.model_slug = "model"
    query.query_budget = 20
    query.member_limit = 20
    query.member_predicate = lambda selections: "TRUE"
    query.queries = 0
    query.source_context = {}
    query.source_metadata = {}
    query.populations = {}
    query.source_selections = []
    query.columns = {"amount": "amount"}
    grouping = {
        "dimension": {"name": "payload", "levels": [{"name": "Group", "session_grouping": True}]},
        "source_names": ["payload"],
        "source_level_names": ["Payload"],
        "level_columns": ["group"],
        "declared_groups": {0: [
            ("True object", -1, None, [(({"flag": True},), True, None)]),
            ("True array", -1, None, [(([True],), True, None)]),
        ]},
    }
    query.groupings = {"Grouped payload": grouping}
    source_rows = [
        {"payload": {"flag": True}, "amount": 10},
        {"payload": {"flag": 1}, "amount": 20},
        {"payload": {"flag": "1"}, "amount": 30},
        {"payload": [True], "amount": 40},
        {"payload": [1], "amount": 50},
        {"payload": ["1"], "amount": 60},
    ]
    selections = []
    totals = iter([10, 40, 160])
    async def execute(**kwargs):
        if "SELECT DISTINCT" in kwargs["sql"]:
            return {"columns": ["payload"], "rows": [{"payload": row["payload"]} for row in source_rows]}
        return {"columns": ["total"], "rows": [{"total": next(totals)}]}
    def predicate(paths):
        selections.append(paths)
        return "TRUE"
    query.member_predicate = predicate
    result = await query.execute(execute, sql='SELECT group, SUM(amount) AS total FROM model GROUP BY group')
    assert result["rows"] == [
        {"group": "True object", "total": 10},
        {"group": "True array", "total": 40},
        {"group": "Other", "total": 160},
    ]
    selected_values = [[path[0][1] for path in paths] for paths in selections]
    assert selected_values == [[{"flag": True}], [[True]], [{"flag": 1}, {"flag": "1"}, [1], ["1"]]]


def test_versioned_structured_member_ref_parses_and_filters_exact_candidate():
    encoded_key = escape_member_key({"flag": True})
    reference = f"[payload].[payload].&[{encoded_key}]"
    assert parse_member_uname(reference)[3] == [{"flag": True}]
    assert member_filter_matches(reference, candidate_hier_bracket="[payload].[payload]",
                                 candidate_level_name=None, candidate_key_path=[{"flag": True}])
    assert not member_filter_matches(reference, candidate_hier_bracket="[payload].[payload]",
                                     candidate_level_name=None, candidate_key_path=[{"flag": 1}])
    assert not member_filter_matches(reference, candidate_hier_bracket="[payload].[payload]",
                                     candidate_level_name=None, candidate_key_path=[{"flag": "1"}])


def test_legacy_noncanonical_object_reference_remains_decodable():
    payload = base64.urlsafe_b64encode(b'{"z":1,"a":2}').decode().rstrip('=')
    legacy = f"[payload].[payload].&[~TessalliteKey:v1:~j:{payload}]"
    parsed = parse_member_uname(legacy)
    assert parsed[3] == [{"z": 1, "a": 2}]
    assert member_filter_matches(legacy, candidate_hier_bracket="[payload].[payload]",
                                 candidate_level_name=None, candidate_key_path=[{"a": 2, "z": 1}])


@pytest.mark.asyncio
@pytest.mark.parametrize("data_type,wire_value,expected", [
    ("jsonb", '{"amount":1.25000000000000001}', {"amount": Decimal("1.25000000000000001")}),
    ("NUMERIC(50,20)", "9007199254740993.25000000000000001", Decimal("9007199254740993.25000000000000001")),
    ("DATE", "2026-10-26", date(2026, 10, 26)),
    ("TIMESTAMP", "2026-10-26T12:34:56.123456", datetime(2026, 10, 26, 12, 34, 56, 123456)),
    ("UUID", "12345678-1234-5678-9012-123456789abc", UUID("12345678-1234-5678-9012-123456789abc")),
    ("TIME", "12:34:56.123456", time(12, 34, 56, 123456)),
    ("TEXT", "9007199254740993.25000000000000001", "9007199254740993.25000000000000001"),
])
async def test_population_decodes_declared_transport_before_group_matching(data_type, wire_value, expected):
    query = object.__new__(SessionCubeQuery)
    query.model_slug = "model"
    query.populations = {}
    query.member_limit = 10
    query.other_caption = "Other"
    grouping = {
        "dimension": {"name": "Payload", "levels": [
            {"name": "Group", "session_grouping": True}]},
        "source_names": ["payload"],
        "source_types": [data_type],
        "level_columns": ["group"],
        "declared_groups": {0: [("Exact", -1, None, [
            ((expected,), True, None)])]},
    }
    async def source(*_args, **_kwargs):
        return {"rows": [{"payload": wire_value}]}
    query._source = source
    population = await query._population(grouping, None, {})
    typed = population[0]["path"][0][1]
    assert typed == expected and type(typed) is type(expected)
    assert query.level_values(grouping, (typed,)) == ["Exact"]
