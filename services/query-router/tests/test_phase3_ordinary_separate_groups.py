"""Ordinary separate-FactGroup composition without a published SemanticProgram."""
from __future__ import annotations

import types
import uuid

import pytest

from src.ir.logical_query import LogicalQuery, UnsupportedComposedQueryError
from src.parsing.sql_parser import parse_sql_to_ir
from src.semantic.snapshot_resolver import (
    DeployedShape,
    build_ordinary_separate_group_program,
)


def _id() -> str:
    return str(uuid.uuid4())


def _shape_two_groups():
    model_id = uuid.uuid4()
    sales_table, budget_table = _id(), _id()
    sales_col, budget_col = _id(), _id()
    sales_dim_col, budget_dim_col = _id(), _id()
    sales_group, budget_group = _id(), _id()
    sales_measure, budget_measure = uuid.uuid4(), uuid.uuid4()
    sales_dim, budget_dim = uuid.uuid4(), uuid.uuid4()
    conformed_id = uuid.uuid4()
    sales_binding, budget_binding = _id(), _id()
    shape = DeployedShape(
        measures=[
            types.SimpleNamespace(
                id=sales_measure,
                name="actual_sales",
                default_agg="sum",
                source_column_id=sales_col,
                measure_type="standard",
            ),
            types.SimpleNamespace(
                id=budget_measure,
                name="budget",
                default_agg="sum",
                source_column_id=budget_col,
                measure_type="standard",
            ),
        ],
        dimensions=[
            types.SimpleNamespace(
                id=sales_dim, name="sales_region_key", source_column_id=sales_dim_col,
            ),
            types.SimpleNamespace(
                id=budget_dim, name="budget_region_code", source_column_id=budget_dim_col,
            ),
        ],
        hidden_column_ids=set(),
        physical_columns_all=set(),
        physical_columns_visible=set(),
        tables_by_id={
            sales_table: {"id": sales_table, "table_type": "fact"},
            budget_table: {"id": budget_table, "table_type": "fact"},
        },
        columns_by_id={
            sales_col: {
                "id": sales_col,
                "model_table_id": sales_table,
                "column_name": "amount",
                "data_type": "numeric",
            },
            budget_col: {
                "id": budget_col,
                "model_table_id": budget_table,
                "column_name": "amount",
                "data_type": "numeric",
            },
            sales_dim_col: {
                "id": sales_dim_col,
                "model_table_id": sales_table,
                "column_name": "sales_region_key",
                "data_type": "integer",
            },
            budget_dim_col: {
                "id": budget_dim_col,
                "model_table_id": budget_table,
                "column_name": "budget_region_code",
                "data_type": "integer",
            },
        },
        dimensions_by_id={
            str(sales_dim): types.SimpleNamespace(
                id=sales_dim, name="sales_region_key", source_column_id=sales_dim_col,
            ),
            str(budget_dim): types.SimpleNamespace(
                id=budget_dim, name="budget_region_code", source_column_id=budget_dim_col,
            ),
        },
        fact_groups=[
            {
                "id": sales_group,
                "table_bindings": [{"model_table_id": sales_table}],
            },
            {
                "id": budget_group,
                "table_bindings": [{"model_table_id": budget_table}],
            },
        ],
        conformed_dimensions=[{
            "id": str(conformed_id),
            "name": "shared_region",
            "bindings": [
                {
                    "id": sales_binding,
                    "model_id": str(model_id),
                    "fact_group_id": sales_group,
                    "dimension_id": str(sales_dim),
                    "conformed_dimension_id": str(conformed_id),
                },
                {
                    "id": budget_binding,
                    "model_id": str(model_id),
                    "fact_group_id": budget_group,
                    "dimension_id": str(budget_dim),
                    "conformed_dimension_id": str(conformed_id),
                },
            ],
        }],
        conformed_bindings_by_id={
            sales_binding: {
                "id": sales_binding,
                "model_id": str(model_id),
                "fact_group_id": sales_group,
                "dimension_id": str(sales_dim),
                "conformed_dimension_id": str(conformed_id),
            },
            budget_binding: {
                "id": budget_binding,
                "model_id": str(model_id),
                "fact_group_id": budget_group,
                "dimension_id": str(budget_dim),
                "conformed_dimension_id": str(conformed_id),
            },
        },
        semantic_programs=[],
    )
    model = types.SimpleNamespace(
        id=model_id,
        display_name="Sales",
        slug="phase3orders",
        deployed_version_id=uuid.uuid4(),
    )
    return model, shape, sales_group, budget_group, sales_measure, budget_measure


def _query(measures, dimensions):
    return LogicalQuery(
        model_id="model-1",
        protocol="jdbc",
        raw_query="SELECT 1",
        requested_measures=list(measures),
        requested_dimensions=list(dimensions),
        filters=[],
        grain=list(dimensions),
        order_by=[],
        limit=None,
        offset=None,
        query_fingerprint="ordinary-separate-test",
    )


def test_ordinary_separate_groups_build_without_published_program():
    model, shape, sales_group, budget_group, sales_measure, budget_measure = _shape_two_groups()
    selected = build_ordinary_separate_group_program(
        model=model,
        shape=shape,
        logical_query=_query(
            ["actual_sales", "budget"],
            ["shared_region"],
        ),
    )
    assert selected is not None
    assert selected.declaration.get("ordinary_derived") is True
    program = selected.semantic_program
    assert program["kind"] == "table_program"
    assert program["output"]["shape"] == "row_aligned"
    assert [column["name"] for column in program["output"]["columns"]] == [
        "actual_sales",
        "budget",
    ]
    assert {operand["fact_group_id"] for operand in program["operands"]} == {
        sales_group,
        budget_group,
    }
    assert shape.semantic_programs == []


def test_ordinary_single_group_returns_none_for_legacy_path():
    model, shape, sales_group, _budget_group, sales_measure, _budget_measure = _shape_two_groups()
    selected = build_ordinary_separate_group_program(
        model=model,
        shape=shape,
        logical_query=_query(["actual_sales"], ["shared_region"]),
    )
    assert selected is None


@pytest.mark.parametrize("aggregate", ["SUM", "AVG", "MIN", "MAX"])
@pytest.mark.parametrize("otherwise", ["0", "NULL"])
@pytest.mark.parametrize("condition_field", ["sales_region_key", "unknown_field"])
def test_bug10947_aggregate_read_inventory_defers_to_ordinary_binding(
    aggregate, otherwise, condition_field,
):
    model, shape, *_ = _shape_two_groups()
    query = parse_sql_to_ir(
        f"SELECT {aggregate}(CASE WHEN {condition_field} = 1 "
        f"THEN actual_sales ELSE {otherwise} END) AS amount FROM phase3orders",
        str(model.id),
    )
    # These reads must survive for the persona-owned binder, including unknown
    # fields. They are not all semantic measures or composition operands.
    assert set(query.requested_measures) == {"actual_sales", condition_field}
    assert build_ordinary_separate_group_program(
        model=model, shape=shape, logical_query=query,
    ) is None
    assert set(query.requested_measures) == {"actual_sales", condition_field}


def test_bug10947_parsed_ordinary_measures_still_compose_separate_groups():
    model, shape, sales_group, budget_group, *_ = _shape_two_groups()
    query = parse_sql_to_ir(
        "SELECT shared_region, SUM(actual_sales), SUM(budget) "
        "FROM phase3orders GROUP BY shared_region", str(model.id),
    )
    selected = build_ordinary_separate_group_program(
        model=model, shape=shape, logical_query=query,
    )
    assert selected is not None
    assert {operand["fact_group_id"] for operand in selected.semantic_program["operands"]} == {
        sales_group, budget_group,
    }


def test_row_count_follows_the_other_measures_single_group():
    model, shape, *_ = _shape_two_groups()
    assert build_ordinary_separate_group_program(
        model=model,
        shape=shape,
        logical_query=_query(["actual_sales", "__row_count"], ["shared_region"]),
    ) is None


def test_single_fact_group_row_count_keeps_ordinary_route():
    model, shape, sales_group, *_ = _shape_two_groups()
    shape.fact_groups = [group for group in shape.fact_groups if group["id"] == sales_group]
    assert build_ordinary_separate_group_program(
        model=model,
        shape=shape,
        logical_query=_query(["actual_sales", "__row_count"], ["shared_region"]),
    ) is None


def test_row_count_with_measures_from_two_groups_is_refused():
    model, shape, *_ = _shape_two_groups()
    with pytest.raises(UnsupportedComposedQueryError, match=r"COUNT\(\*\).*no single row population"):
        build_ordinary_separate_group_program(
            model=model,
            shape=shape,
            logical_query=_query(
                ["actual_sales", "budget", "__row_count"], ["shared_region"],
            ),
        )


def test_ordinary_separate_groups_refuse_without_compatible_identity():
    """No operand binds the requested identity → still refuse."""
    model, shape, *_rest = _shape_two_groups()
    shape.conformed_bindings_by_id = {}
    shape.conformed_dimensions[0]["bindings"] = []
    with pytest.raises(UnsupportedComposedQueryError, match="no exact common grouping"):
        build_ordinary_separate_group_program(
            model=model,
            shape=shape,
            logical_query=_query(
                ["actual_sales", "budget"],
                ["shared_region"],
            ),
        )


def test_ordinary_separate_allows_fully_unbound_operand_as_nonconformed():
    """One group without a binding may contribute NULL; siblings keep grain."""
    model, shape, sales_group, budget_group, *_rest = _shape_two_groups()
    # Drop only the budget group's shared_region binding.
    budget_binding_ids = [
        key
        for key, binding in shape.conformed_bindings_by_id.items()
        if str(binding.get("fact_group_id")) == budget_group
    ]
    assert budget_binding_ids
    for key in budget_binding_ids:
        del shape.conformed_bindings_by_id[key]
    shape.conformed_dimensions[0]["bindings"] = [
        binding
        for binding in shape.conformed_dimensions[0]["bindings"]
        if str(binding.get("fact_group_id")) != budget_group
    ]

    selected = build_ordinary_separate_group_program(
        model=model,
        shape=shape,
        logical_query=_query(
            ["actual_sales", "budget"],
            ["shared_region"],
        ),
    )
    assert selected is not None
    by_group = {
        operand["fact_group_id"]: operand
        for operand in selected.semantic_program["operands"]
    }
    assert by_group[sales_group]["dimension_bindings"]
    assert by_group[budget_group]["dimension_bindings"] == []
    # Alignment still names the identity that sales binds.
    assert [
        item["conformed_dimension_id"]
        for item in selected.semantic_program["output"]["alignment"]
    ] == [
        by_group[sales_group]["dimension_bindings"][0]["conformed_dimension_id"]
    ]


def test_ordinary_separate_defers_when_combined_group_covers_all_despite_alias_overlap():
    """Complete-request selection wins over measure-only sole-group refusal.

    Sales belongs to both a combined Sales/Budget group and an alias-only Sales
    group. Budget belongs only to the combined group. Separate-group composition
    must return None so the ordinary selector can choose the combined group.
    """
    model, shape, sales_group, budget_group, sales_measure, budget_measure = _shape_two_groups()
    sales_col = shape.measures[0].source_column_id
    budget_col = shape.measures[1].source_column_id
    sales_table = shape.columns_by_id[sales_col]["model_table_id"]
    budget_table = shape.columns_by_id[budget_col]["model_table_id"]

    alias_table = _id()
    alias_group = _id()
    alias_sales_col = _id()
    alias_dim_col = _id()
    sales_dim_col = shape.dimensions[0].source_column_id
    shape.tables_by_id[alias_table] = {
        "id": alias_table,
        "table_type": "fact",
        "alias_of_table_id": sales_table,
    }
    shape.columns_by_id[alias_sales_col] = {
        "id": alias_sales_col,
        "model_table_id": alias_table,
        "column_name": "amount",
        "data_type": "numeric",
    }
    shape.columns_by_id[alias_dim_col] = {
        "id": alias_dim_col,
        "model_table_id": alias_table,
        "column_name": "sales_region_key",
        "data_type": "integer",
    }
    # Combined group covers Sales + Budget; alias group covers Sales only.
    shape.fact_groups = [
        {
            "id": sales_group,
            "table_bindings": [
                {"model_table_id": sales_table},
                {"model_table_id": budget_table},
            ],
        },
        {
            "id": alias_group,
            "table_bindings": [{"model_table_id": alias_table}],
        },
        {
            "id": budget_group,
            "table_bindings": [{"model_table_id": budget_table}],
        },
    ]
    # Budget measure only on budget table/group lineage; sales still on sales.
    # Combined group includes both tables so it covers both measures.
    selected = build_ordinary_separate_group_program(
        model=model,
        shape=shape,
        logical_query=_query(["actual_sales", "budget"], ["shared_region"]),
    )
    assert selected is None


def test_ordinary_separate_still_builds_when_no_group_covers_all_measures():
    model, shape, sales_group, budget_group, *_rest = _shape_two_groups()
    selected = build_ordinary_separate_group_program(
        model=model,
        shape=shape,
        logical_query=_query(["actual_sales", "budget"], ["shared_region"]),
    )
    assert selected is not None
    program = selected.semantic_program
    assert len(program["operands"]) == 2
    assert {op["fact_group_id"] for op in program["operands"]} == {
        sales_group, budget_group,
    }


def test_ordinary_separate_measure_subset_preserves_requested_order():
    """Caller measure order/subset is the output column order; no SP required."""
    model, shape, sales_group, budget_group, sales_measure, budget_measure = _shape_two_groups()
    # Add a second sales-group measure so the request can omit it.
    units_col = _id()
    units_measure = uuid.uuid4()
    sales_table = shape.columns_by_id[shape.measures[0].source_column_id]["model_table_id"]
    shape.columns_by_id[units_col] = {
        "id": units_col,
        "model_table_id": sales_table,
        "column_name": "units",
        "data_type": "numeric",
    }
    shape.measures.append(
        types.SimpleNamespace(
            id=units_measure,
            name="units",
            default_agg="sum",
            source_column_id=units_col,
            measure_type="standard",
        )
    )
    selected = build_ordinary_separate_group_program(
        model=model,
        shape=shape,
        logical_query=_query(["budget", "actual_sales"], ["shared_region"]),
    )
    assert selected is not None
    columns = [column["name"] for column in selected.semantic_program["output"]["columns"]]
    assert columns == ["budget", "actual_sales"]
    assert {op["fact_group_id"] for op in selected.semantic_program["operands"]} == {
        sales_group,
        budget_group,
    }


def test_ordinary_separate_refuses_distinct_date_roles_without_conformed_identity():
    """Same physical Date/hierarchy across groups is not automatic conformance.

    Sales Date and Forecast Date remain distinct unless an explicit
    ConformedDimension identity binds both groups.
    """
    model, shape, sales_group, budget_group, *_rest = _shape_two_groups()
    # Rename the shared identity away and leave only local date dimensions
    # that happen to share a hierarchy on the same physical key family.
    sales_dim = next(iter(shape.dimensions_by_id.values()))
    budget_dim = list(shape.dimensions_by_id.values())[1]
    sales_dim.name = "sales_date"
    budget_dim.name = "forecast_date"
    shape.dimensions[0].name = "sales_date"
    shape.dimensions[1].name = "forecast_date"
    date_key = shape.dimensions[0].source_column_id
    forecast_key = shape.dimensions[1].source_column_id
    shape.hierarchy_rows = [{
        "id": _id(),
        "name": "Calendar",
        "levels": [
            {
                "id": _id(),
                "name": "Day",
                "ordinal": 0,
                "key_attribute_source": "physical_column",
                "key_attribute_id": date_key,
            },
            {
                "id": _id(),
                "name": "DayForecast",
                "ordinal": 0,
                "key_attribute_source": "physical_column",
                "key_attribute_id": forecast_key,
            },
        ],
    }]
    # No ConformedDimension named for either role (and no shared identity).
    shape.conformed_dimensions = []
    shape.conformed_bindings_by_id = {}

    with pytest.raises(
        UnsupportedComposedQueryError,
        match="cannot be used across the asked fact groups",
    ):
        build_ordinary_separate_group_program(
            model=model,
            shape=shape,
            logical_query=_query(
                ["actual_sales", "budget"],
                ["sales_date"],
            ),
        )

    # Even requesting a made-up shared name must not invent conformance from
    # the shared hierarchy alone.
    with pytest.raises(
        UnsupportedComposedQueryError,
        match="cannot be used across the asked fact groups",
    ):
        build_ordinary_separate_group_program(
            model=model,
            shape=shape,
            logical_query=_query(
                ["actual_sales", "budget"],
                ["shared_date"],
            ),
        )


def test_ordinary_separate_does_not_auto_bind_distinct_roles_to_one_identity():
    """An identity bound to only one role/group does not pull the other role in."""
    model, shape, sales_group, budget_group, *_rest = _shape_two_groups()
    # Keep shared_region identity but only the sales group binding — budget
    # has a different local date dimension and no binding to shared_region.
    # (F5 already allows unbound budget as non_conformed when sales binds.)
    # Here both groups have incompatible *role* names requested together.
    shape.dimensions[0].name = "sales_date"
    shape.dimensions_by_id[str(shape.dimensions[0].id)].name = "sales_date"
    # Requesting sales_date: unknown as conformed identity (identity is still
    # named shared_region).
    with pytest.raises(
        UnsupportedComposedQueryError,
        match="cannot be used across the asked fact groups",
    ):
        build_ordinary_separate_group_program(
            model=model,
            shape=shape,
            logical_query=_query(
                ["actual_sales", "budget"],
                ["sales_date"],
            ),
        )


def test_separate_groups_disambiguates_measure_overlap_via_requested_bindings():
    """M4/F1: overlapping Sales membership is not final ambiguity when only one
    Sales group binds the requested shared dimension."""
    model, shape, sales_group, budget_group, sales_measure, budget_measure = (
        _shape_two_groups()
    )
    sales_col = shape.measures[0].source_column_id
    sales_table = shape.columns_by_id[sales_col]["model_table_id"]
    alias_group = _id()
    shape.fact_groups.append(
        {
            "id": alias_group,
            "table_bindings": [{"model_table_id": sales_table}],
        }
    )

    selected = build_ordinary_separate_group_program(
        model=model,
        shape=shape,
        logical_query=_query(
            ["actual_sales", "budget"],
            ["shared_region"],
        ),
    )
    assert selected is not None
    sales_ops = [
        op
        for op in selected.semantic_program["operands"]
        if str(sales_measure) in {str(m) for m in op["measure_ids"]}
    ]
    assert len(sales_ops) == 1
    assert sales_ops[0]["fact_group_id"] == sales_group
    assert sales_ops[0]["fact_group_id"] != alias_group


def test_bug10445_counted_outputs_are_declared_bigint():
    """Bug-10445: a drill-across COUNT is an integer column, not NUMERIC.

    The requested aggregation decides (COUNT over a SUM measure); with no
    aggregate named, the measure's default aggregation decides.
    """
    from src.ir.logical_query import SelectExpression

    model, shape, *_rest = _shape_two_groups()
    query = _query(["actual_sales", "budget"], ["shared_region"])
    query.select_expressions = [
        SelectExpression(
            raw_text='COUNT("actual_sales")', alias="actual_sales",
            classification="analytical", agg_function="count",
            inner_column="actual_sales", inner_literal=None,
        ),
        SelectExpression(
            raw_text='SUM("budget")', alias="budget",
            classification="analytical", agg_function="sum",
            inner_column="budget", inner_literal=None,
        ),
    ]
    selected = build_ordinary_separate_group_program(
        model=model, shape=shape, logical_query=query,
    )
    types_by_name = {
        c["name"]: c["data_type"] for c in selected.semantic_program["output"]["columns"]
    }
    assert types_by_name == {"actual_sales": "bigint", "budget": "numeric"}

    shape.measures[1].default_agg = "count_distinct"
    selected = build_ordinary_separate_group_program(
        model=model, shape=shape,
        logical_query=_query(["actual_sales", "budget"], ["shared_region"]),
    )
    types_by_name = {
        c["name"]: c["data_type"] for c in selected.semantic_program["output"]["columns"]
    }
    assert types_by_name == {"actual_sales": "numeric", "budget": "bigint"}
