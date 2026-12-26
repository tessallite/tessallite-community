"""Bug-8377: member captions reach hierarchy-aliased pivots and restored members.

A captioned dimension (Bug-10627: the key of a hierarchy level with a display
attribute; the router decides) comes back with a companion ``<dim>__caption``
column. Two paths lost it, so Excel showed raw keys:

1. the hierarchy-alias step renamed the dimension column but not its caption
   companion;
2. members restored on a plain (no NON EMPTY) axis carried no caption.

The gateway follows the companion the router returned; it never reads a flat
dimension's ``display_column_name`` (owner decision 2026-10-01).
"""
import pytest

from modely_excel_support import FactRouter, execute, install_modely, parse_dataset

from src.dax import xmla_server
from src.dax.xmla_server import (
    _alias_result_dimensions_for_hierarchy_axes,
    _restore_empty_axis_members,
)


def test_alias_carries_the_caption_companion():
    columns, rows, dims, captions = _alias_result_dimensions_for_hierarchy_axes(
        columns=["product_code", "product_code__caption", "Amount"],
        rows=[{"product_code": "P1", "product_code__caption": "Widget", "Amount": 3}],
        dimensions_meta=[{"name": "product_code"}],
        alias_to_source={"Product Hierarchy": "product_code"},
        caption_columns={"product_code": "product_code__caption"},  # router-declared
    )
    assert columns == ["Product Hierarchy", "Product Hierarchy__caption", "Amount"]
    assert rows[0]["Product Hierarchy__caption"] == "Widget"
    assert captions["Product Hierarchy"] == "Product Hierarchy__caption"
    assert next(d for d in dims if d["name"] == "Product Hierarchy") == {
        "name": "Product Hierarchy",
    }


def test_alias_of_a_dimension_without_captions_is_unchanged():
    _, rows, dims, _ = _alias_result_dimensions_for_hierarchy_axes(
        columns=["region"],
        rows=[{"region": "EU"}],
        dimensions_meta=[{"name": "region"}],
        alias_to_source={"Geo": "region"},
    )
    assert "Geo__caption" not in rows[0]
    assert next(d for d in dims if d["name"] == "Geo") == {"name": "Geo"}


def test_alias_captions_reserve_output_alias_and_unselected_measure_names():
    from src.dax.mdx_execute import classify_result_columns

    columns, rows, dims, captions = _alias_result_dimensions_for_hierarchy_axes(
        columns=["key", "label", "Geo__caption", "Geo__caption_3"],
        rows=[{"key": "EU", "label": "Europe", "Geo__caption": 17, "Geo__caption_3": "Q"}],
        dimensions_meta=[{"name": "key"}, {"name": "Geo__caption_3"}],
        measures_meta=[{"name": "Geo__caption"}, {"name": "Geo__caption_2"}],
        alias_to_source={"Geo": "key", "Geo__caption_4": "key"},
        caption_columns={"key": "label"},
    )
    assert captions["Geo"] == "Geo__caption_5"
    assert len(columns) == len(set(columns))
    assert rows[0]["Geo__caption"] == 17
    assert rows[0][captions["Geo"]] == "Europe"
    dimensions, measures = classify_result_columns(
        columns, rows, [{"name": "Geo__caption"}], dims, captions,
    )
    assert measures == ["Geo__caption"]
    assert dimensions == ["Geo", "Geo__caption_4", "Geo__caption_3"]


@pytest.mark.asyncio
async def test_execute_hierarchy_caption_alias_preserves_colliding_measures(monkeypatch):
    """Bug-12483: the merged Execute keeps peer normalization on its current context."""
    measure = "GeoHierarchy__caption"
    reserved_measure = "GeoHierarchy__caption_2"
    measures = [{"name": name, "default_agg": "sum"}
                for name in (measure, reserved_measure, "Amount")]

    async def router(**kwargs):
        return {
            "columns": ["region", "region_label", measure, "Amount"],
            "rows": [{"region": "EU", "region_label": "Europe", measure: 17, "Amount": 3}],
            "caption_columns": {"region": "region_label"},
        }

    install_modely(monkeypatch, router, measures=measures, dimensions=[
        {"name": "region", "source_column_id": "region-id"},
    ])

    async def hierarchies(*args, **kwargs):
        return [{"id": "geo-id", "name": "GeoHierarchy", "levels": [
            {"name": "GeoHierarchy", "ordinal": 0,
             "key_attribute": {"id": "region-id", "source": "physical_column"}},
            {"name": "City", "ordinal": 1,
             "key_attribute": {"id": "city-id", "source": "physical_column"}},
        ]}]

    monkeypatch.setattr(xmla_server, "get_model_hierarchies", hierarchies)
    data = parse_dataset(await execute(
        f"SELECT {{[Measures].[{measure}],[Measures].[Amount]}} ON 0, "
        "NON EMPTY [GeoHierarchy].[GeoHierarchy].[GeoHierarchy].Members ON 1 FROM [modely]"
    ))
    assert data.fault is None, data.fault
    assert data.captions("Axis1") == [("Europe",)]
    assert [float(data.cells[i]) for i in range(2)] == [17, 3]


@pytest.mark.asyncio
@pytest.mark.parametrize("member_axis", [0, 1])
@pytest.mark.parametrize("crossjoin", [False, True])
@pytest.mark.parametrize("collision", [False, True])
async def test_each_execute_result_keeps_its_own_caption_bindings(monkeypatch, member_axis, crossjoin, collision):
    """Bug-12021: context-query caption aliases describe only that result."""
    measure = "country__caption" if collision else "Amount"
    observed = []

    async def router(**kwargs):
        has_measure = "SUM(" in kwargs["sql"]
        row = {name: value for name, value in (("country", "GB"), ("year", 2026))
               if f'"{name}"' in kwargs["sql"]}
        if has_measure:
            row[measure] = 80
        captions = {}
        if "country" in row:
            companion = "country__caption_2" if collision and has_measure else "country__caption"
            row[companion] = "United Kingdom"
            captions["country"] = companion
        observed.append((has_measure, dict(captions)))
        return {"columns": list(row), "rows": [row], "caption_columns": captions, "truncated": False,
                "executed_deployed_version_id": "version-1", "executed_deploy_epoch": 1}

    install_modely(monkeypatch, router, measures=[{"name": measure, "default_agg": "sum"}], dimensions=[
        {"name": "country", "source_column_id": "country-id"}, {"name": "year"},
    ])

    async def hierarchies(*_args, **_kwargs):
        return [{"id": "geo-id", "name": "Geo", "levels": [
            {"name": "Country", "ordinal": 0, "key_attribute": {"id": "country-id", "source": "physical_column"}},
            {"name": "City", "ordinal": 1, "key_attribute": {"id": "city-id", "source": "physical_column"}},
        ]}]

    monkeypatch.setattr(xmla_server, "get_model_hierarchies", hierarchies)
    members = "[Hierarchies].[Geo].[Country].Members"
    if crossjoin:
        members = f"CrossJoin({members}, [Dimensions].[year].Members)"
    data = parse_dataset(await execute(
        f"SELECT {{[Measures].[{measure}]}} ON {1-member_axis}, NON EMPTY {members} ON {member_axis} FROM [modely]"))
    assert data.fault is None, data.fault
    assert data.captions(f"Axis{member_axis}") == [("United Kingdom", "2026") if crossjoin else ("United Kingdom",)]
    assert float(data.cells[0]) == 80
    if crossjoin and collision:
        assert (True, {"country": "country__caption_2"}) in observed
        assert (False, {"country": "country__caption"}) in observed


@pytest.mark.asyncio
async def test_restored_members_get_their_catalogue_caption():
    mdx = (
        "SELECT {[Measures].[Amount]} ON COLUMNS, "
        "{[product_code].[product_code].[product_code].Members} ON ROWS FROM [demo]"
    )

    async def member_domain(dim, _key_dims, _filters):
        return {"rows": [{dim: "P1", "label": "Widget"}, {dim: "P2", "label": "Gadget"}],
                "caption_columns": {dim: "label"}}

    out = await _restore_empty_axis_members(
        read_member_domain=member_domain,
        dax_statement=mdx,
        columns=["product_code", "product_code__caption", "Amount"],
        rows=[{"product_code": "P1", "product_code__caption": "Widget", "Amount": 3}],
        dimensions_meta=[{"name": "product_code"}],
        measures_meta=[{"name": "Amount", "default_agg": "sum"}],
        dim_names={"product_code"},
        hierarchy_level_dim_map={},
        hierarchy_default_dim_map={},
        model_id="m1", tenant_slug="demo", jwt_token="tok",
        caption_columns={"product_code": "product_code__caption"},  # router-declared
    )
    restored = next(r for r in out if r["product_code"] == "P2")
    assert restored["product_code__caption"] == "Gadget"
    assert restored["Amount"] is None


@pytest.mark.asyncio
async def test_restored_members_of_an_uncaptioned_dimension_keep_their_key():
    """Bug-10627: no companion from the router means no caption, even when the
    catalogue carries one and the metadata still names a display column."""
    mdx = (
        "SELECT {[Measures].[Amount]} ON COLUMNS, "
        "{[product_code].[product_code].[product_code].Members} ON ROWS FROM [demo]"
    )

    async def member_domain(dim, _key_dims, _filters):
        return {"rows": [{dim: "P1", "label": "Widget"}, {dim: "P2", "label": "Gadget"}],
                "caption_columns": {dim: "label"}}

    out = await _restore_empty_axis_members(
        read_member_domain=member_domain,
        dax_statement=mdx,
        columns=["product_code", "Amount"],
        rows=[{"product_code": "P1", "Amount": 3}],
        dimensions_meta=[{"name": "product_code", "display_column_name": "product_name"}],
        measures_meta=[{"name": "Amount", "default_agg": "sum"}],
        dim_names={"product_code"},
        hierarchy_level_dim_map={},
        hierarchy_default_dim_map={},
        model_id="m1", tenant_slug="demo", jwt_token="tok",
    )
    restored = next(r for r in out if r["product_code"] == "P2")
    assert "product_code__caption" not in restored


@pytest.mark.asyncio
@pytest.mark.parametrize("member_axis", [0, 1])
@pytest.mark.parametrize("selection,measure_slicer", [
    ("group", False), ("group", True), ("group_and_details", False),
    ("group_and_details", True), ("empty_member", True),
])
@pytest.mark.parametrize("conflicting_source", [False, True])
async def test_synthetic_cells_preserve_independent_member_captions(monkeypatch, member_axis, selection, measure_slicer, conflicting_source):
    """Bug-12035/12037: groups retain captions and identity with either measure location."""
    router = FactRouter([{"region": "E", "country": "FR", "Amount": 10.0},
                         {"region": "W", "country": "FR", "Amount": 20.0}])
    install_modely(monkeypatch, router, measures=[{"name": "Amount", "default_agg": "sum"}],
                   dimensions=[{"name": "region"}, {"name": "country", "source_column_id": "country-id"}])

    async def hierarchies(*_args, **_kwargs):
        return [{"id": "geo-id", "name": "Geo", "levels": [
            {"name": "Country", "ordinal": 0, "key_attribute": {"id": "country-id", "source": "physical_column"}},
            {"name": "City", "ordinal": 1, "key_attribute": {"id": "city-id", "source": "physical_column"}},
        ]}]

    async def caption_router(**kwargs):
        result = await router(**kwargs)
        if selection == "empty_member" and result["columns"] == ["region"]:
            result["rows"].insert(1, {"region": "N"})
        if "country" in result["columns"]:
            result["columns"].append("country_label")
            for row in result["rows"]:
                row["country_label"] = "Contradictory label" if conflicting_source and row.get("region") == "W" else "France"
            result["caption_columns"] = {"country": "country_label"}
        return {**result, "executed_deployed_version_id": "version-1", "executed_deploy_epoch": 1}

    monkeypatch.setattr(xmla_server, "get_model_hierarchies", hierarchies)
    monkeypatch.setattr(xmla_server, "execute_query", caption_router)
    prefix = ""
    region = "[region].[region].Members"
    if selection != "empty_member":
        prefix = "WITH MEMBER [region].[region].[Both] AS 'Aggregate({[region].[region].&[E], [region].[region].&[W]})' "
        region = ("{[region].[region].Members, [region].[region].[Both]}" if selection == "group_and_details"
                  else "{[region].[region].[Both]}")
    statement = (prefix + f"SELECT {region} ON {member_axis}, [Geo].[Geo].[Country].Members ON {1-member_axis} "
                 "FROM [modely] WHERE ([Measures].[Amount])")
    if measure_slicer:
        data = parse_dataset(await execute(statement))
    else:
        data = parse_dataset(await execute(
            prefix + f"SELECT {{[Measures].[Amount]}} ON {1-member_axis}, "
            f"CrossJoin({region}, [Geo].[Geo].[Country].Members) ON {member_axis} FROM [modely]"))
    if conflicting_source:
        assert data.fault and "Conflicting captions" in data.fault
        assert data.cells == {}
        return
    assert data.fault is None, data.fault
    caption_positions = data.captions(f"Axis{1-member_axis}") if measure_slicer else [position[1:] for position in data.captions(f"Axis{member_axis}")]
    assert caption_positions and set(caption_positions) == {("France",)}
    expected = {"Both": 30} if selection == "group" else {"E": 10, "W": 20, "Both": 30} if selection == "group_and_details" else {"E": 10, "N": None, "W": 20}
    assert {captions[0]: float(data.cells[index]) if data.cells.get(index) is not None else None
            for index, captions in enumerate(data.captions(f"Axis{member_axis}"))} == expected
