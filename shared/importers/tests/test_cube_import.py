"""Tests for Cube.dev YAML parser and mapper."""
import textwrap

import pytest
from sqlglot.executor import execute

from shared.db.models import ModelColumn, ModelTable
from shared.importers.cube_parser import CubeParseError, parse_cube_yaml, parse_cube_project
from shared.importers.cube_mapper import map_cube_to_tessallite
from shared.semantic.uda_validation import ProposedAttribute, validate_uda_expression


def _details(warnings):
    return [warning.detail for warning in warnings]


SAMPLE_CUBE_YAML = textwrap.dedent("""\
    cubes:
      - name: orders
        sql_table: public.orders
        title: Orders
        description: One row per order
        measures:
          - name: count
            type: count
          - name: total_amount
            sql: amount
            type: sum
            title: Total Amount
            description: Sum of order amounts
            format: currency
          - name: avg_amount
            sql: amount
            type: avg
        dimensions:
          - name: id
            sql: id
            type: number
            primary_key: true
          - name: status
            sql: status
            type: string
            title: Order Status
          - name: created_at
            sql: created_at
            type: time
            title: Created At
        joins:
          - name: users
            sql: "{CUBE}.user_id = {users}.id"
            relationship: many_to_one
        segments:
          - name: completed
            sql: "{CUBE}.status = 'completed'"
            title: Completed Orders
        hierarchies:
          - name: time_hierarchy
            title: Time
            levels:
              - created_at
""")


def test_cube_mapper_uses_format_tokens_and_warns_when_no_token_matches():
    parsed = parse_cube_yaml(textwrap.dedent("""\
        cubes:
          - name: orders
            sql_table: public.orders
            measures:
              - name: amount
                sql: amount
                type: sum
                format: '$#,##0.00'
              - name: weight
                sql: weight
                type: sum
                format: '0.0 "kg"'
    """))
    result = map_cube_to_tessallite(parsed)
    by_name = {row["name"]: row for row in result.bundle["models"][0]["measures"]}
    # Bug-13363: a currency pattern has no identical token (the currency token
    # renders in the model's own currency), so it is dropped with a warning.
    assert by_name["amount"]["format"] is None
    assert by_name["weight"]["format"] is None
    assert [(warning.code, warning.element, warning.params["format"])
            for warning in result.warnings if warning.code == "cube.format_unmapped"] == [
        ("cube.format_unmapped", "amount", "$#,##0.00"),
        ("cube.format_unmapped", "weight", '0.0 "kg"'),
    ]


def test_cube_measure_format_that_is_not_text_is_a_parse_error():
    """Bug-13363: 'format: 2' is refused when the file is read, not as a server error later."""
    with pytest.raises(CubeParseError) as refused:
        parse_cube_yaml(textwrap.dedent("""\
            cubes:
              - name: orders
                sql_table: public.orders
                measures:
                  - name: amount
                    sql: amount
                    type: sum
                    format: 2
        """))
    assert any("format must be text" in error for error in refused.value.errors)

class TestCubeParser:
    @pytest.mark.parametrize("content, path", [
        ("cubes: null", "cubes"),
        ("cubes: [false]", "cubes[0]"),
        ("cubes: [{name: orders, measures: [false]}]", "cubes[0].measures[0]"),
        ("cubes: [{name: orders, dimensions: null}]", "cubes[0].dimensions"),
        ("cubes: [{name: orders, hierarchies: [{levels: [false]}]}]", "hierarchies[0].levels[0]"),
    ])
    def test_wrong_collection_shapes_name_the_field(self, content, path):
        with pytest.raises(CubeParseError) as refused:
            parse_cube_yaml(content, filename="orders.yml")
        assert any("orders.yml" in error and path in error for error in refused.value.errors)

    def test_archive_warns_about_a_malformed_member_and_keeps_valid_cubes(self):
        parsed = parse_cube_project({
            "invalid.yml": "cubes: [{name: bad, measures: [false]}]",
            "valid.yml": SAMPLE_CUBE_YAML,
        })
        assert [cube.name for cube in parsed.cubes] == ["orders"]
        warning, = parsed.warnings
        assert warning.code == "cube.file_skipped"
        assert warning.params["file"] == "invalid.yml"
        assert "measures[0] must be a mapping" in warning.params["reason"]

    def test_parse_basic_yaml(self):
        result = parse_cube_yaml(SAMPLE_CUBE_YAML)
        assert len(result.cubes) == 1
        cube = result.cubes[0]
        assert cube.name == "orders"
        assert cube.sql_table == "public.orders"
        assert cube.title == "Orders"

    def test_measures_parsed(self):
        result = parse_cube_yaml(SAMPLE_CUBE_YAML)
        cube = result.cubes[0]
        assert len(cube.measures) == 3
        m_names = {m.name for m in cube.measures}
        assert m_names == {"count", "total_amount", "avg_amount"}
        total = next(m for m in cube.measures if m.name == "total_amount")
        assert total.measure_type == "sum"
        assert total.format == "currency"

    def test_dimensions_parsed(self):
        result = parse_cube_yaml(SAMPLE_CUBE_YAML)
        cube = result.cubes[0]
        assert len(cube.dimensions) == 3
        status = next(d for d in cube.dimensions if d.name == "status")
        assert status.dim_type == "string"
        assert status.title == "Order Status"
        pk = next(d for d in cube.dimensions if d.name == "id")
        assert pk.primary_key is True

    def test_joins_parsed(self):
        result = parse_cube_yaml(SAMPLE_CUBE_YAML)
        cube = result.cubes[0]
        assert len(cube.joins) == 1
        assert cube.joins[0].name == "users"
        assert cube.joins[0].relationship == "many_to_one"

    def test_segments_parsed(self):
        result = parse_cube_yaml(SAMPLE_CUBE_YAML)
        cube = result.cubes[0]
        assert len(cube.segments) == 1
        assert cube.segments[0].name == "completed"

    def test_hierarchies_parsed(self):
        result = parse_cube_yaml(SAMPLE_CUBE_YAML)
        cube = result.cubes[0]
        assert len(cube.hierarchies) == 1
        assert cube.hierarchies[0].levels == ["created_at"]

    def test_empty_yaml_raises(self):
        with pytest.raises(CubeParseError):
            parse_cube_yaml("foo: bar")

    def test_missing_name_raises(self):
        yaml_str = textwrap.dedent("""\
            cubes:
              - sql_table: test
        """)
        with pytest.raises(CubeParseError):
            parse_cube_yaml(yaml_str)

    def test_rolling_window_parsed(self):
        yaml_str = textwrap.dedent("""\
            cubes:
              - name: orders
                sql_table: orders
                measures:
                  - name: rolling_count
                    type: count
                    rolling_window:
                      trailing: 7 day
                      offset: end
        """)
        result = parse_cube_yaml(yaml_str)
        m = result.cubes[0].measures[0]
        assert m.rolling_window is not None
        assert m.rolling_window["trailing"] == "7 day"

    def test_private_cube_dimension_measure(self):
        yaml_str = textwrap.dedent("""\
            cubes:
              - name: internal
                sql_table: internal
                public: false
                measures:
                  - name: count
                    type: count
                    public: false
                dimensions:
                  - name: id
                    sql: id
                    type: number
                    public: false
        """)
        result = parse_cube_yaml(yaml_str)
        assert result.cubes[0].public is False
        assert result.cubes[0].measures[0].public is False
        assert result.cubes[0].dimensions[0].public is False


class TestCubeMapper:
    def test_map_produces_valid_bundle(self):
        parsed = parse_cube_yaml(SAMPLE_CUBE_YAML)
        result = map_cube_to_tessallite(parsed)
        bundle = result.bundle
        assert bundle["export_format"] == "tessallite-project/v1"
        assert len(bundle["models"]) == 1

    def test_model_display_name_from_title(self):
        parsed = parse_cube_yaml(SAMPLE_CUBE_YAML)
        result = map_cube_to_tessallite(parsed)
        model = result.bundle["models"][0]
        assert model["model"]["display_name"] == "Orders"
        assert model["model"]["slug"] == "orders"

    def test_measures_mapped(self):
        parsed = parse_cube_yaml(SAMPLE_CUBE_YAML)
        result = map_cube_to_tessallite(parsed)
        model = result.bundle["models"][0]
        assert len(model["measures"]) == 3
        total = next(m for m in model["measures"] if m["name"] == "total_amount")
        assert total["default_agg"] == "sum"
        assert total["display_name"] == "Total Amount"
        assert total["format"] == "currency"
        avg_m = next(m for m in model["measures"] if m["name"] == "avg_amount")
        # Bug-6591: canonical token is "avg" (the runtime renderer's set), not
        # the non-canonical "average" that failed late at query time.
        assert avg_m["default_agg"] == "avg"

    def test_dimensions_mapped(self):
        parsed = parse_cube_yaml(SAMPLE_CUBE_YAML)
        result = map_cube_to_tessallite(parsed)
        model = result.bundle["models"][0]
        assert len(model["dimensions"]) == 3
        status = next(d for d in model["dimensions"] if d["name"] == "status")
        assert status["display_name"] == "Order Status"
        time_dim = next(d for d in model["dimensions"] if d["name"] == "created_at")
        assert time_dim["is_time_dim"] is True

    def test_joins_dropped_with_warning(self):
        # F-020-07: Cube joins reference other cubes (which import as separate
        # models) and cannot be represented as intra-model joins. They are
        # dropped and a warning is emitted per join, instead of producing a
        # Join row with a `to_cube` column the ORM rejects (which crashed
        # every import of a cube with joins).
        parsed = parse_cube_yaml(SAMPLE_CUBE_YAML)
        result = map_cube_to_tessallite(parsed)
        model = result.bundle["models"][0]
        assert model["joins"] == []
        join_warnings = [w for w in _details(result.warnings) if "join to 'users'" in w]
        assert len(join_warnings) == 1

    def test_hierarchies_mapped(self):
        parsed = parse_cube_yaml(SAMPLE_CUBE_YAML)
        result = map_cube_to_tessallite(parsed)
        model = result.bundle["models"][0]
        assert len(model["hierarchies"]) >= 1
        named_hier = next(
            h for h in model["hierarchies"] if h["name"] == "time_hierarchy"
        )
        assert named_hier["type"] == "explicit"
        assert named_hier["levels"][0]["name"] == "created_at"

    def test_default_persona_created(self):
        parsed = parse_cube_yaml(SAMPLE_CUBE_YAML)
        result = map_cube_to_tessallite(parsed)
        model = result.bundle["models"][0]
        assert len(model["personas"]) == 1
        assert model["personas"][0]["slug"] == "everyone"

    def test_private_cube_skipped(self):
        yaml_str = textwrap.dedent("""\
            cubes:
              - name: public_cube
                sql_table: t1
                measures:
                  - name: count
                    type: count
              - name: private_cube
                sql_table: t2
                public: false
                measures:
                  - name: count
                    type: count
        """)
        parsed = parse_cube_yaml(yaml_str)
        result = map_cube_to_tessallite(parsed)
        assert len(result.bundle["models"]) == 1
        assert result.bundle["models"][0]["model"]["slug"] == "public_cube"

    def test_rolling_window_produces_warning(self):
        yaml_str = textwrap.dedent("""\
            cubes:
              - name: orders
                sql_table: orders
                measures:
                  - name: rolling_count
                    sql: id
                    type: count
                    rolling_window:
                      trailing: 7 day
        """)
        parsed = parse_cube_yaml(yaml_str)
        result = map_cube_to_tessallite(parsed)
        rolling_warnings = [w for w in _details(result.warnings) if "rolling_window" in w]
        assert len(rolling_warnings) == 1
        m = result.bundle["models"][0]["measures"][0]
        # A calculated measure without an expression is refused by the import,
        # so the window is kept as a disabled plain measure.
        assert m["measure_type"] == "standard"
        assert m["is_invalid"] is True
        assert "imported as a disabled measure" in m["invalid_reason"]
        from shared.model_snapshot.import_contracts import _validate_measure_enums

        _validate_measure_enums(m)

    def test_segments_are_named_as_not_imported(self):
        """Bug-14584: a segment has no import form; each one is reported."""
        result = map_cube_to_tessallite(parse_cube_yaml(SAMPLE_CUBE_YAML))
        segment_warnings = [w for w in result.warnings if w.code == "cube.segment_skipped"]
        assert [w.params for w in segment_warnings] == [{"segment": "completed", "cube": "orders"}]

    def test_extending_cube_inherits_the_parent_members(self):
        """Bug-14584: an extending cube has its parent's members and table; its own members win."""
        parsed = parse_cube_yaml(textwrap.dedent("""\
            cubes:
              - name: orders
                sql_table: public.orders
                measures:
                  - name: total
                    sql: amount
                    type: sum
                dimensions:
                  - name: status
                    sql: status
                    type: string
              - name: online_orders
                extends: orders
                measures:
                  - name: total
                    sql: online_amount
                    type: sum
                dimensions:
                  - name: channel
                    sql: channel
                    type: string
              - name: returns
                extends: refunds
                sql_table: public.returns
                dimensions:
                  - name: reason
                    sql: reason
                    type: string
        """))
        result = map_cube_to_tessallite(parsed)
        models = {m["model"]["slug"]: m for m in result.bundle["models"]}
        online = models["online_orders"]
        assert online["tables"][0]["physical_name"] == "public.orders"
        assert {d["name"] for d in online["dimensions"]} == {"status", "channel"}
        total, = online["measures"]
        column = next(c for c in online["columns"] if c["id"] == total["source_column_id"])
        assert column["column_name"] == "online_amount"
        assert {d["name"] for d in models["returns"]["dimensions"]} == {"reason"}
        unresolved, = [w for w in result.warnings if w.code == "cube.extends_unresolved"]
        assert unresolved.params == {"cube": "returns", "parent": "refunds"}

    @pytest.mark.parametrize("reverse_order", [False, True], ids=["forward", "reverse"])
    def test_cyclic_cubes_keep_only_their_own_members(self, reverse_order):
        """Bug-14584: every cube that depends on a cycle reports the loss."""
        parsed = parse_cube_yaml(textwrap.dedent("""\
            cubes:
              - name: orders
                extends: returns
                sql_table: public.orders
                dimensions:
                  - name: status
              - name: returns
                extends: orders
                sql_table: public.returns
                dimensions:
                  - name: reason
              - name: online_orders
                extends: orders
                sql_table: public.online_orders
                dimensions:
                  - name: channel
        """))
        if reverse_order:
            parsed.cubes.reverse()

        result = map_cube_to_tessallite(parsed)

        assert {
            m["model"]["slug"]: [d["name"] for d in m["dimensions"]]
            for m in result.bundle["models"]
        } == {"orders": ["status"], "returns": ["reason"], "online_orders": ["channel"]}
        assert {
            (w.params["cube"], w.params["parent"])
            for w in result.warnings if w.code == "cube.extends_unresolved"
        } == {("orders", "returns"), ("returns", "orders"), ("online_orders", "orders")}

    def test_private_dimensions_excluded(self):
        yaml_str = textwrap.dedent("""\
            cubes:
              - name: test
                sql_table: test
                measures:
                  - name: count
                    type: count
                dimensions:
                  - name: visible
                    sql: visible
                    type: string
                  - name: hidden
                    sql: hidden
                    type: string
                    public: false
        """)
        parsed = parse_cube_yaml(yaml_str)
        result = map_cube_to_tessallite(parsed)
        model = result.bundle["models"][0]
        dim_names = {d["name"] for d in model["dimensions"]}
        assert "visible" in dim_names
        assert "hidden" not in dim_names
        assert any(
            warning.code == "cube.element_skipped"
            and warning.params == {
                "element_type": "dimension",
                "element_name": "hidden",
                "cube": "test",
                "reason": "private",
            }
            for warning in result.warnings
        )

    def test_private_measure_is_explicitly_reported(self):
        yaml_str = textwrap.dedent("""\
            cubes:
              - name: orders
                sql_table: orders
                measures:
                  - name: visible_count
                    type: count
                  - name: internal_margin
                    type: sum
                    sql: internal_margin
                    public: false
        """)
        parsed = parse_cube_yaml(yaml_str)
        result = map_cube_to_tessallite(parsed)
        model = result.bundle["models"][0]

        assert {m["name"] for m in model["measures"]} == {"visible_count"}
        assert any(
            warning.code == "cube.element_skipped"
            and warning.params == {
                "element_type": "measure",
                "element_name": "internal_margin",
                "cube": "orders",
                "reason": "private",
            }
            for warning in result.warnings
        )


class TestCubeProject:
    def test_multi_file_project(self):
        orders_yaml = textwrap.dedent("""\
            cubes:
              - name: orders
                sql_table: orders
                measures:
                  - name: count
                    type: count
        """)
        users_yaml = textwrap.dedent("""\
            cubes:
              - name: users
                sql_table: users
                measures:
                  - name: count
                    type: count
                dimensions:
                  - name: email
                    sql: email
                    type: string
        """)
        files = {
            "schema/orders.yml": orders_yaml,
            "schema/users.yml": users_yaml,
        }
        result = parse_cube_project(files)
        assert len(result.cubes) == 2

        mapped = map_cube_to_tessallite(result)
        assert len(mapped.bundle["models"]) == 2


class TestCubePhysicalColumnBinding:
    def test_measure_sql_used_as_physical_column(self):
        yaml_str = textwrap.dedent("""\
            cubes:
              - name: orders
                sql_table: orders
                measures:
                  - name: total_amount
                    sql: amount
                    type: sum
        """)
        parsed = parse_cube_yaml(yaml_str)
        result = map_cube_to_tessallite(parsed)
        model = result.bundle["models"][0]
        col_names = {c["column_name"] for c in model["columns"]}
        assert "amount" in col_names
        assert "total_amount" not in col_names
        amount_col = next(c for c in model["columns"] if c["column_name"] == "amount")
        m = model["measures"][0]
        assert m["source_column_id"] == amount_col["id"]

    def test_dimension_sql_used_as_physical_column(self):
        yaml_str = textwrap.dedent("""\
            cubes:
              - name: orders
                sql_table: orders
                measures:
                  - name: count
                    type: count
                dimensions:
                  - name: order_status
                    sql: status
                    type: string
        """)
        parsed = parse_cube_yaml(yaml_str)
        result = map_cube_to_tessallite(parsed)
        model = result.bundle["models"][0]
        col_names = {c["column_name"] for c in model["columns"]}
        assert "status" in col_names
        assert "order_status" not in col_names
        status_col = next(c for c in model["columns"] if c["column_name"] == "status")
        d = next(d for d in model["dimensions"] if d["name"] == "order_status")
        assert d["source_column_id"] == status_col["id"]

    def test_expression_sql_warns_and_keeps_logical_name(self):
        yaml_str = textwrap.dedent("""\
            cubes:
              - name: orders
                sql_table: orders
                measures:
                  - name: profit
                    sql: "{CUBE}.revenue - {CUBE}.cost"
                    type: number
        """)
        parsed = parse_cube_yaml(yaml_str)
        result = map_cube_to_tessallite(parsed)
        expr_warnings = [w for w in _details(result.warnings) if "SQL expression" in w]
        assert len(expr_warnings) == 1
        model = result.bundle["models"][0]
        col_names = {c["column_name"] for c in model["columns"]}
        assert "profit" in col_names

    def test_cube_macro_sql_extracts_column_name(self):
        yaml_str = textwrap.dedent("""\
            cubes:
              - name: orders
                sql_table: orders
                measures:
                  - name: total_amount
                    sql: "{CUBE}.amount"
                    type: sum
                dimensions:
                  - name: order_status
                    sql: "{orders}.status"
                    type: string
        """)
        parsed = parse_cube_yaml(yaml_str)
        result = map_cube_to_tessallite(parsed)
        model = result.bundle["models"][0]
        col_names = {c["column_name"] for c in model["columns"]}
        assert "amount" in col_names
        assert "status" in col_names
        expr_warnings = [w for w in _details(result.warnings) if "SQL expression" in w]
        assert len(expr_warnings) == 0

    @pytest.mark.parametrize("has_key", [True, False])
    def test_count_without_sql_counts_rows(self, has_key):
        """Bug-14584: a count with no sql counts rows through the never-empty key, or is disabled without one."""
        key = (
            "    dimensions:\n"
            "      - name: order_id\n"
            "        sql: id\n"
            "        type: number\n"
            "        primary_key: true\n"
            "        public: false\n"
        ) if has_key else ""
        yaml_str = textwrap.dedent("""\
            cubes:
              - name: orders
                sql_table: orders
                measures:
                  - name: count
                    type: count
        """) + key
        result = map_cube_to_tessallite(parse_cube_yaml(yaml_str))
        model = result.bundle["models"][0]
        count, = model["measures"]
        assert "count" not in {c["column_name"] for c in model["columns"]}
        assert count["default_agg"] == "count"
        if has_key:
            column = next(c for c in model["columns"] if c["id"] == count["source_column_id"])
            assert column["column_name"] == "id"
            assert count["is_invalid"] is False
        else:
            assert count["source_column_id"] is None
            assert count["is_invalid"] is True
            assert "imported as a disabled measure" in count["invalid_reason"]
            disabled, = [w for w in result.warnings if w.code == "cube.measure_disabled"]
            assert disabled.params["reason"] == "count_without_primary_key"


class TestCubeAutoTimeHierarchy:
    def test_auto_time_hierarchy_levels_have_unique_uda_keys(self):
        yaml_str = textwrap.dedent("""\
            cubes:
              - name: orders
                sql_table: orders
                measures:
                  - name: count
                    type: count
                dimensions:
                  - name: order_date
                    sql: order_date
                    type: time
        """)
        parsed = parse_cube_yaml(yaml_str)
        result = map_cube_to_tessallite(parsed)
        model = result.bundle["models"][0]
        hier = next(h for h in model["hierarchies"] if h["type"] == "date_embedded")
        key_ids = [l["key_attribute_id"] for l in hier["levels"]]
        assert len(key_ids) == len(set(key_ids))
        for lvl in hier["levels"]:
            assert lvl["key_attribute_source"] == "user_defined_attribute"

    def test_auto_time_hierarchy_generates_udas(self):
        yaml_str = textwrap.dedent("""\
            cubes:
              - name: orders
                sql_table: orders
                measures:
                  - name: count
                    type: count
                dimensions:
                  - name: created_at
                    sql: created_at
                    type: time
        """)
        parsed = parse_cube_yaml(yaml_str)
        result = map_cube_to_tessallite(parsed)
        model = result.bundle["models"][0]
        udas = model["user_defined_attributes"]
        assert len(udas) == 4
        uda_names = {u["name"] for u in udas}
        assert "created_at_year" in uda_names
        assert "created_at_day" in uda_names
        year_uda = next(u for u in udas if u["name"] == "created_at_year")
        assert "EXTRACT(YEAR" in year_uda["expression"]

    def test_auto_time_hierarchy_escapes_embedded_double_quote_in_column_name(self):
        import sqlglot
        from shared.importers.cube_parser import CubeDefinition, CubeDimension, CubeParseResult

        parsed = CubeParseResult(cubes=[
            CubeDefinition(
                name="orders",
                sql_table="orders",
                dimensions=[CubeDimension(name='order"date', dim_type="time", sql="")],
            ),
        ])
        result = map_cube_to_tessallite(parsed)
        model = result.bundle["models"][0]
        year_uda = next(u for u in model["user_defined_attributes"] if u["name"] == 'order"date_year')
        assert '"order""date"' in year_uda["expression"]
        parsed_expr = sqlglot.parse_one(year_uda["expression"], read="postgres")
        assert parsed_expr is not None

    def test_auto_time_hierarchy_generates_uda_column_refs(self):
        yaml_str = textwrap.dedent("""\
            cubes:
              - name: orders
                sql_table: orders
                measures:
                  - name: count
                    type: count
                dimensions:
                  - name: created_at
                    sql: created_at
                    type: time
        """)
        parsed = parse_cube_yaml(yaml_str)
        result = map_cube_to_tessallite(parsed)
        model = result.bundle["models"][0]
        refs = model["uda_column_refs"]
        assert len(refs) == 4
        uda_ids = {u["id"] for u in model["user_defined_attributes"]}
        for ref in refs:
            assert ref["attribute_id"] in uda_ids

    def test_explicit_hierarchy_skips_auto_time(self):
        parsed = parse_cube_yaml(SAMPLE_CUBE_YAML)
        result = map_cube_to_tessallite(parsed)
        model = result.bundle["models"][0]
        date_embedded = [h for h in model["hierarchies"] if h["type"] == "date_embedded"]
        assert len(date_embedded) == 0

    def test_auto_time_hierarchy_udas_not_marked_validated(self):
        yaml_str = textwrap.dedent("""\
            cubes:
              - name: orders
                sql_table: orders
                measures:
                  - name: count
                    type: count
                dimensions:
                  - name: created_at
                    sql: created_at
                    type: time
        """)
        parsed = parse_cube_yaml(yaml_str)
        result = map_cube_to_tessallite(parsed)
        model = result.bundle["models"][0]
        for uda in model["user_defined_attributes"]:
            assert uda["validated"] is False


class TestCubeExplicitHierarchyValidation:
    def test_unknown_level_skipped_with_warning(self):
        yaml_str = textwrap.dedent("""\
            cubes:
              - name: orders
                sql_table: orders
                measures:
                  - name: count
                    type: count
                dimensions:
                  - name: status
                    sql: status
                    type: string
                hierarchies:
                  - name: status_hier
                    levels:
                      - status
                      - nonexistent_dim
        """)
        parsed = parse_cube_yaml(yaml_str)
        result = map_cube_to_tessallite(parsed)
        model = result.bundle["models"][0]
        hier = model["hierarchies"][0]
        level_names = [l["name"] for l in hier["levels"]]
        assert "status" in level_names
        assert "nonexistent_dim" not in level_names
        for lvl in hier["levels"]:
            assert lvl["key_attribute_id"] is not None
        skip_warnings = [w for w in _details(result.warnings) if "skipped levels" in w]
        assert len(skip_warnings) == 1

    def test_private_dimension_level_skipped(self):
        yaml_str = textwrap.dedent("""\
            cubes:
              - name: orders
                sql_table: orders
                measures:
                  - name: count
                    type: count
                dimensions:
                  - name: status
                    sql: status
                    type: string
                  - name: hidden
                    sql: hidden
                    type: string
                    public: false
                hierarchies:
                  - name: combo
                    levels:
                      - status
                      - hidden
        """)
        parsed = parse_cube_yaml(yaml_str)
        result = map_cube_to_tessallite(parsed)
        model = result.bundle["models"][0]
        hier = model["hierarchies"][0]
        level_names = [l["name"] for l in hier["levels"]]
        assert "status" in level_names
        assert "hidden" not in level_names

    def test_all_levels_invalid_omits_hierarchy(self):
        yaml_str = textwrap.dedent("""\
            cubes:
              - name: orders
                sql_table: orders
                measures:
                  - name: count
                    type: count
                dimensions:
                  - name: status
                    sql: status
                    type: string
                hierarchies:
                  - name: bad_hier
                    levels:
                      - missing_a
                      - missing_b
        """)
        parsed = parse_cube_yaml(yaml_str)
        result = map_cube_to_tessallite(parsed)
        model = result.bundle["models"][0]
        assert len(model["hierarchies"]) == 0


class TestCubeMeasureTypes:
    @pytest.mark.parametrize("cube_type,expected_agg", [
        ("count", "count"),
        ("count_distinct", "count_distinct"),
        ("count_distinct_approx", "count_distinct"),
        ("sum", "sum"),
        # Bug-6591: canonical token "avg", not the non-canonical "average".
        ("avg", "avg"),
        ("min", "min"),
        ("max", "max"),
        ("number", "sum"),
        ("running_total", "sum"),
    ])
    def test_measure_type_mapping(self, cube_type, expected_agg):
        yaml_str = textwrap.dedent(f"""\
            cubes:
              - name: test
                sql_table: test
                measures:
                  - name: m
                    sql: col
                    type: {cube_type}
        """)
        parsed = parse_cube_yaml(yaml_str)
        result = map_cube_to_tessallite(parsed)
        m = result.bundle["models"][0]["measures"][0]
        assert m["default_agg"] == expected_agg


class TestCubeUnrepresentableMeasures:
    """F-020-08: running_total / number measures must import disabled, not as
    a silently-wrong flat SUM."""

    @pytest.mark.parametrize("reference", ["{CUBE}.true", "{active}"])
    def test_filtered_count_uses_registered_boolean_column(self, reference):
        parsed = parse_cube_yaml(textwrap.dedent(f"""\
            cubes:
              - name: orders
                sql_table: orders
                dimensions:
                  - name: active
                    sql: "true"
                    type: boolean
                measures:
                  - name: active_orders
                    type: count
                    filters:
                      - sql: "{reference} = TRUE"
        """))
        model, = map_cube_to_tessallite(parsed).bundle["models"]
        attribute, = model["user_defined_attributes"]
        flag, = model["columns"]
        ref, = model["uda_column_refs"]
        assert flag["column_name"] == "true"
        assert (ref["attribute_id"], ref["column_id"]) == (attribute["id"], flag["id"])
        rows = [{"true": True}, {"true": False}]
        query = f"SELECT COUNT({attribute['expression']}) FROM orders"
        assert execute(query, tables={"orders": rows}).rows == [(1,)]

    def test_filtered_count_excludes_null_physical_values(self):
        parsed = parse_cube_yaml(textwrap.dedent("""\
            cubes:
              - name: orders
                sql_table: orders
                dimensions:
                  - name: active
                    type: boolean
                    sql: "true"
                  - name: status
                    type: string
                    sql: status
                measures:
                  - name: populated_flags
                    type: count
                    sql: "true"
                  - name: paid_populated_flags
                    type: count
                    sql: "true"
                    filters:
                      - sql: "status = 'paid'"
        """))
        model, = map_cube_to_tessallite(parsed).bundle["models"]
        measures = {m["name"]: m for m in model["measures"]}
        columns = {c["column_name"]: c["id"] for c in model["columns"]}
        assert measures["populated_flags"]["source_column_id"] == columns["true"]
        attribute, = model["user_defined_attributes"]
        assert measures["paid_populated_flags"]["user_defined_attribute_id"] == attribute["id"]
        assert {r["column_id"] for r in model["uda_column_refs"] if r["attribute_id"] == attribute["id"]} == {
            columns["true"], columns["status"],
        }
        rows = [{"true": True, "status": "paid"}, {"true": None, "status": "paid"}]
        query = f"SELECT COUNT({attribute['expression']}) FROM orders"
        assert execute(query, tables={"orders": rows}).rows == [(1,)]

    @pytest.mark.parametrize("tier_sql", ["{users}.tier", "users.tier"])
    def test_filtered_measure_counts_admitted_rows_and_sql_cube_is_skipped(self, tier_sql):
        parsed = parse_cube_yaml(textwrap.dedent("""\
            cubes:
              - name: production_orders
                sql: SELECT * FROM orders WHERE NOT is_test
                measures:
                  - name: total
                    type: count
              - name: orders
                sql_table: orders
                measures:
                  - name: completed
                    sql: "{CUBE}.id"
                    type: count_distinct
                    filters:
                      - sql: "{CUBE}.status = 'completed'"
                      - sql: "{channel} <> 'test'"
                  - name: fulfilled
                    type: count
                    filters:
                      - sql: "{CUBE}.is_fulfilled = TRUE"
                  - name: gold_orders
                    type: count
                    filters:
                      - sql: "{users}.tier = 'gold'"
                  - name: gold_orders_by_dimension
                    type: count
                    filters:
                      - sql: "{customer_tier} = 'gold'"
                  - name: foreign_count
                    sql: users.tier
                    type: count
                    filters:
                      - sql: "{CUBE}.status = 'completed'"
                  - name: gold_tier_count
                    sql: "{customer_tier}"
                    type: count
                    filters:
                      - sql: "{CUBE}.status = 'completed'"
                  - name: total
                    type: count
                    filters: []
                dimensions:
                  - name: id
                    sql: id
                    type: number
                    primary_key: true
                  - name: channel
                    sql: "{orders}.sales_channel"
                    type: string
                  - name: customer_tier
                    sql: "%s"
                    type: string
        """ % tier_sql))
        result = map_cube_to_tessallite(parsed)
        model, = result.bundle["models"]
        assert model["model"]["slug"] == "orders"
        assert [(m["name"], m["default_agg"]) for m in model["measures"]] == [
            ("total", "count"), ("completed", "count_distinct"), ("fulfilled", "count"),
        ]
        completed = model["measures"][1]
        assert completed["source_column_id"] is None
        attribute, fulfilled = model["user_defined_attributes"]
        assert fulfilled["id"] == model["measures"][2]["user_defined_attribute_id"]
        assert {row["attribute_id"] for row in model["uda_column_refs"]} == {
            attribute["id"], fulfilled["id"],
        }
        assert attribute["id"] == completed["user_defined_attribute_id"]
        assert attribute["expression"] == (
            """CASE WHEN ("status" = 'completed') AND ("sales_channel" <> 'test') THEN "id" END"""
        )
        assert attribute["output_data_type"] == "numeric"
        assert attribute["validated"] is False
        table = ModelTable(**model["tables"][0])
        columns = {c["column_name"]: ModelColumn(**c) for c in model["columns"]}
        assert {"status", "is_fulfilled"}.isdisjoint(d["name"] for d in model["dimensions"])
        for computed, dependencies in (
            (attribute, {"id", "status", "sales_channel"}),
            (fulfilled, {"is_fulfilled"}),
        ):
            validation = validate_uda_expression(
                ProposedAttribute(computed["id"], table.id, computed["expression"]),
                table=table, siblings=[], columns_by_name=columns,
            )
            assert set(validation.referenced_columns) == dependencies
            assert set(validation.referenced_column_ids) == {
                row["column_id"] for row in model["uda_column_refs"] if row["attribute_id"] == computed["id"]
            }
        assert [w.element for w in result.warnings if w.code == "cube.measure_filter_imported"] == [
            "completed", "fulfilled",
        ]
        assert [w.element for w in result.warnings if w.code == "cube.measure_filter_manual"] == [
            "gold_orders", "gold_orders_by_dimension", "foreign_count", "gold_tier_count",
        ]
        cube_warning, = [w for w in result.warnings if w.code == "cube.sql_cube_skipped"]
        assert cube_warning.params == {"cube": "production_orders"}
        assert cube_warning.severity == "error"

    @pytest.mark.parametrize("foreign", ["{users}.%s", "users.%s", "${users}.%s", "{users.%s}"])
    def test_a_member_of_another_cube_is_never_bound_to_a_local_column(self, foreign):
        """Bug-19011: orders.tier must not stand in for users.tier, nor its measures and hierarchies."""
        result = map_cube_to_tessallite(parse_cube_yaml(textwrap.dedent("""\
            cubes:
              - name: orders
                sql_table: public.orders
                dimensions:
                  - {name: id, sql: "%s", type: number, primary_key: true}
                  - {name: customer_tier, sql: "%s", type: string}
                  - {name: signed_up, sql: "%s", type: time}
                  - {name: local_tier, sql: "{CUBE}.tier", type: string}
                  - {name: named_tier, sql: "{orders}.tier", type: string}
                  - {name: qualified_tier, sql: orders.tier, type: string}
                  - {name: schema_tier, sql: public.orders.tier, type: string}
                  - {name: dotted.name, type: string}
                measures:
                  - {name: customer_balance, sql: "%s", type: sum}
                  - {name: local_balance, sql: "{TABLE}.balance", type: sum}
                  - {name: total, type: count}
                hierarchies:
                  - {name: tiers, levels: [customer_tier, local_tier]}
        """ % tuple(foreign % column for column in ("id", "tier", "signed_up", "balance")))))
        model, = result.bundle["models"]
        columns = {c["id"]: c["column_name"] for c in model["columns"]}
        assert sorted(columns.values()) == ["balance", "dotted.name", "tier"]
        assert {d["name"]: columns.get(d["source_column_id"]) for d in model["dimensions"]} == {
            "id": None, "customer_tier": None, "signed_up": None, "local_tier": "tier",
            "named_tier": "tier", "qualified_tier": "tier", "schema_tier": "tier", "dotted.name": "dotted.name",
        }
        assert {m["name"]: (columns.get(m["source_column_id"]), m["is_invalid"]) for m in model["measures"]} == {
            "customer_balance": (None, True), "local_balance": ("balance", False), "total": (None, True),
        }
        hierarchy, = model["hierarchies"]
        assert [level["name"] for level in hierarchy["levels"]] == ["local_tier"]
        assert model["user_defined_attributes"] == []
        assert [w.element for w in result.warnings if w.code == "cube.expression_manual"] == [
            "id", "customer_tier", "signed_up", "customer_balance",
        ]

    def test_filtered_textual_distinct_keeps_its_type_and_refuses_like(self):
        parsed = parse_cube_yaml(textwrap.dedent("""\
            cubes:
              - name: orders
                sql_table: orders
                dimensions:
                  - name: customer_code
                    type: string
                  - name: status
                    type: string
                measures:
                  - name: active_customers
                    sql: "LOWER({CUBE}.customer_code)"
                    type: count_distinct
                    filters:
                      - sql: "{CUBE}.status = 'active'"
                  - name: customers_by_pattern
                    sql: "LOWER({CUBE}.customer_code)"
                    type: count_distinct
                    filters:
                      - sql: "{CUBE}.status LIKE 'active%'"
                  - name: untyped_distinct
                    sql: "{CUBE}.code_without_type"
                    type: count_distinct
                    filters:
                      - sql: "{CUBE}.status = 'active'"
                  - name: unsupported_value
                    sql: "{CUBE}.customer_code LIKE 'A%'"
                    type: count
                    filters:
                      - sql: "{CUBE}.status = 'active'"
        """))
        result = map_cube_to_tessallite(parsed)
        model, = result.bundle["models"]
        measure, = model["measures"]
        attribute, = model["user_defined_attributes"]
        assert measure["name"] == "active_customers"
        assert measure["default_agg"] == "count_distinct"
        assert measure["user_defined_attribute_id"] == attribute["id"]
        assert attribute["output_data_type"] == "varchar"
        assert "code_without_type" not in {column["column_name"] for column in model["columns"]}
        skipped = {w.element: w.params["reason"] for w in result.warnings if w.code == "cube.measure_filter_manual"}
        assert "LIKE" in skipped["customers_by_pattern"]
        assert "LIKE" in skipped["unsupported_value"]
        assert "type cannot be determined" in skipped["untyped_distinct"]
        assert [w.element for w in result.warnings if w.code == "cube.measure_filter_imported"] == [
            "active_customers",
        ]

    def test_parser_refuses_a_filter_declaration_that_is_not_a_list(self):
        with pytest.raises(CubeParseError, match="completed.*filters must be a list"):
            parse_cube_yaml(textwrap.dedent("""\
                cubes:
                  - name: orders
                    sql_table: orders
                    measures:
                      - name: completed
                        type: count
                        filters: {sql: "status = 'completed'"}
            """))

    def test_running_total_imported_as_disabled(self):
        yaml_str = textwrap.dedent("""\
            cubes:
              - name: orders
                sql_table: orders
                measures:
                  - name: cumulative_revenue
                    sql: revenue
                    type: running_total
        """)
        parsed = parse_cube_yaml(yaml_str)
        result = map_cube_to_tessallite(parsed)
        model = result.bundle["models"][0]
        m = next(x for x in model["measures"] if x["name"] == "cumulative_revenue")
        assert m["is_invalid"] is True
        assert any("running_total" in w for w in _details(result.warnings))

    def test_supported_cube_measure_stays_active(self):
        yaml_str = textwrap.dedent("""\
            cubes:
              - name: orders
                sql_table: orders
                measures:
                  - name: total_revenue
                    sql: revenue
                    type: sum
        """)
        parsed = parse_cube_yaml(yaml_str)
        result = map_cube_to_tessallite(parsed)
        model = result.bundle["models"][0]
        m = next(x for x in model["measures"] if x["name"] == "total_revenue")
        assert m["default_agg"] == "sum"
        assert m["is_invalid"] is False
