"""Tests for YAML serialiser/deserialiser roundtrip and diff."""
import copy
import uuid

import pytest
import yaml

# The duplicate ``diff.py`` module was removed (F-020-10); ``differ`` is the
# single, production-wired snapshot diff (used by versions.py). These tests now
# exercise it directly.
from shared.model_snapshot.differ import diff_snapshots
from shared.model_snapshot.yaml_deserialiser import (
    YamlImportError,
    YamlSyntaxError,
    parse_model_yaml,
    parse_project_yaml,
)
from shared.model_snapshot.yaml_serialiser import (
    YamlExportUnsupportedError, project_to_yaml, snapshot_to_yaml,
)
from shared.security.persona_resolver import persona_allowed_ids


def _make_snapshot():
    """Build a snapshot using the REAL ``snapshot_model()`` field names
    (the ORM column names), not a fabricated shape.

    F-020-T1: the previous fixture hand-built keys (``name``/``table_name``/
    ``schema_name``/``table_role``/``hierarchy_type``) that the real
    serialiser never emits, so the round-trip test passed while both real
    directions were broken. This fixture mirrors ``_row_to_dict`` output:
    tables carry ``alias``/``physical_name``/``display_name``/``table_type``;
    hierarchies carry ``type``; levels carry ``key_attribute_id`` +
    ``key_attribute_source``.
    """
    model_id = str(uuid.uuid4())
    source_id = str(uuid.uuid4())
    table_id = str(uuid.uuid4())
    col_amount_id = str(uuid.uuid4())
    col_name_id = str(uuid.uuid4())
    col_date_id = str(uuid.uuid4())

    return {
        "schema_version": 2,
        "model": {
            "id": model_id,
            "slug": "sales-model",
            "display_name": "Sales Model",
            "description": "Revenue analytics",
            "refresh_strategy": "scheduled",
            "max_aggregates": 20,
        },
        "tables": [
            {
                "id": table_id,
                "model_id": model_id,
                "source_id": source_id,
                "physical_name": "public.orders",
                "alias": "orders",
                "display_name": "Orders",
                "table_type": "fact",
                "description": "One row per order",
            },
        ],
        "columns": [
            {"id": col_amount_id, "model_table_id": table_id, "column_name": "amount_usd", "data_type": "numeric"},
            {
                "id": col_name_id,
                "model_table_id": table_id,
                "column_name": "customer_name",
                "data_type": "string",
                "is_primary_key": True,
            },
            {"id": col_date_id, "model_table_id": table_id, "column_name": "order_date", "data_type": "timestamp"},
        ],
        "joins": [],
        "dimensions": [
            {
                "id": str(uuid.uuid4()),
                "model_id": model_id,
                "name": "customer_name",
                "display_name": "Customer Name",
                "description": "Full name",
                "source_column_id": col_name_id,
                "is_time_dim": False,
            },
            {
                "id": str(uuid.uuid4()),
                "model_id": model_id,
                "name": "order_date",
                "display_name": "Order Date",
                "source_column_id": col_date_id,
                "is_time_dim": True,
            },
        ],
        "measures": [
            {
                "id": str(uuid.uuid4()),
                "model_id": model_id,
                "name": "total_revenue",
                "display_name": "Total Revenue",
                "description": "Sum of all order amounts",
                "source_column_id": col_amount_id,
                "default_agg": "sum",
                "measure_type": "standard",
                "format": "$#,##0.00",
                "display_folder": "Revenue",
            },
        ],
        "hierarchies": [
            {
                "id": str(uuid.uuid4()),
                "model_id": model_id,
                "name": "time",
                "type": "date_embedded",
                "calendar_type": "standard",
                "levels": [
                    {
                        "id": str(uuid.uuid4()), "name": "Year", "ordinal": 0,
                        "key_attribute_id": col_date_id,
                        "key_attribute_source": "physical_column",
                    },
                ],
            },
        ],
        "personas": [
            {
                "id": str(uuid.uuid4()),
                "model_id": model_id,
                "slug": "everyone",
                "name": "Everyone",
                "description": "Full access",
            },
        ],
        "aggregates": [],
        "data_sources": [{"id": source_id, "project_connection_id": str(uuid.uuid4())}],
        "data_targets": [],
    }


def _make_lossy_snapshot():
    """Fixture that exercises the THREE paths round-1 flagged as lossy
    (Bug-1100): a non-canonical (`right`) join cardinality, a UDA-keyed
    date-hierarchy level, and a variant measure that FKs to a base measure.

    Mirrors the real ``snapshot_model()`` shape: joins carry the raw ORM
    ``join_type``; hierarchies carry ``user_defined_attributes`` +
    ``uda_column_refs`` and levels keyed via ``key_attribute_source`` =
    ``user_defined_attribute``; variants carry ``variant_kind`` +
    ``variant_of_measure_id``.
    """
    model_id = str(uuid.uuid4())
    source_id = str(uuid.uuid4())
    fact_id = str(uuid.uuid4())
    dim_id = str(uuid.uuid4())
    col_amount_id = str(uuid.uuid4())
    col_date_id = str(uuid.uuid4())
    col_fk_id = str(uuid.uuid4())
    col_dim_pk_id = str(uuid.uuid4())
    uda_year_id = str(uuid.uuid4())
    base_measure_id = str(uuid.uuid4())
    variant_measure_id = str(uuid.uuid4())

    return {
        "schema_version": 2,
        "model": {
            "id": model_id,
            "slug": "lossy-model",
            "display_name": "Lossy Model",
            "refresh_strategy": "manual",
            "max_aggregates": 20,
        },
        "tables": [
            {
                "id": fact_id, "model_id": model_id, "source_id": source_id,
                "physical_name": "public.sales", "alias": "sales",
                "display_name": "Sales", "table_type": "fact",
            },
            {
                "id": dim_id, "model_id": model_id, "source_id": source_id,
                "physical_name": "public.regions", "alias": "regions",
                "display_name": "Regions", "table_type": "dim_detail",
            },
        ],
        "columns": [
            {"id": col_amount_id, "model_table_id": fact_id, "column_name": "amount", "data_type": "numeric"},
            {"id": col_date_id, "model_table_id": fact_id, "column_name": "sale_date", "data_type": "timestamp"},
            {"id": col_fk_id, "model_table_id": fact_id, "column_name": "region_id", "data_type": "integer"},
            {"id": col_dim_pk_id, "model_table_id": dim_id, "column_name": "id", "data_type": "integer", "is_primary_key": True},
        ],
        "user_defined_attributes": [
            {
                "id": uda_year_id, "model_id": model_id, "table_id": fact_id,
                "name": "sale_year", "expression": "EXTRACT(YEAR FROM sale_date)",
                "output_data_type": "integer", "validated": True,
            },
        ],
        "uda_column_refs": [
            {"id": str(uuid.uuid4()), "attribute_id": uda_year_id, "column_id": col_date_id},
        ],
        "joins": [
            {
                "id": str(uuid.uuid4()), "model_id": model_id,
                "left_table_id": fact_id, "right_table_id": dim_id,
                # Non-canonical directional cardinality — must round-trip 1:1.
                "join_type": "right",
                "left_column_id": col_fk_id, "right_column_id": col_dim_pk_id,
            },
        ],
        "dimensions": [
            {
                "id": str(uuid.uuid4()), "model_id": model_id, "name": "sale_date",
                "source_column_id": col_date_id, "is_time_dim": True,
            },
        ],
        "measures": [
            {
                "id": base_measure_id, "model_id": model_id, "name": "revenue",
                "source_column_id": col_amount_id, "default_agg": "sum",
                "measure_type": "standard",
            },
            {
                "id": variant_measure_id, "model_id": model_id, "name": "revenue_ytd",
                "source_column_id": col_amount_id, "default_agg": "sum",
                "measure_type": "standard",
                "variant_kind": "ytd",
                "variant_of_measure_id": base_measure_id,
                "variant_n": 1,
            },
        ],
        "hierarchies": [
            {
                "id": str(uuid.uuid4()), "model_id": model_id,
                "name": "calendar", "type": "date_embedded", "calendar_type": "standard",
                "levels": [
                    {
                        "id": str(uuid.uuid4()), "name": "Year", "ordinal": 0,
                        "key_attribute_id": uda_year_id,
                        "key_attribute_source": "user_defined_attribute",
                        "time_unit": "year",
                    },
                    {
                        "id": str(uuid.uuid4()), "name": "Day", "ordinal": 1,
                        "key_attribute_id": col_date_id,
                        "key_attribute_source": "physical_column",
                    },
                ],
            },
        ],
        "personas": [],
        "aggregates": [],
        "data_sources": [{"id": source_id, "project_connection_id": str(uuid.uuid4())}],
        "data_targets": [],
    }


@pytest.mark.parametrize("declared", [False, True])
@pytest.mark.parametrize("conflict", [None, "expression", "from"])
def test_legacy_derived_levels_share_only_a_compatible_declared_attribute(declared, conflict):
    """Bug-10672 / Bug-11473: two hierarchy references reuse one attribute only
    when expression, output_type, and source column ('from') all agree."""
    expression = "EXTRACT(YEAR FROM day)"
    level = {"name": "Year", "derived": True, "from": "dates.day",
             "attribute": "year", "expression": expression, "output_type": "integer"}
    second = dict(level)
    if conflict == "expression":
        second["expression"] = "EXTRACT(MONTH FROM day)"
    elif conflict == "from":
        second["from"] = "dates.ship_day"
    doc = {
        "model": {"name": "legacy_dates"},
        "tables": [{"name": "dates", "role": "dim_detail"}],
        "dimensions": [{"name": "day", "table": "dates", "column": "day", "type": "date"}],
        "hierarchies": [{"name": "Calendar", "levels": [level]},
                        {"name": "Other calendar", "levels": [second]}],
    }
    if declared:
        doc["calculated_attributes"] = [{"table": "dates", "name": "year", "expression": expression,
                                         "output_type": "integer", "columns": [{"name": "day", "data_type": "date"}]}]
    if conflict is not None:
        with pytest.raises(YamlImportError, match="conflicting calculated attribute"):
            parse_model_yaml(yaml.safe_dump(doc))
    else:
        imported = parse_model_yaml(yaml.safe_dump(doc))
        assert len(imported["user_defined_attributes"]) == 1
        identity = imported["user_defined_attributes"][0]["id"]
        assert [h["levels"][0]["key_attribute_id"] for h in imported["hierarchies"]] == [identity, identity]
        assert [d["name"] for d in imported["dimensions"]] == ["day"]


def test_join_orientation_roundtrips_non_canonical():
    """Bug-1097: a `right` join must survive export+import, not collapse to a
    default."""
    snap = _make_lossy_snapshot()
    yaml_str = snapshot_to_yaml(snap, connection_name="wh")
    doc = yaml.safe_load(yaml_str)
    # Export carries the raw orientation verbatim (not remapped, not dropped).
    assert doc["joins"][0]["type"] == "right"

    parsed = parse_model_yaml(yaml_str)
    assert len(parsed["joins"]) == 1
    assert parsed["joins"][0]["join_type"] == "right", (
        "a declared join orientation must round-trip 1:1, not default"
    )


def test_join_cardinality_roundtrips_as_its_own_field():
    """Cardinality is a SEPARATE exported key from the join type.

    Join orientation (which rows survive) and cardinality (how many rows on
    each side match) are two orthogonal properties of a join. Exporting only
    one of them silently loses the other, which is what happened while both
    shared a single ORM column.
    """
    snap = _make_lossy_snapshot()
    snap["joins"][0]["join_type"] = "left"
    snap["joins"][0]["cardinality"] = "one_to_many"
    yaml_str = snapshot_to_yaml(snap, connection_name="wh")
    doc = yaml.safe_load(yaml_str)
    assert doc["joins"][0]["type"] == "left"
    assert doc["joins"][0]["cardinality"] == "one-to-many"

    parsed = parse_model_yaml(yaml_str)
    assert parsed["joins"][0]["join_type"] == "left"
    assert parsed["joins"][0]["cardinality"] == "one_to_many"


def test_legacy_cardinality_in_type_is_split_not_dropped():
    """A file written BEFORE the split put the cardinality in ``type``.

    Importing it must (a) keep the cardinality rather than discard it, and
    (b) give the join a real orientation instead of leaving a cardinality
    token in the field that decides which rows survive. The inferred
    orientation is the one that preserves the cardinality label's many side,
    which reproduces the legacy rendering.
    """
    snap = _make_lossy_snapshot()
    snap["joins"][0]["join_type"] = "one_to_many"
    snap["joins"][0].pop("cardinality", None)
    yaml_str = snapshot_to_yaml(snap, connection_name="wh")
    doc = yaml.safe_load(yaml_str)
    assert doc["joins"][0]["type"] == "one-to-many"
    assert "cardinality" not in doc["joins"][0]

    parsed = parse_model_yaml(yaml_str)
    assert parsed["joins"][0]["cardinality"] == "one_to_many", (
        "the cardinality carried in the legacy ``type`` key was dropped"
    )
    assert parsed["joins"][0]["join_type"] == "right", (
        "one_to_many means the modeller's RIGHT table is the many side, so "
        "the orientation that preserves it is a RIGHT join"
    )


def test_population_participation_roundtrips_when_declared():
    """Bug-8615 G1: a deliberately declared population intent is model-defining
    content. Losing it on an export/import cycle would silently reset a
    ``population_defining`` join back to elidable, which is a wrong-numbers
    path once phase G3 reads the flag."""
    snap = _make_lossy_snapshot()
    snap["joins"][0]["population_participation"] = "population_defining"
    yaml_str = snapshot_to_yaml(snap, connection_name="wh")
    doc = yaml.safe_load(yaml_str)
    assert doc["joins"][0]["population_participation"] == "population_defining"

    parsed = parse_model_yaml(yaml_str)
    assert parsed["joins"][0]["population_participation"] == "population_defining"


def test_g4_sol_r1_b01_manual_default_participation_provenance_roundtrips():
    snap = _make_lossy_snapshot()
    snap["joins"][0]["population_participation"] = "preserve_base_rows"
    snap["joins"][0]["population_participation_source"] = "manual"
    yaml_str = snapshot_to_yaml(snap, connection_name="wh")
    doc = yaml.safe_load(yaml_str)
    assert doc["joins"][0]["population_participation_source"] == "manual"
    parsed = parse_model_yaml(yaml_str)
    assert parsed["joins"][0]["population_participation_source"] == "manual"


def test_the_default_population_participation_is_not_written_to_yaml():
    """An untouched model's YAML must be byte-identical to what it was before
    this field existed, so a diff of an unrelated edit does not show a spurious
    join change."""
    snap = _make_lossy_snapshot()
    snap["joins"][0]["population_participation"] = "preserve_base_rows"
    doc = yaml.safe_load(snapshot_to_yaml(snap, connection_name="wh"))
    assert "population_participation" not in doc["joins"][0]


def test_a_yaml_file_without_the_key_imports_as_the_default():
    """Every file written before this field existed."""
    snap = _make_lossy_snapshot()
    snap["joins"][0].pop("population_participation", None)
    yaml_str = snapshot_to_yaml(snap, connection_name="wh")
    assert "population_participation" not in yaml_str
    parsed = parse_model_yaml(yaml_str)
    assert parsed["joins"][0]["population_participation"] == "preserve_base_rows"


def test_an_unknown_population_participation_imports_as_undeclared():
    """A hand-edited file must not fail the import, and must not be read as an
    affirmative declaration either."""
    snap = _make_lossy_snapshot()
    snap["joins"][0]["population_participation"] = "whatever_the_user_typed"
    parsed = parse_model_yaml(snapshot_to_yaml(snap, connection_name="wh"))
    assert parsed["joins"][0]["population_participation"] == "undeclared"


def test_hierarchy_uda_level_roundtrips():
    """Bug-1098: a UDA-keyed (derived) date-hierarchy level must survive
    export+import with its derivation, not be silently dropped."""
    snap = _make_lossy_snapshot()
    yaml_str = snapshot_to_yaml(snap, connection_name="wh")
    doc = yaml.safe_load(yaml_str)

    levels = doc["hierarchies"][0]["levels"]
    assert len(levels) == 2, "both the UDA level and the physical level must export"
    year = next(l for l in levels if l["name"] == "Year")
    declaration = next(attribute for attribute in doc["calculated_attributes"]
                       if {"table": attribute["table"], "name": attribute["name"]} == year["attribute"])
    assert declaration["table"] == "sales"
    assert declaration["expression"] == "EXTRACT(YEAR FROM sale_date)"
    assert [column["name"] for column in declaration["columns"]] == ["sale_date"]
    assert year["grain"] == "year"

    parsed = parse_model_yaml(yaml_str)
    hier = parsed["hierarchies"][0]
    # Both levels must reconstruct — the UDA level is no longer dropped.
    assert len(hier["levels"]) == 2
    yr_level = next(l for l in hier["levels"] if l["name"] == "Year")
    assert yr_level["key_attribute_source"] == "user_defined_attribute"
    assert yr_level["time_unit"] == "year"
    day_level = next(l for l in hier["levels"] if l["name"] == "Day")
    assert day_level["key_attribute_source"] == "physical_column"

    # The UDA itself must be reconstructed and linked to its source column.
    assert len(parsed["user_defined_attributes"]) == 1
    uda = parsed["user_defined_attributes"][0]
    assert uda["expression"] == "EXTRACT(YEAR FROM sale_date)"
    assert uda["output_data_type"] == "integer"
    assert uda["id"] == yr_level["key_attribute_id"]
    assert len(parsed["uda_column_refs"]) == 1
    ref = parsed["uda_column_refs"][0]
    assert ref["attribute_id"] == uda["id"]
    # The UDA column ref points at the sale_date column.
    sale_date_col = next(
        c for c in parsed["columns"] if c["column_name"] == "sale_date"
    )
    assert ref["column_id"] == sale_date_col["id"]


def test_declared_level_key_encoding_roundtrips():
    """Bug-10719: a declared period-key encoding is model semantics; it must
    survive export+import on derived and physical-column levels alike.

    Guards Bug-14772 and Bug-17877 as well as Bug-10719.
    """
    snap = _make_lossy_snapshot()
    hierarchy = snap["hierarchies"][0]
    levels = hierarchy["levels"]
    # A declaration is valid only on a time hierarchy with a declared date and
    # a key of the matching type (Bug-10855), so the fixture declares both: the
    # derived Year level, and a physical text month-key level.
    date_column_id = levels[1]["key_attribute_id"]
    date_column = next(c for c in snap["columns"] if c["id"] == date_column_id)
    month_key_id = str(uuid.uuid4())
    snap["columns"].append({
        "id": month_key_id, "model_table_id": date_column["model_table_id"],
        "column_name": "sale_month_key", "data_type": "string",
    })
    hierarchy["dimension_kind"] = "time"
    hierarchy["date_config"] = {
        "source_attribute_id": date_column_id, "source_attribute_source": "physical_column",
    }
    levels[0]["key_encoding"] = "year_integer"
    levels[1].update({
        "name": "Month", "key_attribute_id": month_key_id, "time_unit": "month",
        "key_encoding": "year_month_text_dash",
    })
    yaml_str = snapshot_to_yaml(snap, connection_name="wh")
    doc_levels = {l["name"]: l for l in yaml.safe_load(yaml_str)["hierarchies"][0]["levels"]}
    assert doc_levels["Year"]["key_encoding"] == "year_integer"
    assert doc_levels["Month"]["key_encoding"] == "year_month_text_dash"

    restored = parse_model_yaml(yaml_str)
    restored_hierarchy, = restored["hierarchies"]
    parsed = {level["name"]: level for level in restored_hierarchy["levels"]}
    assert parsed["Year"]["key_encoding"] == "year_integer"
    assert parsed["Month"]["key_encoding"] == "year_month_text_dash"
    columns = {column["column_name"]: column for column in restored["columns"]}
    assert parsed["Month"]["key_attribute_id"] == columns["sale_month_key"]["id"]
    assert restored_hierarchy["date_config"]["source_attribute_id"] == columns["sale_date"]["id"]

    doc = yaml.safe_load(yaml_str)
    month = next(level for level in doc["hierarchies"][0]["levels"] if level["name"] == "Month")
    month["key_encoding"] = "year_month_integer"
    with pytest.raises(YamlImportError, match="Month.*year_month_integer.*type is 'string'"):
        parse_model_yaml(yaml.safe_dump(doc))


@pytest.mark.parametrize("physical_key", [False, True], ids=["calculated", "undiscovered_physical"])
def test_a_key_format_that_does_not_fit_its_level_is_refused_on_import(physical_key):
    """Bug-10855: a year level declared as holding year-and-month integers is
    refused with the hierarchy and level named, even before type discovery.

    Also guards Bug-17877.
    """
    snap = _make_lossy_snapshot()
    hierarchy = snap["hierarchies"][0]
    hierarchy["dimension_kind"] = "time"
    hierarchy["date_config"] = {
        "source_attribute_id": hierarchy["levels"][1]["key_attribute_id"],
        "source_attribute_source": "physical_column",
    }
    doc = yaml.safe_load(snapshot_to_yaml(snap, connection_name="wh"))
    level = doc["hierarchies"][0]["levels"][0]
    if physical_key:
        del level["attribute"]
        level["column"] = "sales.sale_year_key"
    level["key_encoding"] = "year_month_integer"
    with pytest.raises(YamlImportError) as refusal:
        parse_model_yaml(yaml.safe_dump(doc))
    assert any(
        "Hierarchy 'calendar' level 'Year'" in error and "needs a month level" in error
        for error in refusal.value.errors
    )


def test_an_undeclared_or_unknown_key_encoding_imports_as_undeclared():
    snap = _make_lossy_snapshot()
    snap["hierarchies"][0]["levels"][0]["key_encoding"] = "yyyyq"
    yaml_str = snapshot_to_yaml(snap, connection_name="wh")
    doc_levels = {l["name"]: l for l in yaml.safe_load(yaml_str)["hierarchies"][0]["levels"]}
    assert "key_encoding" not in doc_levels["Day"]

    parsed = {l["name"]: l for l in parse_model_yaml(yaml_str)["hierarchies"][0]["levels"]}
    assert parsed["Year"].get("key_encoding") is None
    assert parsed["Day"].get("key_encoding") is None


def test_variant_measure_roundtrips():
    """Bug-1099: a variant measure must survive export+import linked to its
    base measure by name, not be skipped."""
    snap = _make_lossy_snapshot()
    yaml_str = snapshot_to_yaml(snap, connection_name="wh")
    doc = yaml.safe_load(yaml_str)

    variant = next(m for m in doc["measures"] if m["name"] == "revenue_ytd")
    assert variant["variant"] == "ytd"
    assert variant["variant_of"] == "revenue"

    parsed = parse_model_yaml(yaml_str)
    # Both base and variant survive (no 19->18 silent loss).
    assert len(parsed["measures"]) == 2
    base = next(m for m in parsed["measures"] if m["name"] == "revenue")
    var = next(m for m in parsed["measures"] if m["name"] == "revenue_ytd")
    assert var["variant_kind"] == "ytd"
    assert var["variant_n"] == 1
    # The base linkage resolves by name to the base measure's new id.
    assert var["variant_of_measure_id"] == base["id"]
    assert "variant_kind" not in base or base.get("variant_kind") is None


def test_lossy_snapshot_emits_no_warnings_on_reimport():
    """The three previously-lossy paths must now round-trip cleanly — the
    deserialiser should not warn that it dropped them."""
    snap = _make_lossy_snapshot()
    yaml_str = snapshot_to_yaml(snap, connection_name="wh")
    parsed = parse_model_yaml(yaml_str)
    warnings = parsed.get("warnings", [])
    joined = " ".join(warnings).lower()
    assert "skipped" not in joined, f"unexpected loss warnings: {warnings}"


def test_snapshot_to_yaml_produces_valid_yaml():
    snap = _make_snapshot()
    result = snapshot_to_yaml(snap, connection_name="main-warehouse")
    doc = yaml.safe_load(result)
    assert doc["model"]["name"] == "sales-model"
    assert doc["model"]["display_name"] == "Sales Model"
    assert doc["model"]["connection"] == "main-warehouse"
    # F-020-03: real snapshot tables export with their alias as name and
    # physical_name as source_table (previously both came out empty).
    assert len(doc["tables"]) == 1
    assert doc["tables"][0]["name"] == "orders"
    assert doc["tables"][0]["source_table"] == "public.orders"
    assert doc["tables"][0]["role"] == "fact"
    assert len(doc["measures"]) == 1
    assert doc["measures"][0]["name"] == "total_revenue"
    assert doc["measures"][0]["aggregation"] == "sum"
    assert doc["measures"][0]["table"] == "orders"
    assert doc["measures"][0]["column"] == "amount_usd"
    assert len(doc["dimensions"]) == 2
    customer = next(dim for dim in doc["dimensions"] if dim["name"] == "customer_name")
    assert customer["primary_key"] is True
    assert len(doc["hierarchies"]) == 1
    # F-020-03: real ORM column is `type`; a date hierarchy must not flatten
    # to `explicit`.
    assert doc["hierarchies"][0]["type"] == "date"
    assert doc["hierarchies"][0]["calendar"] == "standard"
    # The date level keyed on order_date round-trips as a table.column ref.
    assert doc["hierarchies"][0]["levels"][0]["column"] == "orders.order_date"
    assert len(doc["personas"]) == 1


def test_an_explicit_hierarchy_keeps_its_period_date_and_grain():
    snap = _make_snapshot()
    hierarchy = snap["hierarchies"][0]
    hierarchy["type"] = "explicit"
    hierarchy["dimension_kind"] = "time"
    hierarchy["calendar_type"] = None
    date_id = hierarchy["levels"][0]["key_attribute_id"]
    hierarchy["date_config"] = {
        "source_attribute_id": date_id,
        "source_attribute_source": "physical_column",
    }
    # The year key is an integer column; the period date stays order_date.
    year_key_id = str(uuid.uuid4())
    snap["columns"].append({
        "id": year_key_id, "model_table_id": snap["tables"][0]["id"],
        "column_name": "order_year", "data_type": "integer",
    })
    hierarchy["levels"][0]["key_attribute_id"] = year_key_id
    hierarchy["levels"][0]["time_unit"] = "year"
    hierarchy["levels"][0]["key_encoding"] = "year_integer"

    doc = yaml.safe_load(snapshot_to_yaml(snap, connection_name="main-warehouse"))
    exported = doc["hierarchies"][0]
    assert exported["dimension_kind"] == "time"
    assert exported["period_date"] == "orders.order_date"
    assert exported["levels"][0]["grain"] == "year"
    assert exported["levels"][0]["key_encoding"] == "year_integer"

    parsed = parse_model_yaml(snapshot_to_yaml(snap, connection_name="main-warehouse"))
    restored = parsed["hierarchies"][0]
    assert restored["dimension_kind"] == "time"
    assert restored["date_config"]["source_attribute_source"] == "physical_column"
    assert restored["levels"][0]["time_unit"] == "year"
    assert restored["levels"][0]["key_encoding"] == "year_integer"
    date_column = next(
        column for column in parsed["columns"] if column["column_name"] == "order_date"
    )
    assert restored["date_config"]["source_attribute_id"] == date_column["id"]


def test_calculated_period_date_export_refuses_loss_of_date_basis():
    snap = _make_snapshot()
    hierarchy = snap["hierarchies"][0]
    hierarchy["type"] = "explicit"
    hierarchy["dimension_kind"] = "time"
    hierarchy["date_config"] = {
        "source_attribute_id": str(uuid.uuid4()),
        "source_attribute_source": "user_defined_attribute",
    }
    with pytest.raises(YamlExportUnsupportedError, match="calculated period date"):
        snapshot_to_yaml(snap)


def test_calculated_period_date_and_nested_key_dependencies_roundtrip_effective_period():
    import sqlite3
    import sqlglot
    from shared.semantic.uda_expansion import expand_uda_expression
    snap = _make_snapshot()
    table_id = snap["tables"][0]["id"]
    model_id = snap["model"]["id"]
    raw_date, business_date, year_key = [str(uuid.uuid4()) for _ in range(3)]
    snap["user_defined_attributes"] = [
        {"id": raw_date, "model_id": model_id, "table_id": table_id, "name": "raw_day", "expression": '"order_date"', "output_data_type": "date", "validated": True},
        {"id": business_date, "model_id": model_id, "table_id": table_id, "name": "effective_day", "expression": "CASE WHEN raw_day = '2024-12-31' THEN '2025-01-01' ELSE raw_day END", "output_data_type": "date", "validated": True},
        {"id": year_key, "model_id": model_id, "table_id": table_id, "name": "effective_year", "expression": 'CAST(SUBSTRING("effective_day", 1, 4) AS INTEGER)', "output_data_type": "integer", "validated": True},
    ]
    snap["dimensions"].extend([
        {"id": str(uuid.uuid4()), "model_id": model_id, "name": "business_day", "user_defined_attribute_id": business_date, "is_time_dim": True},
        {"id": str(uuid.uuid4()), "model_id": model_id, "name": "business_year", "user_defined_attribute_id": year_key, "is_time_dim": False},
    ])
    hierarchy = snap["hierarchies"][0]
    hierarchy.update({"type": "explicit", "dimension_kind": "time", "date_config": {
        "source_attribute_id": business_date, "source_attribute_source": "user_defined_attribute"}})
    hierarchy["levels"][0].update({"key_attribute_id": year_key, "key_attribute_source": "user_defined_attribute", "time_unit": "year", "key_encoding": "year_integer"})
    text = snapshot_to_yaml(snap)
    assert not any(attribute["id"] in text for attribute in snap["user_defined_attributes"])
    assert not any("user-defined attributes" in warning for warning in yaml.safe_load(text).get("not_exported", []))
    restored = parse_model_yaml(text)
    assert {attribute["id"] for attribute in restored["user_defined_attributes"]}.isdisjoint({raw_date, business_date, year_key})
    restored_date = next(attribute for attribute in restored["user_defined_attributes"] if attribute["name"] == "effective_day")
    restored_key = next(attribute for attribute in restored["user_defined_attributes"] if attribute["name"] == "effective_year")
    assert restored["hierarchies"][0]["date_config"] == {"source_attribute_id": restored_date["id"], "source_attribute_source": "user_defined_attribute"}
    assert restored["hierarchies"][0]["levels"][0]["key_attribute_id"] == restored_key["id"]
    assert restored["hierarchies"][0]["levels"][0]["key_encoding"] == "year_integer"
    assert next(dimension for dimension in restored["dimensions"] if dimension["name"] == "business_day")["user_defined_attribute_id"] == restored_date["id"]
    date_column = next(column for column in restored["columns"] if column["column_name"] == "order_date")
    assert {reference["column_id"] for reference in restored["uda_column_refs"]} == {date_column["id"]}

    outcomes = []
    for snapshot in (snap, restored):
        attribute = next(attribute for attribute in snapshot["user_defined_attributes"] if attribute["name"] == "effective_year")
        expression = expand_uda_expression(attribute, snapshot["user_defined_attributes"], snapshot["columns"], owner_table=snapshot["tables"][0])
        sql = sqlglot.transpile('SELECT ' + expression + ' FROM orders ORDER BY order_date', read="postgres", write="sqlite")[0]
        with sqlite3.connect(":memory:") as db:
            db.execute('CREATE TABLE orders (order_date TEXT)')
            db.executemany('INSERT INTO orders VALUES (?)', [("2024-12-30",), ("2024-12-31",), ("2025-01-01",)])
            outcomes.append(db.execute(sql).fetchall())
    assert outcomes == [[(2024,), (2025,), (2025,)], [(2024,), (2025,), (2025,)]]


def test_bug10748_shared_physical_calendar_keys_roundtrip_one_identity():
    """The YAML importer must supply unique UDA rows to the rehydrator."""
    from shared.semantic.uda_expansion import expand_uda_expression
    snap = _make_snapshot()
    table = snap["tables"][0]
    date_column = next(column for column in snap["columns"] if column["column_name"] == "order_date")
    raw_id, year_id = str(uuid.uuid4()), str(uuid.uuid4())
    snap["user_defined_attributes"] = [
        {"id": raw_id, "model_id": snap["model"]["id"], "table_id": table["id"],
         "name": "raw_day", "expression": '"order_date"', "output_data_type": "date", "validated": True},
        {"id": year_id, "model_id": snap["model"]["id"], "table_id": table["id"],
         "name": "business_date_year", "expression": "EXTRACT(YEAR FROM raw_day)",
         "output_data_type": "integer", "validated": True, "is_generated": True},
    ]
    snap["uda_column_refs"] = [{"attribute_id": year_id, "column_id": date_column["id"]}]
    snap["dimensions"].append({"id": str(uuid.uuid4()), "model_id": snap["model"]["id"],
                               "name": "business_date_year", "user_defined_attribute_id": year_id})
    hierarchy = snap["hierarchies"][0]
    hierarchy.update({"date_config": {"source_attribute_source": "physical_column",
                                      "source_attribute_id": date_column["id"]}})
    hierarchy["levels"] = [{"id": str(uuid.uuid4()), "name": "Year", "ordinal": 0,
                            "key_attribute_source": "user_defined_attribute", "key_attribute_id": year_id,
                            "time_unit": "year", "key_encoding": "year_integer"}]
    second = copy.deepcopy(hierarchy)
    second.update({"id": str(uuid.uuid4()), "name": "Fiscal calendar", "calendar_type": "fiscal"})
    # A key format is declared only on a Gregorian calendar (Bug-10855); the
    # fiscal hierarchy shares the key attribute without declaring one.
    second["levels"][0].pop("key_encoding")
    snap["hierarchies"].append(second)
    restored = parse_model_yaml(snapshot_to_yaml(snap))
    attributes = restored["user_defined_attributes"]
    identities = [(attribute["model_id"], attribute["table_id"], attribute["name"]) for attribute in attributes]
    assert len(identities) == len(set(identities))
    assert {attribute["name"] for attribute in attributes} == {"raw_day", "business_date_year"}
    key = next(attribute for attribute in attributes if attribute["name"] == "business_date_year")
    assert key["id"] != year_id
    assert key["expression"] == "EXTRACT(YEAR FROM raw_day)"
    assert key["output_data_type"] == "integer"
    assert all(hierarchy["levels"][0]["key_attribute_id"] == key["id"] for hierarchy in restored["hierarchies"])
    dimension = next(dimension for dimension in restored["dimensions"] if dimension["name"] == "business_date_year")
    assert dimension["user_defined_attribute_id"] == key["id"]
    expression = expand_uda_expression(key, attributes, restored["columns"], owner_table=restored["tables"][0])
    assert "raw_day" not in expression
    assert "order_date" in expression


def test_yaml_roundtrip_preserves_model_identity():
    snap = _make_snapshot()
    yaml_str = snapshot_to_yaml(snap, connection_name="main-warehouse")
    reimported = parse_model_yaml(yaml_str)
    assert reimported["model"]["slug"] == "sales-model"
    assert reimported["model"]["display_name"] == "Sales Model"
    assert len(reimported["measures"]) == 1
    assert reimported["measures"][0]["name"] == "total_revenue"
    assert reimported["measures"][0]["default_agg"] == "sum"
    assert len(reimported["dimensions"]) == 2
    assert len(reimported["hierarchies"]) == 1
    customer_dimension = next(
        dim for dim in reimported["dimensions"] if dim["name"] == "customer_name"
    )
    customer_column = next(
        column for column in reimported["columns"]
        if column["id"] == customer_dimension["source_column_id"]
    )
    assert customer_column["is_primary_key"] is True


def test_yaml_import_emits_orm_valid_field_names():
    """F-020-02: the deserialiser output must use real ORM column names and
    supply every NOT NULL column, so rehydrate_into_live's insert() calls
    don't raise 'Unconsumed column names'."""
    snap = _make_snapshot()
    yaml_str = snapshot_to_yaml(snap, connection_name="main-warehouse")
    parsed = parse_model_yaml(yaml_str)

    # A placeholder data source must exist (ModelTable.source_id is NOT NULL).
    assert len(parsed["data_sources"]) == 1
    source_id = parsed["data_sources"][0]["id"]
    assert parsed["data_sources"][0]["source_type"] == "import_placeholder"

    # Tables: real ModelTable NOT NULL columns, no fabricated keys.
    table = parsed["tables"][0]
    for required in ("source_id", "table_type", "physical_name", "alias", "display_name"):
        assert required in table, f"table missing ORM column {required}"
    assert table["source_id"] == source_id
    assert table["alias"] == "orders"
    assert table["physical_name"] == "public.orders"
    for forbidden in ("name", "table_name", "schema_name", "source_table", "table_role"):
        assert forbidden not in table, f"table carries non-ORM key {forbidden}"

    # Hierarchy: ORM column `type`, not `hierarchy_type`; levels carry the
    # NOT NULL key_attribute_id + key_attribute_source.
    hier = parsed["hierarchies"][0]
    assert "type" in hier and "hierarchy_type" not in hier
    assert hier["type"] == "date_embedded"
    level = hier["levels"][0]
    assert level["key_attribute_source"] == "physical_column"
    assert level["key_attribute_id"]
    assert "display_name" not in level  # not an ORM column

    # Persona: NOT NULL name present; no non-ORM display_name.
    persona = parsed["personas"][0]
    assert persona["name"]
    assert "display_name" not in persona


def test_yaml_roundtrip_keeps_persona_display_name():
    """A persona's display name survives export and re-import; the built-in
    Technical persona keeps its locked name even from a slug-only export."""
    snap = _make_snapshot()
    reimported = parse_model_yaml(snapshot_to_yaml(snap, connection_name="w"))
    assert [(p["slug"], p["name"]) for p in reimported["personas"]] == [
        ("everyone", "Everyone"),
    ]
    legacy = snapshot_to_yaml(snap, connection_name="w").replace(
        "display_name: Everyone", "",
    ).replace("name: everyone", "name: technical")
    legacy_personas = parse_model_yaml(legacy)["personas"]
    assert [(p["slug"], p["name"]) for p in legacy_personas] == [
        ("technical", "Technical"),
    ]


@pytest.mark.parametrize("hidden", [True, False])
@pytest.mark.parametrize("bypass", [True, False])
def test_yaml_roundtrip_keeps_persona_access_settings(hidden, bypass):
    """"Show hidden columns" and "bypass row security" survive export and
    re-import (the built-in Technical persona shows hidden columns), and a
    persona without them imports without them (Bug-10669)."""
    snap = _make_snapshot()
    snap["personas"][0].update(
        slug="technical", name="Technical",
        includes_hidden_columns=hidden, bypass_row_security=bypass,
    )
    text = snapshot_to_yaml(snap, connection_name="w")
    reimported = parse_model_yaml(text)["personas"]
    assert [
        (p["slug"], p["includes_hidden_columns"], p["bypass_row_security"])
        for p in reimported
    ] == [("technical", hidden, bypass)]
    assert ("includes_hidden_columns" in text) is hidden
    assert ("bypass_row_security" in text) is bypass


@pytest.mark.parametrize("state", ["unrestricted", "selected", "denied"])
def test_yaml_roundtrip_keeps_persona_field_access(state):
    snap = _make_snapshot()
    persona = snap["personas"][0]
    if state != "unrestricted":
        persona["audience_roles"] = ["analyst"]
    sections = {"dimension": "dimensions", "measure": "measures", "hierarchy": "hierarchies"}
    for kind, section in sections.items():
        if state == "selected":
            persona[f"included_{kind}_ids"] = [snap[section][0]["id"]]
        if state == "denied":
            persona[f"no_{kind}_access"] = True

    parsed = parse_model_yaml(snapshot_to_yaml(snap, connection_name="w"))
    for kind, section in sections.items():
        allowed = persona_allowed_ids(parsed["personas"][0], kind)
        fields = {row["name"] for row in parsed[section] if not allowed or row["id"] in allowed}
        originals = {row["name"] for row in snap[section]}
        if state == "selected":
            originals = {snap[section][0]["name"]}
        if state == "denied":
            originals = set()
        assert fields == originals
        if state == "selected":
            selected = next(row for row in parsed[section] if row["name"] in originals)
            assert allowed == [selected["id"]]


@pytest.mark.parametrize("kind, section, kept_name", [
    ("dimension", "dimensions", None),
    ("dimension", "dimensions", "order_date"),
    ("measure", "measures", None),
])
def test_yaml_roundtrip_retains_restriction_when_allowed_fields_are_omitted(kind, section, kept_name):
    snap = _make_snapshot()
    if kind == "measure":
        base = snap[section][0]
        snap[section].extend([
            {**base, "id": str(uuid.uuid4()), "name": "revenue_ytd",
             "variant_kind": "ytd", "variant_of_measure_id": base["id"]},
            {**base, "id": str(uuid.uuid4()), "name": "excluded"},
        ])
    omitted, other = snap[section][:2]
    omitted["is_invalid"] = True
    if kind == "measure":
        # Only the time variant is allowed. Its invalid base prevents import.
        omitted = other
    persona = snap["personas"][0]
    allow_list = [omitted["id"]]
    if kept_name:
        allow_list.append(other["id"])
    persona.update(audience_roles=["analyst"], **{f"included_{kind}_ids": allow_list})

    text = snapshot_to_yaml(snap, connection_name="w")
    parsed = parse_model_yaml(text)
    allowed = persona_allowed_ids(parsed["personas"][0], kind)
    visible = {row["name"] for row in parsed[section] if not allowed or row["id"] in allowed}
    assert visible == ({kept_name} if kept_name else set())
    assert any(
        persona["slug"] in warning and omitted["name"] in warning
        for warning in yaml.safe_load(text)["not_exported"]
    )


@pytest.mark.parametrize("section", ["dimensions", "measures", "hierarchies"])
def test_yaml_import_refuses_unresolved_persona_allow_list_names(section):
    doc = yaml.safe_load(snapshot_to_yaml(_make_snapshot(), connection_name="w"))
    doc["personas"][0].update(audience_roles=["analyst"], **{f"allowed_{section}": ["missing_field"]})
    with pytest.raises(YamlImportError, match="everyone.*missing_field"):
        parse_model_yaml(yaml.safe_dump(doc))


@pytest.mark.parametrize("value", ['"true"', "1", "yes please"])
def test_yaml_import_refuses_a_non_boolean_persona_access_setting(value):
    """Only a YAML boolean sets an access flag; a string never grants it."""
    text = snapshot_to_yaml(_make_snapshot(), connection_name="w").replace(
        "description: Full access",
        f"description: Full access\n  bypass_row_security: {value}",
    )
    with pytest.raises(YamlImportError, match="bypass_row_security"):
        parse_model_yaml(text)


@pytest.mark.parametrize("calculated", [False, True])
def test_yaml_import_join_emits_column_ids(calculated):
    """F-020-02: joins must carry left_column_id / right_column_id (NOT NULL
    Join FKs), not the old left_column / right_column / on_expression keys.
    Bug-14006: calculated keys use portable table and attribute identities.
    """
    model_id = str(uuid.uuid4())
    snap = _make_snapshot()
    snap["model"]["id"] = model_id
    # Add a second table and a join so the export carries an `on` condition.
    cust_table = str(uuid.uuid4())
    cust_id_col = str(uuid.uuid4())
    fk_col = str(uuid.uuid4())
    src = snap["tables"][0]["source_id"]
    snap["tables"].append({
        "id": cust_table, "model_id": snap["model"]["id"], "source_id": src,
        "physical_name": "public.customers", "alias": "customers",
        "display_name": "Customers", "table_type": "dim_detail",
    })
    fact_id = snap["tables"][0]["id"]
    snap["columns"].append({"id": fk_col, "model_table_id": fact_id, "column_name": "customer_id", "data_type": "integer"})
    snap["columns"].append({"id": cust_id_col, "model_table_id": cust_table, "column_name": "id", "data_type": "integer", "is_primary_key": True})
    snap["joins"] = [{
        "id": str(uuid.uuid4()), "model_id": snap["model"]["id"],
        "left_table_id": fact_id, "right_table_id": cust_table,
        "join_type": "many_to_one",
        "left_column_id": fk_col, "right_column_id": cust_id_col,
    }]
    if calculated:
        attribute_id = str(uuid.uuid4())
        snap.setdefault("user_defined_attributes", []).append({
            "id": attribute_id, "table_id": fact_id, "name": "next_customer_id",
            "expression": "customer_id + 1", "output_data_type": "integer", "validated": True,
        })
        snap["joins"][0].update(left_column_id=None, right_column_id=None, key_pairs=[{
            "left": {"kind": "user_defined", "id": attribute_id},
            "right": {"kind": "physical", "id": cust_id_col},
        }])

    yaml_str = snapshot_to_yaml(snap, connection_name="wh")
    parsed = parse_model_yaml(yaml_str)
    assert len(parsed["joins"]) == 1
    join = parsed["joins"][0]
    if calculated:
        [pair] = join["key_pairs"]
        attribute = next(row for row in parsed["user_defined_attributes"] if row["id"] == pair["left"]["id"])
        column = next(row for row in parsed["columns"] if row["id"] == pair["right"]["id"])
        assert (attribute["table_id"], attribute["expression"]) == (join["left_table_id"], "customer_id + 1")
        assert (column["model_table_id"], column["column_name"]) == (join["right_table_id"], "id")
    else:
        assert join["left_column_id"]
        assert join["right_column_id"]
    for forbidden in ("left_column", "right_column", "on_expression"):
        assert forbidden not in join


@pytest.mark.parametrize("second", ["parallel", "self", "duplicate", "reversed_duplicate"])
def test_yaml_import_applies_the_relationship_identity_rule(second):
    """Bug-14178 and Bug-14006: an imported model meets the editor's relationship rules.
    A self join and a repeat of a compound join (in either direction or key order)
    are refused before any write; a different relationship between the same tables
    stays legal."""
    from shared.model_snapshot.import_contracts import SnapshotSchemaError
    from shared.model_snapshot.preflight import validate_snapshot_values
    from shared.semantic.join_predicate import refuse_duplicate_relationships

    snap = _make_snapshot()
    fact_id, src = snap["tables"][0]["id"], snap["tables"][0]["source_id"]
    cust_table = str(uuid.uuid4())
    snap["tables"].append({
        "id": cust_table, "model_id": snap["model"]["id"], "source_id": src,
        "physical_name": "public.customers", "alias": "customers",
        "display_name": "Customers", "table_type": "dim_detail",
    })
    columns = {}
    for table_id, name in ((fact_id, "customer_id"), (fact_id, "company_id"),
                           (cust_table, "id"), (cust_table, "company_id")):
        columns[table_id, name] = str(uuid.uuid4())
        snap["columns"].append({"id": columns[table_id, name], "model_table_id": table_id,
                                "column_name": name, "data_type": "integer"})

    def pair(left, right):
        return {"left": {"kind": "physical", "id": columns[left]},
                "right": {"kind": "physical", "id": columns[right]}}

    compound = [pair((fact_id, "customer_id"), (cust_table, "id")),
                pair((fact_id, "company_id"), (cust_table, "company_id"))]
    first = {"id": str(uuid.uuid4()), "model_id": snap["model"]["id"], "left_table_id": fact_id,
             "right_table_id": cust_table, "join_type": "left", "key_pairs": compound}
    other = {**first, "id": str(uuid.uuid4())}
    if second == "parallel":
        other["key_pairs"] = compound[:1]
    elif second == "self":
        other.update(right_table_id=fact_id, key_pairs=[pair((fact_id, "customer_id"), (fact_id, "company_id"))])
    elif second == "reversed_duplicate":
        other.update(left_table_id=cust_table, right_table_id=fact_id, join_type="right",
                     key_pairs=[{"left": p["right"], "right": p["left"]} for p in reversed(compound)])
    snap["joins"] = [first, other]

    parsed = parse_model_yaml(snapshot_to_yaml(snap, connection_name="wh"))
    assert len(parsed["joins"]) == 2
    if second == "parallel":
        refuse_duplicate_relationships(parsed["joins"])
        return
    expected = "different table occurrences" if second == "self" else "already defined"
    with pytest.raises(SnapshotSchemaError, match=f"joins: Join .*{expected}"):
        validate_snapshot_values(parsed)


def test_parse_model_yaml_validates_required_fields():
    try:
        parse_model_yaml("not_a_model: true")
        assert False, "Should have raised"
    except YamlImportError as e:
        assert "model" in e.errors[0].lower()


# ---------------------------------------------------------------------------
# Bug-8139: a genuinely malformed YAML document (not a well-formed document
# missing a field -- an unparseable one) must raise YamlSyntaxError with
# line/column, not propagate a raw yaml.YAMLError. Pre-fix, `yaml.safe_load`
# in parse_model_yaml / parse_project_yaml had no try/except around it at
# all, so the underlying yaml.scanner.ScannerError / yaml.parser.ParserError
# escaped uncaught past every handler in yaml_export.py straight to
# FastAPI's default handler -- a 500, even though the bundle is malformed
# CLIENT input. These tests fail pre-fix with an *uncaught yaml.YAMLError*
# (not a clean assertion failure), which is itself the proof: the type the
# import endpoint's `except YamlImportError` handler is built to catch was
# never being raised.
# ---------------------------------------------------------------------------

def test_parse_model_yaml_malformed_syntax_raises_yaml_syntax_error_with_line_col():
    # A tab character where YAML forbids one -- a reliable scanner error
    # that PyYAML locates precisely.
    bad_yaml = "model:\n\tname: test\n"
    try:
        parse_model_yaml(bad_yaml)
        assert False, "Should have raised YamlSyntaxError"
    except YamlSyntaxError as e:
        assert e.line == 2
        assert e.column == 1
        assert "line 2" in e.errors[0]
        assert "column 1" in e.errors[0]


def test_parse_model_yaml_malformed_syntax_is_a_yaml_import_error():
    # YamlSyntaxError must satisfy the import endpoint's existing
    # `except YamlImportError` handler (services/model-service/src/api/
    # yaml_export.py::import_project_yaml), which maps it to HTTP 422, with
    # no further change needed there.
    bad_yaml = "model: [unclosed\n"
    try:
        parse_model_yaml(bad_yaml)
        assert False, "Should have raised"
    except YamlImportError as e:
        assert isinstance(e, YamlSyntaxError)


def test_parse_project_yaml_malformed_project_content_raises_yaml_syntax_error():
    bad_project = "project:\n\tname: acme\n"
    try:
        parse_project_yaml(bad_project, {})
        assert False, "Should have raised YamlSyntaxError"
    except YamlSyntaxError as e:
        assert e.line is not None
        assert e.column is not None


def test_parse_project_yaml_malformed_model_content_raises_yaml_syntax_error():
    # A malformed file under models/ must surface the same clean error as a
    # malformed project.yaml, identified via parse_model_yaml's own check.
    bad_model = "model:\n\tname: test\n"
    try:
        parse_project_yaml(
            "project:\n  name: acme\n", {"models/bad.yaml": bad_model}
        )
        assert False, "Should have raised YamlSyntaxError"
    except YamlSyntaxError as e:
        assert e.line == 2
        assert e.column == 1
        assert "models/bad.yaml" in e.errors[0]


def test_yaml_syntax_error_is_caught_by_existing_yaml_import_error_handlers():
    err = YamlSyntaxError("bad yaml", line=3, column=5)
    assert isinstance(err, YamlImportError)
    assert err.errors == ["bad yaml"]
    assert err.line == 3
    assert err.column == 5


def test_project_yaml_output():
    result = project_to_yaml(
        {"slug": "acme", "display_name": "Acme Corp"},
        [{"display_name": "warehouse", "connection_type": "postgresql"}],
    )
    doc = yaml.safe_load(result)
    assert doc["project"]["name"] == "acme"
    assert len(doc["connections"]) == 1
    assert doc["connections"][0]["type"] == "postgresql"


def test_diff_detects_added_measure():
    # differ matches entities by stable `id`; old/new must share ids, so derive
    # `new` from a deep copy of `old` rather than two independent snapshots.
    old = _make_snapshot()
    new = copy.deepcopy(old)
    new["measures"].append({
        "id": str(uuid.uuid4()),
        "model_id": new["model"]["id"],
        "name": "order_count",
        "display_name": "Order Count",
        "default_agg": "count_distinct",
        "measure_type": "standard",
    })
    result = diff_snapshots(old, new)
    added = [m for m in result["measures"]["added"] if m.get("name") == "order_count"]
    assert len(added) == 1


def test_diff_detects_removed_dimension():
    old = _make_snapshot()
    new = copy.deepcopy(old)
    new["dimensions"] = [d for d in new["dimensions"] if d["name"] != "customer_name"]
    result = diff_snapshots(old, new)
    removed = [d for d in result["dimensions"]["removed"] if d.get("name") == "customer_name"]
    assert len(removed) == 1


def test_diff_detects_modified_measure():
    old = _make_snapshot()
    new = copy.deepcopy(old)
    new["measures"][0]["default_agg"] = "average"
    result = diff_snapshots(old, new)
    modified = result["measures"]["changed"]
    assert len(modified) == 1
    assert "default_agg" in modified[0]["changes"]
    assert modified[0]["changes"]["default_agg"]["to"] == "average"


def test_diff_no_changes():
    snap = _make_snapshot()
    result = diff_snapshots(snap, snap)
    assert all(
        not (cat["added"] or cat["removed"] or cat["changed"])
        for cat in result.values()
    )


@pytest.mark.parametrize("period_date", ["physical_column", "calculated"])
def test_a_fiscal_hierarchy_keeps_its_calendar_and_start_month(period_date):
    """Bug-10838: a fiscal hierarchy (year starting in April) is still fiscal,
    with the same start month, after export and import."""
    snap = _make_snapshot()
    hierarchy = snap["hierarchies"][0]
    hierarchy.update({
        "type": "explicit", "dimension_kind": "time",
        "calendar_type": "fiscal", "fiscal_year_start_month": 4,
    })
    if period_date == "physical_column":
        hierarchy["date_config"] = {
            "source_attribute_id": hierarchy["levels"][0]["key_attribute_id"],
            "source_attribute_source": "physical_column",
        }
    else:
        attribute_id = str(uuid.uuid4())
        snap["user_defined_attributes"] = [{
            "id": attribute_id, "model_id": snap["model"]["id"],
            "table_id": snap["tables"][0]["id"], "name": "effective_day",
            "expression": '"order_date"', "output_data_type": "date", "validated": True,
        }]
        hierarchy["date_config"] = {
            "source_attribute_id": attribute_id,
            "source_attribute_source": "user_defined_attribute",
        }

    text = snapshot_to_yaml(snap, connection_name="main")
    exported = yaml.safe_load(text)["hierarchies"][0]
    assert exported["calendar"] == "fiscal"
    assert exported["fiscal_year_start_month"] == 4

    restored = parse_model_yaml(text)["hierarchies"][0]
    assert restored["calendar_type"] == "fiscal"
    assert restored["fiscal_year_start_month"] == 4
    assert "fiscal_start_month" not in restored


def test_a_file_written_with_the_older_fiscal_key_still_imports():
    snap = _make_snapshot()
    snap["hierarchies"][0].update({"type": "explicit", "calendar_type": "fiscal"})
    doc = yaml.safe_load(snapshot_to_yaml(snap, connection_name="main"))
    doc["hierarchies"][0]["fiscal_start_month"] = 7
    restored = parse_model_yaml(yaml.safe_dump(doc))["hierarchies"][0]
    assert restored["fiscal_year_start_month"] == 7
    assert "fiscal_start_month" not in restored


def test_a_stale_calculated_field_on_an_ordinary_level_does_not_block_the_export():
    """Bug-10856: a product hierarchy level whose calculated field is gone is
    exported by name and disclosed; the model still exports."""
    snap = _make_snapshot()
    hierarchy = snap["hierarchies"][0]
    hierarchy.update({"name": "Products", "type": "explicit", "dimension_kind": "standard"})
    hierarchy["levels"][0].update({
        "name": "Family", "key_attribute_id": str(uuid.uuid4()),
        "key_attribute_source": "user_defined_attribute",
    })
    doc = yaml.safe_load(snapshot_to_yaml(snap, connection_name="main"))
    assert doc["hierarchies"][0]["name"] == "Products"
    assert doc["hierarchies"][0]["levels"][0]["name"] == "Family"
    assert any("Products.Family" in line for line in doc["not_exported"])


def test_a_stale_calculated_key_with_a_declared_format_still_refuses_the_export():
    """What the file must carry faithfully is never exported by name only."""
    snap = _make_snapshot()
    hierarchy = snap["hierarchies"][0]
    hierarchy["levels"][0].update({
        "key_attribute_id": str(uuid.uuid4()),
        "key_attribute_source": "user_defined_attribute",
        "key_encoding": "year_integer",
    })
    with pytest.raises(YamlExportUnsupportedError):
        snapshot_to_yaml(snap, connection_name="main")


def test_bug_10929_measure_default_date_column_roundtrips():
    """A measure's default date dimension changes the number of a
    semi-additive measure; the file carries it by table and column.
    Bug-14549. A separate declaration travels even when a period rule already prevents summing.
    """
    snap = _make_snapshot()
    date_column = next(c for c in snap["columns"] if c["column_name"] == "order_date")
    measure = snap["measures"][0]
    measure["semi_additive_behavior"] = "last_non_empty"
    measure["is_additive"] = False
    measure["non_additive_declared"] = True
    measure["date_dimension_column_id"] = date_column["id"]

    text = snapshot_to_yaml(snap)
    doc = yaml.safe_load(text)
    exported = next(m for m in doc["measures"] if m["name"] == measure["name"])
    assert exported["default_date"] == {"table": "orders", "column": "order_date"}
    assert not any("date column" in line for line in doc.get("not_exported", []))

    restored = parse_model_yaml(text)
    restored_measure = next(m for m in restored["measures"] if m["name"] == measure["name"])
    restored_column = next(c for c in restored["columns"] if c["column_name"] == "order_date")
    assert restored_measure["date_dimension_column_id"] == restored_column["id"]
    assert restored_measure["semi_additive_behavior"] == "last_non_empty"
    assert restored_measure["non_additive_declared"] is True
    assert "date_dimension_uda_id" not in restored_measure


def test_bug_10929_measure_default_date_attribute_roundtrips():
    """A default date built from a calculated field travels with that field."""
    snap = _make_snapshot()
    table_id = snap["tables"][0]["id"]
    model_id = snap["model"]["id"]
    attribute_id = str(uuid.uuid4())
    snap["user_defined_attributes"] = [{
        "id": attribute_id, "model_id": model_id, "table_id": table_id,
        "name": "effective_day", "expression": '"order_date"',
        "output_data_type": "date", "validated": True,
    }]
    measure = snap["measures"][0]
    measure["semi_additive_behavior"] = "max"
    measure["is_additive"] = False
    measure["date_dimension_uda_id"] = attribute_id

    text = snapshot_to_yaml(snap)
    doc = yaml.safe_load(text)
    exported = next(m for m in doc["measures"] if m["name"] == measure["name"])
    assert exported["default_date"] == {
        "attribute": {"table": "orders", "name": "effective_day"},
    }
    assert attribute_id not in text

    restored = parse_model_yaml(text)
    restored_measure = next(m for m in restored["measures"] if m["name"] == measure["name"])
    restored_attribute = next(
        a for a in restored["user_defined_attributes"] if a["name"] == "effective_day"
    )
    assert restored_measure["date_dimension_uda_id"] == restored_attribute["id"]
    assert restored_attribute["output_data_type"] == "date"
    assert "date_dimension_column_id" not in restored_measure


def test_bug_10929_an_unknown_default_date_is_refused_on_import():
    snap = _make_snapshot()
    text = snapshot_to_yaml(snap)
    doc = yaml.safe_load(text)
    doc["measures"][0]["default_date"] = {"table": "no_such_table", "column": "d"}
    with pytest.raises(YamlImportError, match="default_date"):
        parse_model_yaml(yaml.safe_dump(doc))
    doc["measures"][0]["default_date"] = {"attribute": {"table": "orders", "name": "nope"}}
    with pytest.raises(YamlImportError, match="default_date"):
        parse_model_yaml(yaml.safe_dump(doc))


def _two_time_hierarchies(default_names: set[str]) -> dict:
    snap = _make_snapshot()
    first = snap["hierarchies"][0]
    first.update({"dimension_kind": "time", "is_default_time": first["name"] in default_names})
    second = copy.deepcopy(first)
    second.update({
        "id": str(uuid.uuid4()), "name": "Second calendar",
        "is_default_time": "Second calendar" in default_names,
    })
    for level in second["levels"]:
        level.update({"id": str(uuid.uuid4()), "hierarchy_id": second["id"]})
    snap["hierarchies"].append(second)
    return snap


def test_the_default_time_hierarchy_roundtrips_and_is_written_once():
    """The modeller's choice of the model's default time hierarchy survives
    export and import, and only the chosen hierarchy carries the key."""
    snap = _two_time_hierarchies({"Second calendar"})
    text = snapshot_to_yaml(snap, connection_name="main")
    exported = {h["name"]: h for h in yaml.safe_load(text)["hierarchies"]}
    assert exported["Second calendar"]["default_time_hierarchy"] is True
    assert [n for n, h in exported.items() if "default_time_hierarchy" in h] == [
        "Second calendar"
    ]

    restored = {h["name"]: h for h in parse_model_yaml(text)["hierarchies"]}
    assert restored["Second calendar"]["is_default_time"] is True
    assert not restored[snap["hierarchies"][0]["name"]].get("is_default_time")


def test_a_file_that_marks_two_default_time_hierarchies_is_refused():
    snap = _two_time_hierarchies({"Second calendar"})
    doc = yaml.safe_load(snapshot_to_yaml(snap, connection_name="main"))
    for hierarchy in doc["hierarchies"]:
        hierarchy["default_time_hierarchy"] = True
    with pytest.raises(YamlImportError, match="both marked as the default time"):
        parse_model_yaml(yaml.safe_dump(doc))


def test_a_default_time_mark_on_a_hierarchy_that_is_not_a_time_hierarchy_is_refused():
    snap = _make_snapshot()
    snap["hierarchies"][0].update({"type": "explicit", "dimension_kind": "geo"})
    doc = yaml.safe_load(snapshot_to_yaml(snap, connection_name="main"))
    doc["hierarchies"][0]["default_time_hierarchy"] = True
    with pytest.raises(YamlImportError, match="is not a time hierarchy"):
        parse_model_yaml(yaml.safe_dump(doc))


def test_the_models_default_drill_through_columns_roundtrip_by_name():
    """Bug-11005: the model's default drill-through columns are written as
    dimension names, in the modeller's order, and come back as the ids of the
    imported dimensions."""
    snap = _make_snapshot()
    names = [d["name"] for d in snap["dimensions"]]
    assert len(names) >= 2
    chosen = [names[1], names[0]]
    by_name = {d["name"]: d["id"] for d in snap["dimensions"]}
    snap["model"]["default_drill_dimension_ids"] = [by_name[n] for n in chosen]

    text = snapshot_to_yaml(snap, connection_name="main")
    assert yaml.safe_load(text)["model"]["default_drill_through"] == chosen

    restored = parse_model_yaml(text)
    restored_names = {d["id"]: d["name"] for d in restored["dimensions"]}
    assert [
        restored_names[i] for i in restored["model"]["default_drill_dimension_ids"]
    ] == chosen


def test_a_default_drill_through_column_that_is_not_a_dimension_is_refused():
    snap = _make_snapshot()
    doc = yaml.safe_load(snapshot_to_yaml(snap, connection_name="main"))
    doc["model"]["default_drill_through"] = ["no_such_field"]
    with pytest.raises(YamlImportError, match="no_such_field"):
        parse_model_yaml(yaml.safe_dump(doc))


def test_yaml_round_trip_keeps_dimension_alias_calculations_and_model_settings():
    """Guard for Bug-14589, Bug-14588, Bug-14587, Bug-14586 and Bug-14771."""
    snapshot = _make_lossy_snapshot()
    fact, canonical = snapshot["tables"]
    alias_id, alias_col_id, calc_id = [str(uuid.uuid4()) for _ in range(3)]
    amount, date, _, canonical_key = snapshot["columns"]
    amount.update(
        data_type="numeric(18,2)", is_primary_key=True, is_nullable=False,
        display_name="Order amount", description="Before tax",
    )
    date["data_type"] = "timestamp without time zone"
    snapshot["tables"].append({
        **canonical, "id": alias_id, "alias": "billing_region",
        "alias_of_table_id": canonical["id"], "display_name": "Billing Region",
    })
    snapshot["columns"].append({
        **canonical_key, "id": alias_col_id, "model_table_id": alias_id,
        "alias_of_column_id": canonical_key["id"],
    })
    snapshot["joins"][0].update(right_table_id=alias_id, right_column_id=alias_col_id)
    snapshot["user_defined_attributes"].append({
        "id": calc_id, "table_id": fact["id"], "name": "net_amount",
        "expression": "amount * 0.9", "output_data_type": "numeric", "validated": True,
    })
    snapshot["dimensions"][0]["time_grain"] = "day"
    snapshot["dimensions"].append({
        "id": str(uuid.uuid4()), "name": "net_amount", "user_defined_attribute_id": calc_id,
    })
    snapshot["measures"].append({
        "id": str(uuid.uuid4()), "name": "total_net", "user_defined_attribute_id": calc_id,
        "default_agg": "sum",
    })
    period = snapshot["hierarchies"][0]
    period["levels"][0].update(description="Trading year", allowed_time_calcs=["period_to_date"])
    snapshot["measures"][1]["hierarchy_id"] = period["id"]
    snapshot["model"].update(max_aggregates=0, aggregations_enabled=False, include_all_measures=False)
    snapshot["model_alias_map"] = {"alias_map": {"sales": "revenue"}}
    period["segment_config"] = {"mode": "delimiter"}

    restored = parse_model_yaml(snapshot_to_yaml(snapshot))
    tables = {row["alias"]: row for row in restored["tables"]}
    restored_alias, restored_canonical = tables["billing_region"], tables["regions"]
    assert restored_alias["alias_of_table_id"] == restored_canonical["id"]
    assert restored_alias["display_name"] == "Billing Region"
    columns = {(row["model_table_id"], row["column_name"]): row for row in restored["columns"]}
    alias_column = columns[(restored_alias["id"], "id")]
    assert alias_column["alias_of_column_id"] == columns[(restored_canonical["id"], "id")]["id"]
    assert restored["joins"][0]["right_column_id"] == alias_column["id"]
    restored_amount = columns[(tables["sales"]["id"], "amount")]
    assert (
        restored_amount["data_type"], restored_amount["is_primary_key"],
        restored_amount["is_nullable"], restored_amount["display_name"], restored_amount["description"],
    ) == ("numeric(18,2)", True, False, "Order amount", "Before tax")
    assert columns[(tables["sales"]["id"], "sale_date")]["data_type"] == "timestamp without time zone"
    dims = {row["name"]: row for row in restored["dimensions"]}
    measures = {row["name"]: row for row in restored["measures"]}
    calc = next(row for row in restored["user_defined_attributes"] if row["name"] == "net_amount")
    assert calc["expression"] == "amount * 0.9"
    assert [ref["column_id"] for ref in restored["uda_column_refs"] if ref["attribute_id"] == calc["id"]] == [
        restored_amount["id"]
    ]
    assert dims["net_amount"]["user_defined_attribute_id"] == calc["id"]
    assert measures["total_net"]["user_defined_attribute_id"] == calc["id"]
    assert dims["sale_date"]["time_grain"] == "day"
    assert measures["revenue_ytd"]["hierarchy_id"] == restored["hierarchies"][0]["id"]
    level = restored["hierarchies"][0]["levels"][0]
    assert (level["description"], level["allowed_time_calcs"]) == ("Trading year", ["period_to_date"])
    model = restored["model"]
    assert (model["max_aggregates"], model["aggregations_enabled"], model["include_all_measures"]) == (0, False, False)
    assert any("phrase-to-field map" in loss for loss in restored["declared_losses"])
    assert any("segmented hierarchies" in loss for loss in restored["declared_losses"])


@pytest.mark.parametrize("reference", [
    "dimensions", "measures", "dimension_attribute", "measure_attribute", "default_date_attribute",
    "period_date", "period_attribute", "column", "from", "level_attribute",
])
def test_yaml_names_an_unknown_field_table(reference):
    """Guard for Bug-14772 and Bug-17876."""
    doc = {
        "model": {"name": "sales"},
        "tables": [{"name": "orders", "columns": [{"name": "ordered_at", "data_type": "date"}]}],
    }
    attribute = {"table": "ordres", "name": "ordered_at"}
    if reference in {"dimensions", "measures"}:
        doc[reference] = [{"name": "total_orders", "table": "ordres", "column": "id"}]
        context = "total_orders"
    elif reference == "dimension_attribute":
        doc["dimensions"] = [{"name": "ordered_at", "attribute": attribute}]
        context = "Dimension 'ordered_at'"
    elif reference == "measure_attribute":
        doc["measures"] = [{"name": "total_orders", "attribute": attribute}]
        context = "Measure 'total_orders'"
    elif reference == "default_date_attribute":
        doc["measures"] = [{
            "name": "total_orders", "table": "orders", "column": "id", "default_date": {"attribute": attribute},
        }]
        context = "total_orders.*default_date"
    else:
        hierarchy = {
            "name": "Order calendar", "type": "date", "period_date": "orders.ordered_at",
            "levels": [{"name": "Day", "column": "orders.ordered_at", "grain": "day"}],
        }
        doc["hierarchies"] = [hierarchy]
        if reference == "period_date":
            hierarchy["period_date"] = "ordres.ordered_at"
            context = "Order calendar.*period_date"
        elif reference == "period_attribute":
            hierarchy["period_date"] = {"attribute": attribute}
            context = "Order calendar.*period_date"
        elif reference == "column":
            hierarchy["levels"][0]["column"] = "ordres.ordered_at"
            context = "Order calendar.*Day.*column"
        elif reference == "level_attribute":
            hierarchy["levels"].append({"name": "Year", "attribute": attribute, "grain": "year"})
            context = "Order calendar.*Year.*attribute"
        else:
            hierarchy["levels"].append({
                "name": "Year", "derived": True, "from": "ordres.ordered_at",
                "expression": "EXTRACT(YEAR FROM ordered_at)", "output_type": "integer", "grain": "year",
            })
            context = "Order calendar.*Year.*from"

    with pytest.raises(YamlImportError, match=rf"models/sales\.yaml.*{context}.*unknown table 'ordres'"):
        parse_project_yaml("project: {name: p}", {"models/sales.yaml": yaml.safe_dump(doc)})


@pytest.mark.parametrize("data_type", [None, "", "   ", True, "x" * 65])
def test_yaml_rejects_an_explicit_invalid_source_type(data_type):
    """Guard for Bug-14586 and Bug-17875."""
    doc = {
        "model": {"name": "sales"},
        "tables": [{"name": "orders", "columns": [{"name": "amount", "data_type": data_type}]}],
    }
    with pytest.raises(YamlImportError, match="orders.amount.*data_type"):
        parse_model_yaml(yaml.safe_dump(doc))


def test_yaml_reports_a_retired_calculation_without_creating_an_empty_dimension():
    """Guard for Bug-14588."""
    snapshot = _make_snapshot()
    dimension = snapshot["dimensions"][0]
    dimension.update(calc_expression="UPPER(customer_name)", source_column_id=None)
    snapshot["model"]["default_drill_dimension_ids"] = [dimension["id"]]

    restored = parse_model_yaml(snapshot_to_yaml(snapshot))

    assert dimension["name"] not in {row["name"] for row in restored["dimensions"]}
    assert restored["model"]["default_drill_dimension_ids"] is None
    assert any(dimension["name"] in loss and "direct expressions" in loss for loss in restored["declared_losses"])
