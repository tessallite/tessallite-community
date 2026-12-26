"""Bug-9905: MDSCHEMA_MEMBERS honours the DIMENSION_UNIQUE_NAME it advertises.

MDSCHEMA_HIERARCHIES advertises grouped fields under shared group nodes
(``[Time]``, ``[Hierarchies]``, ``[Dimensions]``). A client that echoes the
advertised (dimension, hierarchy) pair back into MDSCHEMA_MEMBERS used to get
no members for the ``[Time]`` and ``[Hierarchies]`` groups, because the
dimension filter was taken as a real dimension name and matched nothing. Only
``[Dimensions]`` had the group-node fallback.
"""
from copy import deepcopy

import httpx
import pytest

from src.dax import mdschema, xmla_server
from src.dax.cube_model import (
    build_cube_dimensions,
    dimension_unique_name_for,
    hierarchy_unique_name_for,
)


def _cube():
    return build_cube_dimensions(
        [
            {"name": "account_type", "source_column_id": "c1"},
            {"name": "business_date", "is_time_dim": True, "time_grain": "day"},
            {"name": "Geography", "source_column_id": "places"},
        ],
        [
            {"id": "h1", "name": "Order Calendar", "dimension_kind": "time",
             "levels": [{"ordinal": 0, "name": "Year", "time_unit": "year"}]},
            {"id": "h2", "name": "Geography", "dimension_kind": "geo",
             "levels": [{"ordinal": 0, "name": "Country"},
                        {"ordinal": 1, "name": "City"}]},
        ],
    )


@pytest.fixture
def fetched(monkeypatch):
    calls: list[str] = []

    async def fake_flat(model_id, dimension_name, tenant_slug, jwt_token, *,
                        persona_id=None, limit=None):
        calls.append(dimension_name)
        return {"members": [{"name": "x"}], "levels": [dimension_name]}

    async def fake_hier(*, model_id, project_id, dimension, tenant_slug,
                        jwt_token, restrictions, persona_id=None):
        calls.append(dimension["name"])
        return {"members": [{"name": "2026"}], "levels": ["Year"]}

    monkeypatch.setattr(xmla_server, "get_dimension_members", fake_flat)
    monkeypatch.setattr(xmla_server, "_load_hierarchy_member_data", fake_hier)
    return calls


async def _load(cube, restrictions):
    return await xmla_server._load_discover_member_data(
        model_id="m1", project_id="p1", dimensions=cube, tenant_slug="acme",
        jwt_token="tok", restrictions=restrictions,
    )


@pytest.mark.asyncio
async def test_every_advertised_dimension_hierarchy_pair_resolves(fetched):
    """The contract the record asks for: feed every advertised
    (DIMENSION_UNIQUE_NAME, HIERARCHY_UNIQUE_NAME) pair back in and get that
    hierarchy's members."""
    cube = _cube()
    for d in cube:
        fetched.clear()
        result = await _load(cube, {
            "DIMENSION_UNIQUE_NAME": [dimension_unique_name_for(d)],
            "HIERARCHY_UNIQUE_NAME": [hierarchy_unique_name_for(d)],
        })
        assert fetched == [d["name"]], (dimension_unique_name_for(d), fetched)
        hierarchy = hierarchy_unique_name_for(d)
        assert set(result) == {hierarchy}
        rows = mdschema._rows_members("cube", [], cube, {
            "HIERARCHY_UNIQUE_NAME": [hierarchy],
        }, result)
        assert [row["MEMBER_KEY"] for row in rows if row["MEMBER_TYPE"] == "1"] == [
            "2026" if d["source"] == "hierarchy" else "x",
        ]


@pytest.mark.asyncio
async def test_time_group_browse_lists_the_time_fields_only(fetched):
    await _load(_cube(), {"DIMENSION_UNIQUE_NAME": ["[Time]"]})
    assert sorted(fetched) == ["Order Calendar", "business_date"]


@pytest.mark.asyncio
async def test_a_dimension_filter_naming_nothing_still_fetches_nothing(fetched):
    """Bug-6802 is kept: a node that does not exist owns no members."""
    await _load(_cube(), {"DIMENSION_UNIQUE_NAME": ["[Nowhere]"]})
    assert fetched == []


def _preview_cube():
    return build_cube_dimensions([], [
        {"id": f"h-{name}", "name": name, "dimension_kind": kind,
         "levels": [{"ordinal": 0, "name": "Root"},
                    {"ordinal": 1, "name": "Product"}]}
        for name, kind in [("ProductDomain", "entity"),
                           ("ProductDomain Extra", "entity"),
                           ("Order Calendar", "time")]
    ])


@pytest.fixture
def preview_calls(monkeypatch):
    calls = []

    async def preview(**kwargs):
        calls.append(kwargs)
        if kwargs["expand_level"] == 1:
            return {"members": [
                {"key_value": key, "caption": "Same caption", "level_name": "Product",
                 "parent_key": "R]east", "key_path": ["R]east", key]}
                for key in ("P2", "P1")
            ]}
        return {"members": [{"key_value": "R]east", "level_name": "Root"}]}

    monkeypatch.setattr(xmla_server, "get_hierarchy_preview", preview)
    return calls


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["ProductDomain", "ProductDomain Extra", "Order Calendar"])
@pytest.mark.parametrize("include_dimension", [False, True])
async def test_advertised_leaf_reaches_preview_and_preserves_wire_rows(
    preview_calls, name, include_dimension,
):
    """Bug-10994. Test escape: older routing guards stubbed the inner loader.
    Guard: real loader/rowset, advertised leaf ordinal and stable identities.
    Tier: T3; only the governed preview network I/O is substituted.
    """
    cube = _preview_cube()
    leaf = next(row for row in mdschema._rows_levels("cube", cube, {})
                if row["HIERARCHY_UNIQUE_NAME"] == hierarchy_unique_name_for(
                    next(d for d in cube if d["name"] == name))
                and row["LEVEL_NUMBER"] == "2")
    restrictions = {key: [leaf[key]] for key in (
        "HIERARCHY_UNIQUE_NAME", "LEVEL_UNIQUE_NAME",
    )}
    if include_dimension:
        restrictions["DIMENSION_UNIQUE_NAME"] = [leaf["DIMENSION_UNIQUE_NAME"]]
    original = deepcopy(restrictions)
    data = await xmla_server._load_discover_member_data(
        model_id="m1", project_id="p1", dimensions=cube, tenant_slug="acme",
        jwt_token="fixture-token", restrictions=restrictions, persona_id="allowed-persona",
    )
    assert len(preview_calls) == 1
    call = preview_calls[0]
    assert (call["hierarchy_id"], call["expand_level"]) == (f"h-{name}", 1)
    assert call["persona_id"] == "allowed-persona"
    assert call["jwt_token"] == "fixture-token"
    assert call["project_id"] == "p1"
    assert call["include_key_path"] is True
    assert call["include_level_counts"] is False
    assert set(data) == {leaf["HIERARCHY_UNIQUE_NAME"]}
    assert set(data[leaf["HIERARCHY_UNIQUE_NAME"]]["members_by_level"]) == {"1"}
    assert restrictions == original
    rows = mdschema._rows_members("cube", [], cube, restrictions, data)
    assert [row["MEMBER_KEY"] for row in rows] == ["P2", "P1"]
    assert [row["MEMBER_ORDINAL"] for row in rows] == ["0", "1"]
    assert [row["MEMBER_CAPTION"] for row in rows] == ["Same caption"] * 2
    assert [row["MEMBER_UNIQUE_NAME"] for row in rows] == [
        f'{leaf["LEVEL_UNIQUE_NAME"]}.&[R]]east]&[{key}]' for key in ("P2", "P1")
    ]
    assert all(row["LEVEL_UNIQUE_NAME"] == leaf["LEVEL_UNIQUE_NAME"]
               and row["LEVEL_NUMBER"] == "2" for row in rows)
    assert all(row["PARENT_UNIQUE_NAME"] ==
               f'{leaf["HIERARCHY_UNIQUE_NAME"]}.[Root].&[R]]east]' for row in rows)
    # The final filter still consumes the original wire grammar, not internal names.
    root_restrictions = {**restrictions, "LEVEL_UNIQUE_NAME": [
        f'{leaf["HIERARCHY_UNIQUE_NAME"]}.[Root]']}
    assert mdschema._rows_members("cube", [], cube, root_restrictions, data) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("tree_op", ["1", "8", "4"])
async def test_wire_member_drill_keeps_full_ancestor_path_and_tree_filter(monkeypatch, tree_op):
    cube = build_cube_dimensions([], [{
        "id": "h-geo", "name": "Geography", "dimension_kind": "geo",
        "levels": [{"ordinal": i, "name": name}
                   for i, name in enumerate(("Region", "Country", "City"))],
    }])
    hier = hierarchy_unique_name_for(cube[0])
    sibling = tree_op == "4"
    level = "City" if sibling else "Country"
    path = "&[EU]]west]&[GB]" + ("&[London]" if sibling else "")
    restrictions = {
        "HIERARCHY_UNIQUE_NAME": [hier], "LEVEL_UNIQUE_NAME": [f"{hier}.[{level}]"],
        "MEMBER_UNIQUE_NAME": [f"{hier}.[{level}].{path}"], "TREE_OP": [tree_op],
    }
    original = deepcopy(restrictions)
    calls = []

    async def preview(**kwargs):
        calls.append(kwargs)
        if kwargs["expand_level"] < 2:
            level, key = (("Region", "EU]west"), ("Country", "GB"))[kwargs["expand_level"]]
            return {"members": [{"key_value": key, "level_name": level}]}
        return {"members": [
            {"key_value": key, "caption": key, "level_name": "City",
             "parent_key": "GB", "key_path": ["EU]west", "GB", key]}
            for key in ("London", "Leeds")
        ]}

    monkeypatch.setattr(xmla_server, "get_hierarchy_preview", preview)
    data = await _load(cube, restrictions)
    assert calls[-1]["expand_level"] == 2
    assert calls[-1]["parent_key"] == "GB"
    assert calls[-1]["ancestor_keys"] == ["EU]west"]
    assert restrictions == original
    rows = mdschema._rows_members("cube", [], cube, restrictions, data)
    if tree_op == "8":
        assert [row["MEMBER_UNIQUE_NAME"] for row in rows] == [
            f"{hier}.[Country].&[EU]]west]&[GB]"]
        assert rows[0]["CHILDREN_CARDINALITY"] == "2"
    else:
        assert [row["MEMBER_UNIQUE_NAME"] for row in rows] == [
            f"{hier}.[City].&[EU]]west]&[GB]&[{key}]" for key in ("London", "Leeds")
        ]


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [403, 503])
async def test_advertised_leaf_preview_refusal_never_returns_members(monkeypatch, status):
    cube = _preview_cube()
    hier = hierarchy_unique_name_for(cube[0])
    restrictions = {"HIERARCHY_UNIQUE_NAME": [hier],
                    "LEVEL_UNIQUE_NAME": [f"{hier}.[Product]"]}
    calls = []

    async def refused(**kwargs):
        calls.append(kwargs)
        response = httpx.Response(status, request=httpx.Request("GET", "https://fixture.invalid"))
        response.raise_for_status()

    monkeypatch.setattr(xmla_server, "get_hierarchy_preview", refused)
    with pytest.raises(xmla_server.XmlaMetadataUnavailableError):
        await _load(cube, restrictions)
    assert len(calls) == 1
    assert calls[0]["expand_level"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("allowed", [False, True])
async def test_missing_or_unknown_hierarchy_never_dispatches_preview(preview_calls, allowed):
    cube = _preview_cube() if allowed else []
    hier = "[Hierarchies].[Unknown]" if allowed else "[Hierarchies].[ProductDomain]"
    data = await _load(cube, {"HIERARCHY_UNIQUE_NAME": [hier],
                             "LEVEL_UNIQUE_NAME": [f"{hier}.[Product]"]})
    assert preview_calls == []
    assert data == {}
