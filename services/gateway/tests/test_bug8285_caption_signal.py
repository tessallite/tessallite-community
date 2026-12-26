"""Bug-8285: member-caption end-to-end wiring on the gateway side.

Three seams are pinned here:
1. PRODUCER SIGNAL — ``_caption_dimension_names`` offers every dimension and
   hierarchy-level name; the router (owner) decides which carry a caption
   (Bug-10627: hierarchy levels with a display attribute only). The gateway no
   longer selects from a flat dimension's ``display_column_name``.
2. CONTRACT ALIGNMENT — the companion column name the consumer expects
   (``_member_caption_col``) uses the ``__caption`` suffix the router projects.
3. CONSUMER RENDER — ``_normalize_member_captions`` rewrites a member's caption to
   the display value looked up from the companion column, keeping the key as UName.
"""
from src.dax.member_uname import canonical_member_uname, member_key_identity
from src.dax.xmla_server import _caption_dimension_names
import pytest
from src.dax.mdx_execute import (
    _member_caption_col,
    _normalize_member_captions,
    caption_companion_columns,
    classify_result_columns,
    build_real_execute_response,
)


@pytest.mark.parametrize("axis", [0, 1])
@pytest.mark.parametrize("multiple", [False, True])
@pytest.mark.parametrize("captions,declared,expected", [
    (("North city", "South city"), True, ["North city", "South city"]),
    (("00123", "00123"), True, ["00123", "00123"]),
    ((None, "  "), True, ["10", "10"]),
    (("hidden north", "hidden south"), False, ["10", "10"]),
])
def test_rollup_captions_use_declared_row_companions(axis, multiple, captions, declared, expected):
    """Repeated child keys keep their own parent's returned caption and value.
    An absent declaration never turns a similarly named column into a label.
    """
    from defusedxml import ElementTree as ET
    from src.dax.subtotal_engine import (
        SubtotalHierarchy, SubtotalLevel, SUBTOTAL_GRAIN_KEY, SUBTOTAL_GRAIN_PREFIX,
    )

    h = SubtotalHierarchy(
        hierarchy_name="Geo", mdx_dim_name="Hierarchies", mdx_hier_name="Geo",
        levels=[SubtotalLevel("Country", 0, "country"), SubtotalLevel("City", 1, "city")],
        axis=axis, include_all=False, leaf_only=True,
    )
    rows = [
        {"country": parent, "city": 10, "city_label": caption, "Amount": amount,
         "other": "X", SUBTOTAL_GRAIN_PREFIX + "Other": 0,
         SUBTOTAL_GRAIN_PREFIX + "Geo": 1, SUBTOTAL_GRAIN_KEY: 1}
        for parent, caption, amount in [(1, captions[0], 7), (2, captions[1], 9)]
    ]
    other = SubtotalHierarchy(
        hierarchy_name="Other", mdx_dim_name="Dimensions", mdx_hier_name="other",
        levels=[SubtotalLevel("other", 0, "other")], axis=axis,
        include_all=False, leaf_only=True,
    )
    expression = "[Hierarchies].[Geo].[City].Members"
    if multiple:
        expression = f"CrossJoin({expression}, [Dimensions].[other].Members)"
    member_axis = f"{expression} ON {axis}"
    measure_axis = f"{{[Measures].[Amount]}} ON {1-axis}"
    xml = build_real_execute_response(
        mdx=f"SELECT {measure_axis}, {member_axis} FROM [demo]", catalog="demo",
        columns=["country", "city", *(["other"] if multiple else []),
                 *(["city_label"] if declared else []), "Amount"], rows=rows,
        measures_meta=[{"name": "Amount", "default_agg": "sum"}],
        dimensions_meta=[{"name": "country"}, {"name": "city"}, {"name": "other"}],
        caption_columns={"city": "city_label"} if declared else None,
        axis_format="TupleFormat",
        **({"subtotal_hierarchies": [h, other]} if multiple else {"subtotal_hierarchy": h}),
    )
    root = ET.fromstring(xml)
    ns = "{urn:schemas-microsoft-com:xml-analysis:mddataset}"
    members = root.findall(f".//{ns}Axis[@name='Axis{axis}']/{ns}Tuples/{ns}Tuple/{ns}Member")
    members = [member for member in members if member.attrib["Hierarchy"] == "[Hierarchies].[Geo]"]
    assert members, xml
    assert [m.findtext(ns + "Caption") for m in members] == expected
    assert [m.findtext(ns + "UName") for m in members] == [
        canonical_member_uname("[Hierarchies].[Geo]", "City", [1, 10], is_multi_level=True),
        canonical_member_uname("[Hierarchies].[Geo]", "City", [2, 10], is_multi_level=True),
    ]
    assert [float(c.findtext(ns + "Value")) for c in root.findall(f".//{ns}Cell")] == [7, 9]


@pytest.mark.parametrize("axis", [0, 1])
@pytest.mark.parametrize("rollup", [False, True])
@pytest.mark.parametrize("parents", [("N", "S"), (1, "1"), (True, "True")])
def test_member_captions_keep_the_full_ancestor_identity(axis, rollup, parents):
    """Bug-12484: captions and cells share the complete typed ancestor identity."""
    from modely_excel_support import parse_dataset
    from src.dax.subtotal_engine import SubtotalHierarchy, SubtotalLevel, SUBTOTAL_LEVEL_KEY

    dims = [{"name": "country", "source_column_id": "country-id"},
            {"name": "city", "source_column_id": "city-id"}]
    hierarchy = {"name": "city", "levels": [
        {"name": name, "ordinal": i,
         "key_attribute": {"id": name + "-id", "source": "physical_column"}}
        for i, name in enumerate(("country", "city"))
    ]}
    rows = [{"country": country, "city": "10", "city_label": caption, "Amount": value,
             **({SUBTOTAL_LEVEL_KEY: 1} if rollup else {})}
            for country, caption, value in [(parents[0], "North city", 7), (parents[1], "South city", 9)]]
    h = SubtotalHierarchy(
        hierarchy_name="city", mdx_dim_name="city", mdx_hier_name="city",
        levels=[SubtotalLevel("country", 0, "country"), SubtotalLevel("city", 1, "city")],
        axis=axis, include_all=False, leaf_only=True,
    )
    columns = ["country", "city", "city_label", "Amount"]
    captions = {"city": "city_label"}
    data = parse_dataset(build_real_execute_response(
        mdx=f"SELECT {{[Measures].[Amount]}} ON {1-axis}, [city].[city].[city].Members ON {axis} FROM [demo]",
        catalog="demo", columns=columns, rows=rows,
        measures_meta=[{"name": "Amount", "default_agg": "sum"}], dimensions_meta=dims,
        hierarchy_defs=[hierarchy], caption_columns=captions, axis_format="TupleFormat",
        **({"subtotal_hierarchy": h} if rollup else {}),
    ))
    assert data.fault is None
    assert data.captions(f"Axis{axis}") == [("North city",), ("South city",)]
    assert data.unames(f"Axis{axis}") == [
        (canonical_member_uname("[Hierarchies].[city]", "city", [parent, "10"], is_multi_level=True),)
        for parent in parents
    ]
    assert [float(data.cells[i]) for i in range(2)] == [7, 9]


@pytest.mark.parametrize("axis", [0, 1])
@pytest.mark.parametrize("multiple", [False, True])
def test_rollup_conflicting_captions_for_one_key_fail_loudly(axis, multiple):
    """One member key with two captions must raise instead of dropping part of the member's amount."""
    from src.dax.subtotal_engine import (
        SubtotalHierarchy, SubtotalLevel, SUBTOTAL_GRAIN_KEY, SUBTOTAL_GRAIN_PREFIX,
    )

    h = SubtotalHierarchy(
        hierarchy_name="Geo", mdx_dim_name="Hierarchies", mdx_hier_name="Geo",
        levels=[SubtotalLevel("Country", 0, "country"), SubtotalLevel("City", 1, "city")],
        axis=axis, include_all=False, leaf_only=True,
    )
    rows = [
        {"country": 10, "country_label": caption, "Amount": amount,
         "other": "X", SUBTOTAL_GRAIN_PREFIX + "Other": 0,
         SUBTOTAL_GRAIN_PREFIX + "Geo": 0, SUBTOTAL_GRAIN_KEY: 0}
        for caption, amount in [("North", 7), ("Northern Region", 9)]
    ]
    other = SubtotalHierarchy(
        hierarchy_name="Other", mdx_dim_name="Dimensions", mdx_hier_name="other",
        levels=[SubtotalLevel("other", 0, "other")], axis=axis,
        include_all=False, leaf_only=True,
    )
    expression = "[Hierarchies].[Geo].[Country].Members"
    if multiple:
        expression = f"CrossJoin({expression}, [Dimensions].[other].Members)"
    member_axis = f"{expression} ON {axis}"
    measure_axis = f"{{[Measures].[Amount]}} ON {1-axis}"
    with pytest.raises(ValueError, match="Conflicting"):
        build_real_execute_response(
            mdx=f"SELECT {measure_axis}, {member_axis} FROM [demo]", catalog="demo",
            columns=["country", *(["other"] if multiple else []), "country_label", "Amount"],
            rows=rows,
            measures_meta=[{"name": "Amount", "default_agg": "sum"}],
            dimensions_meta=[{"name": "country"}, {"name": "other"}],
            caption_columns={"country": "country_label"},
            axis_format="TupleFormat",
            **({"subtotal_hierarchies": [h, other]} if multiple else {"subtotal_hierarchy": h}),
        )



def test_caption_dimension_names_offers_every_dimension_and_level():
    dims = [
        {"name": "product_code", "display_column_name": "product_name"},
        {"name": "region_code", "display_column_name": None},
        {"name": "", "display_column_name": "whatever"},               # no name
    ]
    hierarchies = [{
        "name": "Geo",
        "levels": [{"name": "Country", "ordinal": 0,
                    "key_attribute": {"id": "c-country", "source": "physical_column"}}],
    }]
    # The display column plays no part: the router decides from the deployed
    # hierarchy-level display attributes.
    assert _caption_dimension_names(dims) == ["product_code", "region_code"]
    assert _caption_dimension_names(dims, hierarchies) == [
        "Country", "Geo.Country", "product_code", "region_code",
    ]


def test_consumer_follows_the_router_companion_not_the_display_column():
    dims = [{"name": "product_code", "display_column_name": "product_name"},
            {"name": "Country"}]
    # Flat product_code: the router returned no companion, so nothing is skipped
    # or captioned even though the metadata still names a display column.
    columns = ["product_code", "Country", "Country__caption", "Amount"]
    rows = [{"product_code": "P1", "Country": "FR", "Country__caption": "France", "Amount": 1}]
    declared = {"Country": "Country__caption"}  # ExecuteResponse.caption_columns
    assert caption_companion_columns(columns, declared) == {"Country": "Country__caption"}
    dim_cols, measure_cols = classify_result_columns(
        columns, rows, [{"name": "Amount"}], dims, declared,
    )
    assert dim_cols == ["product_code", "Country"]
    assert measure_cols == ["Amount"]


def test_a_dimension_named_like_a_companion_is_not_a_companion():
    assert caption_companion_columns(["x", "x__caption"], None) == {}


def test_a_measure_named_like_a_companion_stays_a_measure():
    """Bug-10652: the router declares its captions; a measure named
    ``product__caption`` next to dimension ``product`` is not one."""
    columns = ["product", "product__caption"]
    rows = [{"product": "P1", "product__caption": 7}]
    assert caption_companion_columns(columns, None) == {}
    dim_cols, measure_cols = classify_result_columns(
        columns, rows, [{"name": "product__caption"}], [{"name": "product"}], None,
    )
    assert dim_cols == ["product"]
    assert measure_cols == ["product__caption"]


def test_caption_dimension_names_empty_inputs():
    assert _caption_dimension_names(None) == []
    assert _caption_dimension_names([]) == []


@pytest.mark.parametrize("caption, expected", [(None, "P1"), ("", "P1"), ("  ", "P1"), ("Product", "Product"), ("0", "0")])
def test_empty_member_caption_falls_back_to_key_bug10632(caption, expected):
    member = {"hierarchy": "[Product]", "lname": "[Product].[Code]", "key": "P1", "caption": "P1"}
    _normalize_member_captions([member], {}, {"Code": {member_key_identity("P1"): caption}})
    assert member["caption"] == expected
    assert member["key"] == "P1"


def test_companion_column_name_matches_router_suffix():
    # The router projects "<dim>__caption"; the consumer must build the same name.
    assert _member_caption_col("product_code") == "product_code__caption"


@pytest.mark.parametrize("axis", [0, 1])
@pytest.mark.parametrize("multiple", [False, True])
@pytest.mark.parametrize("caption, declared, expected", [
    ("Widget", True, "Widget"), (None, True, "P1"),
    ("", True, "P1"), ("  ", True, "P1"), ("0", True, "0"),
    ("Restricted", False, "P1"),
])
def test_rollup_captions_follow_router_declarations(axis, multiple, caption, declared, expected):
    """Bug-6659/10632: the final rollup renderer preserves captions and cell keys."""
    from decimal import Decimal
    from xml.etree import ElementTree as ET
    from src.dax.mdx_execute import build_real_execute_response
    from src.dax.subtotal_engine import (
        SubtotalHierarchy, SubtotalLevel, SUBTOTAL_GRAIN_KEY, SUBTOTAL_GRAIN_PREFIX,
    )

    hierarchy = SubtotalHierarchy(
        hierarchy_name="Product", mdx_dim_name="Product", mdx_hier_name="Product",
        levels=[SubtotalLevel(name="Region", ordinal=0, dim_name="region"),
                SubtotalLevel(name="Code", ordinal=1, dim_name="product")], axis=axis,
    )
    peer = SubtotalHierarchy(
        hierarchy_name="Channel", mdx_dim_name="Channel", mdx_hier_name="Channel",
        levels=[SubtotalLevel(name="Channel", ordinal=0, dim_name="channel")], axis=axis,
    )
    row = {"region": "EU", "product": "P1", "channel": "Online", "Amount": 3,
           SUBTOTAL_GRAIN_KEY: 1, SUBTOTAL_GRAIN_PREFIX + "Product": 1,
           SUBTOTAL_GRAIN_PREFIX + "Channel": 0}
    columns = ["region", "product", "channel", "Amount"] if multiple else ["region", "product", "Amount"]
    if declared:
        row["product__caption"] = caption
        columns.append("product__caption")
    dims = [{"name": name} for name in ("region", "product", "channel")]
    members = "[Product].[Product].[Code].Members"
    if multiple:
        members = f"CrossJoin({members}, [Channel].[Channel].Members)"
    measure = "{[Measures].[Amount]}"
    mdx = f"SELECT {members if axis == 0 else measure} ON 0, {measure if axis == 0 else members} ON 1 FROM [demo]"
    response = build_real_execute_response(
        mdx, "demo", columns, [row], measures_meta=[{"name": "Amount"}],
        dimensions_meta=dims, axis_format="tupleformat",
        subtotal_hierarchy=None if multiple else hierarchy,
        subtotal_hierarchies=[hierarchy, peer] if multiple else None,
        caption_columns={"product": "product__caption"} if declared else {},
    )
    root = ET.fromstring(response)
    ns = "{urn:schemas-microsoft-com:xml-analysis:mddataset}"
    product = next(m for m in root.iter(ns + "Member") if m.get("Hierarchy") == "[Product].[Product]")
    assert product.findtext(ns + "Caption") == expected
    assert "&[P1]" in product.findtext(ns + "UName")
    assert [Decimal(c.findtext(ns + "Value")) for c in root.iter(ns + "Cell")] == [Decimal(3)]


@pytest.mark.parametrize("canonical", [False, True])
def test_normalize_member_captions_renders_display_value(canonical):
    members = [
        {"hierarchy": "[product_code]", "lname": "[product_code].[product_code]",
         "uname": "[product_code].[product_code].[P001]", "key": "P001", "caption": "P001"},
        {"hierarchy": "[product_code]", "lname": "[product_code].[product_code]",
         "uname": "[product_code].[product_code].[P002]", "key": "P002", "caption": "P002"},
    ]
    lookup = {"product_code": {member_key_identity("P001"): "Premium Card", member_key_identity("P002"): "Debit Card"}}
    if canonical:
        lookup = {member["uname"]: label for member, label in zip(members, ["Premium Card", "Debit Card"])}
    _normalize_member_captions(members, {}, lookup)
    # Caption became the friendly display value; the key (UName) is unchanged.
    assert members[0]["caption"] == "Premium Card"
    assert members[0]["key"] == "P001"
    assert members[1]["caption"] == "Debit Card"


def test_normalize_member_captions_missing_lookup_keeps_key():
    members = [
        {"hierarchy": "[product_code]", "lname": "[product_code].[product_code]",
         "uname": "[product_code].[product_code].[P999]", "key": "P999", "caption": "P999"},
    ]
    lookup = {"product_code": {member_key_identity("P001"): "Premium Card"}}
    _normalize_member_captions(members, {}, lookup)
    # An unmapped member keeps its key caption (no crash, no blank).
    assert members[0]["caption"] == "P999"


@pytest.mark.parametrize("caption", ["K", "\t", "\r\n", "\u00a0", "\u2003"])
def test_equivalent_fallback_captions_do_not_conflict(caption):
    from modely_excel_support import parse_dataset

    # Redundant copies of the same already-aggregated cell must describe the
    # same displayed member. The source owns the sum; the gateway keeps 30.
    rows = [{"product_code": "K", "product_label": label, "Amount": 30}
            for label in (None, caption)]
    data = parse_dataset(build_real_execute_response(
        mdx="SELECT {[Measures].[Amount]} ON 0, [product_code].[product_code].Members ON 1 FROM [demo]",
        catalog="demo", columns=["product_code", "product_label", "Amount"], rows=rows,
        measures_meta=[{"name": "Amount", "default_agg": "sum"}],
        dimensions_meta=[{"name": "product_code"}],
        caption_columns={"product_code": "product_label"}, axis_format="TupleFormat",
    ))
    assert data.fault is None
    assert data.unames("Axis1") == [("[Dimensions].[product_code].[K]",)]
    assert [float(value) for value in data.cells.values()] == [30]
    assert data.axes["Axis1"][0][0]["Caption"] == "K"


@pytest.mark.parametrize("axis", [0, 1])
@pytest.mark.parametrize("multiple", [False, True])
@pytest.mark.parametrize("padded", [False, True])
def test_subtotal_coordinates_do_not_supply_blank_child_captions(axis, multiple, padded):
    """Bug-11990: a real NULL child differs from a rolled-up City coordinate."""
    from modely_excel_support import parse_dataset
    from src.dax.subtotal_engine import (
        SubtotalHierarchy, SubtotalLevel, SUBTOTAL_GRAIN_KEY, SUBTOTAL_GRAIN_PREFIX, SUBTOTAL_LEVEL_KEY,
    )

    dims = [{"name": name, "source_column_id": name + "-id"} for name in ("country", "city", "other")]
    definition = {"name": "Geo", "levels": [
        {"name": name.title(), "ordinal": ordinal,
         "key_attribute": {"id": name + "-id", "source": "physical_column"}}
        for ordinal, name in enumerate(("country", "city"))
    ]}
    hierarchy = SubtotalHierarchy("Geo", "Geo", "Geo", [
        SubtotalLevel("Country", 0, "country"), SubtotalLevel("City", 1, "city")], axis=axis)
    other = SubtotalHierarchy("other", "other", "other", [SubtotalLevel("other", 0, "other")], axis=axis)
    rows = []
    for grain in (-1, 0, 1):
        row = {"Amount": 80, "city_label": "Unknown city" if grain == 1 else None,
               SUBTOTAL_GRAIN_KEY: grain, SUBTOTAL_LEVEL_KEY: "detail" if grain == 1 else str(grain)}
        if padded or grain >= 0:
            row["country"] = "GB" if grain >= 0 else None
        if padded or grain == 1:
            row["city"] = None
        if multiple:
            row.update({"other": "X", SUBTOTAL_GRAIN_PREFIX + "Geo": grain,
                        SUBTOTAL_GRAIN_PREFIX + "other": 0})
        rows.append(row)
    members = "[Geo].[Geo].Members"
    if multiple:
        members = f"CrossJoin({members}, [other].[other].Members)"
    data = parse_dataset(build_real_execute_response(
        mdx=f"SELECT {{[Measures].[Amount]}} ON {1-axis}, {members} ON {axis} FROM [demo]",
        catalog="demo", columns=["country", "city", *(["other"] if multiple else []), "city_label", "Amount"],
        rows=rows, measures_meta=[{"name": "Amount", "default_agg": "sum"}], dimensions_meta=dims,
        hierarchy_defs=[definition], caption_columns={"city": "city_label"}, axis_format="TupleFormat",
        **({"subtotal_hierarchies": [hierarchy, other]} if multiple else {"subtotal_hierarchy": hierarchy}),
    ))
    assert data.fault is None, data.fault
    members = [position[0] for position in data.axes[f"Axis{axis}"]]
    assert [member["UName"] for member in members] == [
        "[Hierarchies].[Geo].[All]", "[Hierarchies].[Geo].[Country].&[GB]",
        canonical_member_uname("[Hierarchies].[Geo]", "City", ["GB", None], is_multi_level=True),
    ]
    assert members[2]["Caption"] == "Unknown city"
    assert [float(data.cells[index]) for index in range(3)] == [80, 80, 80]
