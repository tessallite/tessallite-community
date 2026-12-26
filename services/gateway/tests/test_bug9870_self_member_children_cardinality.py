"""Bug-9870 -- a placed hierarchy could not be expanded by hand in Excel.

Excel asks MDSCHEMA_MEMBERS for the clicked member with TREE_OP 8 (self) and
expands only when that row's CHILDREN_CARDINALITY is non-zero. The self-only
loader returned the member alone, so the count was 0 for every non-leaf
member of a lazily loaded hierarchy (owner's ALEX session 2026-09-04:
Geography Channel placed, `+` did nothing, no request reached the gateway).
The harness never saw it because ``DrilledDown`` through COM bypasses the
check. A self request on a non-leaf member now loads that member's children
with the same parent-bounded preview the TREE_OP 1 path uses.
"""

from __future__ import annotations

import pytest

from shared.typed_member_ref import encode_member_key_token
from src.dax import xmla_server
from src.dax.mdschema import _rows_members
from src.dax.xmla_server import _load_hierarchy_member_data

DIMENSION = {
    "name": "Geography Channel",
    "source": "hierarchy",
    "hierarchy_id": "h-geo",
    "levels": [
        {"name": "Country", "ordinal": 0},
        {"name": "City", "ordinal": 1},
        {"name": "Channel", "ordinal": 2},
    ],
}
# Internal grammar: _load_discover_member_data normalises Excel's wire form
# ([Hierarchies].[...]) to this before the loader runs (Bug-9771).
HIER = "[Geography Channel].[Geography Channel]"
WIRE = "[Hierarchies].[Geography Channel]"
GB, LONDON, API = (encode_member_key_token(key, force_typed=True) for key in ("GB", "London", "API"))


def _preview(calls):
    async def fake(**kwargs):
        calls.append(kwargs)
        level, keys = {
            (0, None): ("Country", ("GB",)),
            (1, "GB"): ("City", ("Berlin", "London", "Madrid")),
            (2, "London"): ("Channel", ("API", "BRANCH")),
        }[kwargs["expand_level"], kwargs["parent_key"]]
        return {"members": [{"key_value": key, "level_name": level} for key in keys]}
    return fake


@pytest.mark.asyncio
async def test_self_request_on_a_non_leaf_member_loads_its_children(monkeypatch):
    calls: list = []
    monkeypatch.setattr(xmla_server, "get_hierarchy_preview", _preview(calls))
    data = await _load_hierarchy_member_data(
        model_id="m", project_id="p", dimension=DIMENSION, tenant_slug="t",
        jwt_token="j",
        restrictions={
            "MEMBER_UNIQUE_NAME": [f"{HIER}.[Country].&[{GB}]"],
            "LEVEL_UNIQUE_NAME": [f"{HIER}.[Country]"],
            "TREE_OP": ["8"],
        },
    )
    assert calls[-1]["parent_key"] == "GB" and calls[-1]["expand_level"] == 1
    assert [m["name"] for m in data["members_by_level"]["0"]] == ["GB"]
    assert [m["name"] for m in data["members_by_level"]["1"]] == ["Berlin", "London", "Madrid"]

    rows = _rows_members(
        "m", [{"name": "base_amount"}], [DIMENSION],
        {"MEMBER_UNIQUE_NAME": [f"{WIRE}.[Country].&[GB]"], "TREE_OP": ["8"]},
        {"Geography Channel": data},
        properties={"SspropInitAppName": "Microsoft Office Excel"},
    )
    gb = [r for r in rows if r.get("MEMBER_UNIQUE_NAME", "").endswith("[Country].&[GB]")]
    assert len(gb) == 1
    assert gb[0]["CHILDREN_CARDINALITY"] == "3"


@pytest.mark.asyncio
async def test_self_request_on_a_leaf_member_only_loads_its_path(monkeypatch):
    calls: list = []
    monkeypatch.setattr(xmla_server, "get_hierarchy_preview", _preview(calls))
    data = await _load_hierarchy_member_data(
        model_id="m", project_id="p", dimension=DIMENSION, tenant_slug="t",
        jwt_token="j",
        restrictions={
            "MEMBER_UNIQUE_NAME": [f"{HIER}.[Channel].&[{GB}]&[{LONDON}]&[{API}]"],
            "TREE_OP": ["8"],
        },
    )
    assert [call["expand_level"] for call in calls] == [0, 1, 2]
    assert [m["name"] for m in data["members_by_level"]["2"]] == ["API"]


@pytest.mark.asyncio
async def test_self_request_below_the_first_level_is_answered_with_its_children(monkeypatch):
    """A path-qualified member ([City].&[GB]&[London]) used to produce NO self
    row at all (the matcher needs the ancestor path), so a city could never be
    expanded to its channels."""
    monkeypatch.setattr(xmla_server, "get_hierarchy_preview", _preview([]))
    data = await _load_hierarchy_member_data(
        model_id="m", project_id="p", dimension=DIMENSION, tenant_slug="t",
        jwt_token="j",
        restrictions={
            # Excel sends no LEVEL_UNIQUE_NAME with its self request.
            "MEMBER_UNIQUE_NAME": [f"{HIER}.[City].&[{GB}]&[{LONDON}]"],
            "TREE_OP": ["8"],
        },
    )
    rows = _rows_members(
        "m", [{"name": "base_amount"}], [DIMENSION],
        {"MEMBER_UNIQUE_NAME": [f"{WIRE}.[City].&[GB]&[London]"], "TREE_OP": ["8"]},
        {"Geography Channel": data},
        properties={"SspropInitAppName": "Microsoft Office Excel"},
    )
    london = [r for r in rows if r.get("MEMBER_UNIQUE_NAME", "").endswith("[City].&[GB]&[London]")]
    assert len(london) == 1, [r.get("MEMBER_UNIQUE_NAME") for r in rows]
    assert london[0]["CHILDREN_CARDINALITY"] == "2"
    assert london[0]["PARENT_UNIQUE_NAME"].endswith("[Country].&[GB]")


@pytest.mark.asyncio
async def test_children_request_without_a_level_restriction_drills_the_right_level(monkeypatch):
    """Excel's TREE_OP 1 request for a month carries no LEVEL_UNIQUE_NAME
    either; the children must be the level below the member's own level."""
    calls: list = []

    monkeypatch.setattr(xmla_server, "get_hierarchy_preview", _preview(calls))
    await _load_hierarchy_member_data(
        model_id="m", project_id="p", dimension=DIMENSION, tenant_slug="t",
        jwt_token="j",
        restrictions={
            "MEMBER_UNIQUE_NAME": [f"{HIER}.[City].&[{GB}]&[{LONDON}]"],
            "TREE_OP": ["1"],
        },
    )
    assert calls[-1]["expand_level"] == 2 and calls[-1]["parent_key"] == "London"


@pytest.mark.asyncio
@pytest.mark.parametrize("tree_op", ["1", "8"])
async def test_member_identity_selects_the_input_level_with_a_result_level_restriction(monkeypatch, tree_op):
    """Bug-11134: result-level Month must not make input Year a Month."""
    calls = []
    monkeypatch.setattr(xmla_server, "get_hierarchy_preview", _preview(calls))
    data = await _load_hierarchy_member_data(
        model_id="m", project_id="p", dimension=DIMENSION, tenant_slug="t",
        jwt_token="j", persona_id="restricted-persona",
        restrictions={
            "MEMBER_UNIQUE_NAME": [f"{HIER}.[Country].&[{GB}]"],
            "LEVEL_UNIQUE_NAME": [f"{HIER}.[City]"],
            "TREE_OP": [tree_op],
        },
    )
    assert calls[-1]["expand_level"] == 1
    assert calls[-1]["parent_key"] == "GB"
    assert all(call["persona_id"] == "restricted-persona" for call in calls)
    assert [m["name"] for m in data["members_by_level"]["1"]] == ["Berlin", "London", "Madrid"]
    if tree_op == "1":
        rows = _rows_members(
            "m", [{"name": "base_amount"}], [DIMENSION],
            {"MEMBER_UNIQUE_NAME": [f"{WIRE}.[Country].&[GB]"],
             "LEVEL_UNIQUE_NAME": [f"{WIRE}.[City]"], "TREE_OP": ["1"]},
            {"Geography Channel": data},
        )
        assert {r["MEMBER_CAPTION"] for r in rows} == {"Berlin", "London", "Madrid"}
        assert all(r["PARENT_UNIQUE_NAME"].endswith("[Country].&[GB]") for r in rows)


@pytest.mark.asyncio
@pytest.mark.parametrize("tree_op", ["2", "32"])
async def test_parent_and_ancestor_drills_use_the_members_own_level(monkeypatch, tree_op):
    """Bug-11134: a repeated child key keeps its complete ancestor path."""
    calls = []
    monkeypatch.setattr(xmla_server, "get_hierarchy_preview", _preview(calls))
    data = await _load_hierarchy_member_data(
        model_id="m", project_id="p", dimension=DIMENSION, tenant_slug="t",
        jwt_token="j", restrictions={
            "MEMBER_UNIQUE_NAME": [f"{HIER}.[Channel].&[{GB}]&[{LONDON}]&[{API}]"],
            "LEVEL_UNIQUE_NAME": [f"{HIER}.[City]"], "TREE_OP": [tree_op],
        },
    )
    assert [call["expand_level"] for call in calls] == [0, 1, 2]
    rows = _rows_members(
        "m", [], [DIMENSION],
        {"MEMBER_UNIQUE_NAME": [f"{WIRE}.[Channel].&[{GB}]&[{LONDON}]&[{API}]"],
         "LEVEL_UNIQUE_NAME": [f"{WIRE}.[City]"], "TREE_OP": [tree_op]},
        {WIRE: data},
    )
    expected = [f"{WIRE}.[City].&[GB]&[London]"]
    if tree_op == "32":
        expected.insert(0, f"{WIRE}.[Country].&[GB]")
    assert [row["MEMBER_UNIQUE_NAME"] for row in rows] == expected
