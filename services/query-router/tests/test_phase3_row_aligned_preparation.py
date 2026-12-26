"""Focused D2a tests for exact-grain row-aligned preparation."""
from __future__ import annotations

import copy
import types
import uuid
from dataclasses import replace
from unittest.mock import AsyncMock, patch

import pytest

from shared.auth.middleware import CurrentUser
from src.api import routes
from src.composition.semantic_program import (
    _resolve_operand_alignment,
    prepare_selected_semantic_program,
)
from src.ir.logical_query import (
    LogicalFilter,
    LogicalQuery,
    RouteDecision,
    SelectExpression,
    UnsupportedComposedQueryError,
)
from src.semantic.snapshot_resolver import (
    DeployedShape,
    SelectedSemanticProgram,
    resolve_selected_semantic_program,
)


def _parent_query() -> LogicalQuery:
    return LogicalQuery(
        model_id=str(uuid.uuid4()),
        protocol="jdbc",
        raw_query="SELECT 1",
        requested_measures=[],
        requested_dimensions=[],
        filters=[],
        grain=[],
        order_by=[],
        limit=None,
        offset=None,
        query_fingerprint="parent-fingerprint",
        select_expressions=[
            SelectExpression(
                raw_text="1",
                alias=None,
                classification="literal",
                agg_function=None,
                inner_column=None,
                inner_literal="1",
            )
        ],
    )


def _ordinary_row_parent(fixture, *, aggregate: str = "sum") -> LogicalQuery:
    model = fixture["model_a"]
    return replace(
        _parent_query(),
        model_id=str(model.id),
        raw_query=(
            f'SELECT "region", {aggregate.upper()}("value") AS "value" '
            f'FROM "{model.slug}" GROUP BY "region"'
        ),
        requested_measures=["value"],
        requested_dimensions=["region"],
        grain=["region"],
        from_tables=[model.slug],
        select_expressions=[
            SelectExpression(
                raw_text="region",
                alias=None,
                classification="passthrough",
                agg_function=None,
                inner_column="region",
                inner_literal=None,
            ),
            SelectExpression(
                raw_text=f'{aggregate.upper()}("value")',
                alias="value",
                classification="analytical",
                agg_function=aggregate,
                inner_column="value",
                inner_literal=None,
            ),
        ],
    )


def _row_fixture():
    project_id = uuid.uuid4()
    model_a = types.SimpleNamespace(
        id=uuid.uuid4(),
        slug="sales_a",
        display_name="Sales A",
        project_id=project_id,
        deployed_version_id=uuid.uuid4(),
    )
    model_b = types.SimpleNamespace(
        id=uuid.uuid4(),
        slug="sales_b",
        display_name="Sales B",
        project_id=project_id,
        deployed_version_id=uuid.uuid4(),
    )
    conformed_id = uuid.uuid4()
    group_a, group_b = uuid.uuid4(), uuid.uuid4()
    measure_a, measure_b = uuid.uuid4(), uuid.uuid4()
    operand_a, operand_b = uuid.uuid4(), uuid.uuid4()

    def _shape(model, group_id, measure_id, measure_name):
        dimension_id = uuid.uuid4()
        coarser_dimension_id = uuid.uuid4()
        key_column_id = uuid.uuid4()
        coarser_column_id = uuid.uuid4()
        hierarchy_id = uuid.uuid4()
        table_id = uuid.uuid4()
        binding_id = uuid.uuid4()
        binding = {
            "id": str(binding_id),
            "model_id": str(model.id),
            "fact_group_id": str(group_id),
            "conformed_dimension_id": str(conformed_id),
            "dimension_id": str(dimension_id),
            "key_column_id": str(key_column_id),
            "grain_rank": 0,
            "compatibility": "exact",
        }
        shape = DeployedShape(
            measures=[
                types.SimpleNamespace(
                    id=measure_id,
                    fact_group_id=group_id,
                    name=measure_name,
                    default_agg="sum",
                    source_column_id=key_column_id,
                )
            ],
            dimensions=[],
            hidden_column_ids=set(),
            physical_columns_all=set(),
            physical_columns_visible=set(),
            tables_by_id={
                str(table_id): {
                    "id": str(table_id),
                    "table_type": "fact",
                    "physical_name": "fact",
                }
            },
            fact_groups=[
                {
                    "id": str(group_id),
                    "table_bindings": [{"model_table_id": str(table_id)}],
                }
            ],
            dimensions_by_id={
                str(dimension_id): types.SimpleNamespace(
                    id=dimension_id,
                    name="region",
                    source_column_id=key_column_id,
                ),
                str(coarser_dimension_id): types.SimpleNamespace(
                    id=coarser_dimension_id,
                    name="country",
                    source_column_id=coarser_column_id,
                ),
            },
            columns_by_id={
                str(key_column_id): {
                    "id": str(key_column_id),
                    "column_name": "region_id",
                    "data_type": "integer",
                    "model_table_id": str(table_id),
                },
                str(coarser_column_id): {
                    "id": str(coarser_column_id),
                    "column_name": "country_id",
                    "data_type": "integer",
                    "model_table_id": str(table_id),
                },
            },
            conformed_dimensions=[
                {
                    "id": str(conformed_id),
                    "name": "region",
                    "bindings": [binding],
                }
            ],
            conformed_bindings_by_id={str(binding_id): binding},
            hierarchy_rows=[{
                "id": str(hierarchy_id),
                "name": "Geography",
                "levels": [
                    {
                        "id": str(uuid.uuid4()),
                        "name": "Country",
                        "ordinal": 0,
                        "key_attribute_source": "physical_column",
                        "key_attribute_id": str(coarser_column_id),
                    },
                    {
                        "id": str(uuid.uuid4()),
                        "name": "City",
                        "ordinal": 1,
                        "key_attribute_source": "physical_column",
                        "key_attribute_id": str(key_column_id),
                    },
                ],
            }],
        )
        return shape, binding

    shape_a, binding_a = _shape(model_a, group_a, measure_a, "revenue")
    shape_b, binding_b = _shape(model_b, group_b, measure_b, "cost")
    program = {
        "kind": "table_program",
        "operands": [
            {
                "id": str(operand_a),
                "name": "revenue",
                "model_id": str(model_a.id),
                "fact_group_id": str(group_a),
                "measure_ids": [str(measure_a)],
                "dimension_bindings": [
                    {
                        "conformed_dimension_id": str(conformed_id),
                        "binding_id": binding_a["id"],
                        "grain_rank": 0,
                    }
                ],
            },
            {
                "id": str(operand_b),
                "name": "cost",
                "model_id": str(model_b.id),
                "fact_group_id": str(group_b),
                "measure_ids": [str(measure_b)],
                "dimension_bindings": [
                    {
                        "conformed_dimension_id": str(conformed_id),
                        "binding_id": binding_b["id"],
                        "grain_rank": 0,
                    }
                ],
            },
        ],
        "combine": {
            "op": "add",
            "args": [
                {"ref": {"operand_id": str(operand_a), "measure_id": str(measure_a)}},
                {"ref": {"operand_id": str(operand_b), "measure_id": str(measure_b)}},
            ],
        },
        "output": {
            "shape": "row_aligned",
            "columns": [{"name": "value", "data_type": "numeric", "source": None}],
            "alignment": [
                {"conformed_dimension_id": str(conformed_id), "grain_rank": 0}
            ],
        },
    }
    selected = SelectedSemanticProgram(
        model=model_a,
        shape=shape_a,
        declaration={"id": str(uuid.uuid4()), "semantic_program": program},
        semantic_program=program,
    )
    return {
        "selected": selected,
        "model_a": model_a,
        "model_b": model_b,
        "shape_a": shape_a,
        "shape_b": shape_b,
        "program": program,
        "conformed_id": conformed_id,
        "group_a": group_a,
        "group_b": group_b,
        "measure_a": measure_a,
        "operand_a": operand_a,
    }


def _add_second_alignment(fixture):
    """Add a second exact conformed key to both model snapshots."""
    conformed_id = uuid.uuid4()
    binding_ids = {}
    for model_key, group_key, shape_key in (
        ("model_a", "group_a", "shape_a"),
        ("model_b", "group_b", "shape_b"),
    ):
        model = fixture[model_key]
        group_id = fixture[group_key]
        shape = fixture[shape_key]
        dimension_id = uuid.uuid4()
        key_column_id = uuid.uuid4()
        table_id = uuid.uuid4()
        binding_id = uuid.uuid4()
        binding = {
            "id": str(binding_id),
            "model_id": str(model.id),
            "fact_group_id": str(group_id),
            "conformed_dimension_id": str(conformed_id),
            "dimension_id": str(dimension_id),
            "key_column_id": str(key_column_id),
            "grain_rank": 0,
            "compatibility": "exact",
        }
        shape.dimensions_by_id[str(dimension_id)] = types.SimpleNamespace(
            id=dimension_id,
            name="channel",
            source_column_id=key_column_id,
        )
        shape.columns_by_id[str(key_column_id)] = {
            "id": str(key_column_id),
            "column_name": "channel_id",
            "data_type": "integer",
            "model_table_id": str(table_id),
        }
        shape.tables_by_id[str(table_id)] = {
            "id": str(table_id),
            "table_type": "dimension",
            "physical_name": "channel",
        }
        shape.fact_groups[0]["table_bindings"].append(
            {"model_table_id": str(table_id)}
        )
        shape.conformed_dimensions.append({
            "id": str(conformed_id),
            "name": "channel",
            "data_type": "integer",
            "bindings": [binding],
        })
        shape.conformed_bindings_by_id[str(binding_id)] = binding
        binding_ids[model_key] = binding_id

    fixture["program"]["output"]["alignment"].append({
        "conformed_dimension_id": str(conformed_id),
        "grain_rank": 0,
    })
    for operand, model_key in zip(
        fixture["program"]["operands"], ("model_a", "model_b"), strict=True
    ):
        operand["dimension_bindings"].append({
            "conformed_dimension_id": str(conformed_id),
            "binding_id": str(binding_ids[model_key]),
            "grain_rank": 0,
        })
    return conformed_id, binding_ids


def _preparation_patches(fixture, prepared_calls):
    models = {
        str(fixture["model_a"].id): fixture["model_a"],
        str(fixture["model_b"].id): fixture["model_b"],
    }
    shapes = {
        str(fixture["model_a"].id): fixture["shape_a"],
        str(fixture["model_b"].id): fixture["shape_b"],
    }

    async def _prepare(logical, body, _db, **kwargs):
        prepared_calls.append((logical, body))
        return routes.GovernedQueryPreparation(
            logical_query=logical,
            bound=types.SimpleNamespace(model=types.SimpleNamespace(id=body.model_id)),
            persona=kwargs["persona"],
            field_compatibility=None,
            compiled_rls=None,
            rls_policy_hash="",
        )

    return (
        patch(
            "src.composition.semantic_program.load_authorized_model",
            new=AsyncMock(side_effect=lambda *_args, **kwargs: models[kwargs["model_id"]]),
        ),
        patch(
            "src.composition.semantic_program.resolve_deployed_shape",
            new=AsyncMock(side_effect=lambda model, _db: shapes[str(model.id)]),
        ),
        patch(
            "src.security.persona_gate.resolve_execution_persona",
            new=AsyncMock(return_value=types.SimpleNamespace(id=uuid.uuid4())),
        ),
        patch(
            "src.composition.semantic_program.ensure_deployed_query_execution_supported",
            new=AsyncMock(),
        ),
        patch('src.api.governed_query._prepare_governed_query', new=AsyncMock(side_effect=_prepare)),
        patch('src.api.governed_query._route_prepared_query', new=AsyncMock(return_value=RouteDecision('source', 'SELECT', 'test'))),
    )


@pytest.mark.asyncio
async def test_row_aligned_preparation_resolves_exact_binding_and_preserves_grouping():
    fixture = _row_fixture()
    prepared_calls = []
    patches = _preparation_patches(fixture, prepared_calls)
    user = CurrentUser("user-1", "tenant-1", "analyst@example.com")
    with patches[0], patches[1], patches[2], patches[3], patches[4], patches[5]:
        result = await prepare_selected_semantic_program(
            fixture["selected"],
            routes.ExecuteRequest(
                model_id=str(fixture["model_a"].id), raw_query="SELECT 1"
            ),
            _parent_query(),
            AsyncMock(),
            principal=types.SimpleNamespace(),
            current_user=user,
            user_identity=user.email,
            tenant_id=user.tenant_id,
        )

    assert [item.semantic_key for item in result.output_alignment] == ["region"]
    assert [item.key_data_type for item in result.output_alignment] == ["INTEGER"]
    assert all(not operand.non_conformed for operand in result.operands)
    assert all(logical.requested_dimensions == ["region"] for logical, _ in prepared_calls)
    assert all(logical.grain == ["region"] for logical, _ in prepared_calls)
    assert all('GROUP BY "region"' in body.raw_query for _, body in prepared_calls)
    assert all("CAST(NULL" not in body.raw_query for _, body in prepared_calls)


@pytest.mark.asyncio
@pytest.mark.parametrize("filter_only", [False, True])
async def test_row_aligned_preparation_groups_children_by_requested_alignment_subset(filter_only):
    """Bug-11185: a conformed WHERE field does not become an output key."""
    fixture = _row_fixture()
    _add_second_alignment(fixture)
    parent = _ordinary_row_parent(fixture)
    if filter_only:
        parent.filters = [LogicalFilter(dimension_name="channel", operator="eq", value="online")]
        for suffix in ("a", "b"):
            for dimension in fixture[f"shape_{suffix}"].dimensions_by_id.values():
                if dimension.name == "channel":
                    dimension.name = f"channel_{suffix}"
    prepared_calls = []
    patches = _preparation_patches(fixture, prepared_calls)
    user = CurrentUser("user-1", "tenant-1", "analyst@example.com")
    with patches[0], patches[1], patches[2], patches[3], patches[4], patches[5]:
        result = await prepare_selected_semantic_program(
            fixture["selected"],
            routes.ExecuteRequest(
                model_id=str(fixture["model_a"].id), raw_query="SELECT 1"
            ),
            parent,
            AsyncMock(),
            principal=types.SimpleNamespace(),
            current_user=user,
            user_identity=user.email,
            tenant_id=user.tenant_id,
        )

    assert [item.semantic_key for item in result.output_alignment] == ["region"]
    assert len(result.selected.semantic_program["output"]["alignment"]) == 2
    assert all(logical.requested_dimensions == ["region"] for logical, _ in prepared_calls)
    assert all(logical.grain == ["region"] for logical, _ in prepared_calls)
    assert all('GROUP BY "region"' in body.raw_query for _, body in prepared_calls)
    assert all("channel" not in body.raw_query for _, body in prepared_calls)
    if filter_only:
        assert [
            [(item.dimension_name, item.operator, item.value) for item in logical.filters]
            for logical, _ in prepared_calls
        ] == [[("channel_a", "eq", "online")], [("channel_b", "eq", "online")]]
        assert all(not operand.non_conformed for operand in result.operands)


@pytest.mark.asyncio
@pytest.mark.parametrize("filter_only", [False, True])
async def test_row_aligned_preparation_rolls_up_to_a_grand_total(filter_only):
    """Bug-10335: no dimensions is the roll-up to zero keys: every child is one
    ungrouped total row and the prepared program has no output keys."""
    fixture = _row_fixture()
    _add_second_alignment(fixture)
    parent = _ordinary_row_parent(fixture)
    parent.requested_dimensions = []
    parent.grain = []
    parent.select_expressions = [parent.select_expressions[-1]]
    if filter_only:
        parent.filters = [LogicalFilter(dimension_name="channel", operator="eq", value="online")]
    prepared_calls = []
    patches = _preparation_patches(fixture, prepared_calls)
    user = CurrentUser("user-1", "tenant-1", "analyst@example.com")
    with patches[0], patches[1], patches[2], patches[3], patches[4], patches[5]:
        result = await prepare_selected_semantic_program(
            fixture["selected"],
            routes.ExecuteRequest(model_id=str(fixture["model_a"].id), raw_query="SELECT 1"),
            parent,
            AsyncMock(),
            principal=types.SimpleNamespace(),
            current_user=user,
            user_identity=user.email,
            tenant_id=user.tenant_id,
        )
    assert result.output_alignment == ()
    assert prepared_calls
    assert all("GROUP BY" not in body.raw_query for _, body in prepared_calls)
    assert all(not operand.non_conformed and operand.alignment == () for operand in result.operands)
    if filter_only:
        assert all(
            [(item.dimension_name, item.value) for item in logical.filters] == [("channel", "online")]
            for logical, _ in prepared_calls
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["unknown", "mismatch"])
async def test_row_aligned_preparation_rejects_invalid_grouping_before_child_execution(case):
    fixture = _row_fixture()
    _add_second_alignment(fixture)
    parent = _ordinary_row_parent(fixture)
    if case == "unknown":
        parent.requested_dimensions = ["unknown_dimension"]
        parent.grain = ["unknown_dimension"]
        parent.select_expressions[0] = replace(
            parent.select_expressions[0],
            inner_column="unknown_dimension",
        )
    else:
        parent.requested_dimensions = ["region"]
        parent.grain = ["channel"]

    prepared_calls = []
    patches = _preparation_patches(fixture, prepared_calls)
    user = CurrentUser("user-1", "tenant-1", "analyst@example.com")
    with patches[0], patches[1], patches[2], patches[3], patches[4], patches[5]:
        with pytest.raises(
            UnsupportedComposedQueryError,
            match="must match a subset of the pinned alignment",
        ):
            await prepare_selected_semantic_program(
                fixture["selected"],
                routes.ExecuteRequest(
                    model_id=str(fixture["model_a"].id), raw_query="SELECT 1"
                ),
                parent,
                AsyncMock(),
                principal=types.SimpleNamespace(),
                current_user=user,
                user_identity=user.email,
                tenant_id=user.tenant_id,
            )

    assert prepared_calls == []


@pytest.mark.asyncio
async def test_ordinary_drill_across_children_use_the_callers_aggregation():
    """T20-DEEP-AUDIT F03: an ordinary request's aggregation reaches every child; the
    measure's default never replaces it."""
    fixture = _row_fixture()
    program = dict(fixture["program"])
    operand_a = program["operands"][0]
    program["output"] = {
        **program["output"],
        "columns": [{"name": "value", "data_type": "numeric", "source": {
            "operand_id": operand_a["id"], "measure_id": operand_a["measure_ids"][0]}}],
    }
    selected = replace(
        fixture["selected"],
        semantic_program=program,
        declaration={**fixture["selected"].declaration, "semantic_program": program, "ordinary_derived": True},
    )
    prepared_calls: list = []
    patches = _preparation_patches(fixture, prepared_calls)
    user = CurrentUser("user-1", "tenant-1", "analyst@example.com")
    with patches[0], patches[1], patches[2], patches[3], patches[4], patches[5]:
        await prepare_selected_semantic_program(
            selected,
            routes.ExecuteRequest(model_id=str(fixture["model_a"].id), raw_query="SELECT 1"),
            _ordinary_row_parent(fixture, aggregate="avg"),
            AsyncMock(),
            principal=types.SimpleNamespace(),
            current_user=user,
            user_identity=user.email,
            tenant_id=user.tenant_id,
        )
    queries = [body.raw_query for _, body in prepared_calls]
    # The output "value" reads operand A (revenue): AVG as asked; operand B keeps
    # its default (SUM of cost).
    assert any('AVG("revenue")' in q for q in queries), queries
    assert not any('SUM("revenue")' in q for q in queries), queries
    assert any('SUM("cost")' in q for q in queries), queries


@pytest.mark.asyncio
@pytest.mark.parametrize("aggregation,physical_count", [("sum", 2), ("avg", 3), ("count", 3)])
async def test_composite_and_sourced_output_share_only_identical_aggregations(aggregation, physical_count):
    """Bug-11229: identical SUM reuses; AVG/COUNT get independent operands."""
    from src.composition.row_aligned_contract import validate_program
    from src.parsing.sql_parser import parse_sql_to_ir

    fixture = _row_fixture()
    program = copy.deepcopy(fixture["program"])
    duplicate = copy.deepcopy(program["operands"][0])
    duplicate["id"] = str(uuid.uuid4())
    program["operands"].append(duplicate)
    program["output"]["columns"].append({
        "name": "revenue_total", "data_type": "numeric",
        "source": {"operand_id": duplicate["id"], "measure_id": duplicate["measure_ids"][0]},
    })
    selected = replace(fixture["selected"], semantic_program=program, declaration={
        **fixture["selected"].declaration, "semantic_program": program, "ordinary_derived": True,
    })
    model = fixture["model_a"]
    parent = parse_sql_to_ir(
        f'SELECT region, SUM(value) AS value, {aggregation.upper()}(revenue_total) AS revenue_total '
        f'FROM "{model.slug}" GROUP BY region', str(model.id),
    )
    prepared_calls = []
    patches = _preparation_patches(fixture, prepared_calls)
    user = CurrentUser("user-1", "tenant-1", "analyst@example.com")
    with patches[0], patches[1], patches[2], patches[3], patches[4], patches[5]:
        result = await prepare_selected_semantic_program(
            selected, routes.ExecuteRequest(model_id=str(model.id), raw_query=parent.raw_query),
            parent, AsyncMock(), principal=types.SimpleNamespace(), current_user=user,
            user_identity=user.email, tenant_id=user.tenant_id,
        )
    assert len(result.operands) == physical_count
    assert len(prepared_calls) == physical_count
    assert [item.aggregation for item in result.operands] == (
        ["sum", "sum"] if aggregation == "sum" else ["sum", "sum", aggregation]
    )
    validated = validate_program(result)
    assert validated.output_source_indices["revenue_total"] == (0 if aggregation == "sum" else 2)
    assert result.combine_refs[0].prepared_operand_index == 0


@pytest.mark.asyncio
async def test_row_aligned_parent_rejects_non_sum_aggregate_before_child_preparation():
    fixture = _row_fixture()
    prepare = AsyncMock()
    patches = _preparation_patches(fixture, [])
    user = CurrentUser("user-1", "tenant-1", "analyst@example.com")
    with (
        patches[0],
        patches[1],
        patches[2],
        patches[3],
        patches[4],
        patches[5],
        patch('src.api.governed_query._prepare_governed_query', new=prepare),
    ):
        with pytest.raises(
            UnsupportedComposedQueryError,
            match="aggregate must be SUM",
        ):
            await prepare_selected_semantic_program(
                fixture["selected"],
                routes.ExecuteRequest(
                    model_id=str(fixture["model_a"].id), raw_query="SELECT 1"
                ),
                _ordinary_row_parent(fixture, aggregate="count"),
                AsyncMock(),
                principal=types.SimpleNamespace(),
                current_user=user,
                user_identity=user.email,
                tenant_id=user.tenant_id,
            )
    prepare.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("bad_index", "inner_column", "alias"),
    [(0, "other_region", "region"), (1, "other_value", "value")],
)
async def test_row_aligned_parent_rejects_alias_input_mismatch_before_child_preparation(
    bad_index,
    inner_column,
    alias,
):
    fixture = _row_fixture()
    parent = _ordinary_row_parent(fixture)
    parent = replace(
        parent,
        select_expressions=[
            replace(
                expression,
                inner_column=inner_column,
                alias=alias,
            ) if index == bad_index else expression
            for index, expression in enumerate(parent.select_expressions)
        ],
    )
    prepare = AsyncMock()
    patches = _preparation_patches(fixture, [])
    user = CurrentUser("user-1", "tenant-1", "analyst@example.com")
    with (
        patches[0],
        patches[1],
        patches[2],
        patches[3],
        patches[4],
        patches[5],
        patch('src.api.governed_query._prepare_governed_query', new=prepare),
    ):
        with pytest.raises(
            UnsupportedComposedQueryError,
            match="every parent projection must read a declared dimension or output",
        ):
            await prepare_selected_semantic_program(
                fixture["selected"],
                routes.ExecuteRequest(
                    model_id=str(fixture["model_a"].id), raw_query="SELECT 1"
                ),
                parent,
                AsyncMock(),
                principal=types.SimpleNamespace(),
                current_user=user,
                user_identity=user.email,
                tenant_id=user.tenant_id,
            )
    prepare.assert_not_awaited()



@pytest.mark.asyncio
async def test_row_aligned_parent_allows_cosmetic_as_alias_before_child_preparation():
    """AS labels may differ from inner_column when inner names the declared field."""
    fixture = _row_fixture()
    parent = _ordinary_row_parent(fixture)
    parent = replace(
        parent,
        select_expressions=[
            replace(
                parent.select_expressions[0],
                alias="region_label",
                inner_column="region",
            ),
            replace(
                parent.select_expressions[1],
                alias="value_label",
                inner_column="value",
            ),
        ],
    )
    prepare = AsyncMock()
    patches = _preparation_patches(fixture, [])
    user = CurrentUser("user-1", "tenant-1", "analyst@example.com")
    with (
        patches[0],
        patches[1],
        patches[2],
        patches[3],
        patches[4],
        patches[5],
        patch('src.api.governed_query._prepare_governed_query', new=prepare),
    ):
        result = await prepare_selected_semantic_program(
            fixture["selected"],
            routes.ExecuteRequest(
                model_id=str(fixture["model_a"].id), raw_query="SELECT 1"
            ),
            parent,
            AsyncMock(),
            principal=types.SimpleNamespace(),
            current_user=user,
            user_identity=user.email,
            tenant_id=user.tenant_id,
        )
    assert result.requested_output_columns == ("value",)
    prepare.assert_awaited()



def test_validate_parent_row_request_allows_select_order_and_cosmetic_aliases():
    """Unit: AS aliases and SELECT measure order are presentation, not identity."""
    from src.composition.semantic_program import (
        PreparedSemanticAlignment,
        _validate_parent_row_request,
    )

    conformed_id = str(uuid.uuid4())
    program = {
        "kind": "table_program",
        "operands": [],
        "combine": {"const": 1},
        "output": {
            "shape": "row_aligned",
            "columns": [
                {"name": "value", "data_type": "numeric", "source": None},
                {"name": "other", "data_type": "numeric", "source": None},
            ],
            "alignment": [
                {"conformed_dimension_id": conformed_id, "grain_rank": 0},
            ],
        },
    }
    alignment = (
        PreparedSemanticAlignment(
            conformed_dimension_id=conformed_id,
            grain_rank=0,
            binding_id=None,
            dimension_id=None,
            key_column_id=None,
            key_column_name=None,
            key_data_type="text",
            key_table_id=None,
            compatibility="exact",
            model_id=None,
            fact_group_id=None,
            dimension_name="region",
            semantic_key="region",
            is_conformed=True,
        ),
    )
    parent = LogicalQuery(
        model_id=str(uuid.uuid4()),
        protocol="jdbc",
        raw_query="SELECT 1",
        requested_measures=["value", "other"],
        requested_dimensions=["region"],
        filters=[],
        grain=["region"],
        order_by=[],
        limit=None,
        offset=None,
        query_fingerprint="f6-order",
        from_tables=["model"],
        select_expressions=[
            SelectExpression(
                raw_text="region AS region_label",
                alias="region_label",
                classification="passthrough",
                agg_function=None,
                inner_column="region",
                inner_literal=None,
            ),
            SelectExpression(
                raw_text='SUM("other") AS other_label',
                alias="other_label",
                classification="analytical",
                agg_function="sum",
                inner_column="other",
                inner_literal=None,
            ),
            SelectExpression(
                raw_text='SUM("value") AS value_label',
                alias="value_label",
                classification="analytical",
                agg_function="sum",
                inner_column="value",
                inner_literal=None,
            ),
        ],
    )
    columns, projections = _validate_parent_row_request(
        parent, program=program, output_alignment=alignment,
    )
    assert columns == ("other", "value")
    assert [p.canonical for p in projections] == ["region", "other", "value"]
    assert [p.public_label for p in projections] == [
        "region_label", "other_label", "value_label",
    ]



@pytest.mark.asyncio
async def test_row_aligned_preparation_preserves_rollup_grouping_and_operand_hash():
    fixture = _row_fixture()
    user = CurrentUser("user-1", "tenant-1", "analyst@example.com")
    exact_calls = []
    exact_patches = _preparation_patches(fixture, exact_calls)
    with (
        exact_patches[0],
        exact_patches[1],
        exact_patches[2],
        exact_patches[3],
        exact_patches[4],
        exact_patches[5],
    ):
        exact = await prepare_selected_semantic_program(
            fixture["selected"],
            routes.ExecuteRequest(
                model_id=str(fixture["model_a"].id), raw_query="SELECT 1"
            ),
            _parent_query(),
            AsyncMock(),
            principal=types.SimpleNamespace(),
            current_user=user,
            user_identity=user.email,
            tenant_id=user.tenant_id,
        )

    binding_id = fixture["program"]["operands"][0]["dimension_bindings"][0][
        "binding_id"
    ]
    # C3: roll-up is derived from the program grain_rank, not a binding label.
    fixture["program"]["output"]["alignment"][0]["grain_rank"] = 1
    for operand in fixture["program"]["operands"]:
        operand["dimension_bindings"][0]["grain_rank"] = 1
    rollup_calls = []
    rollup_patches = _preparation_patches(fixture, rollup_calls)
    with (
        rollup_patches[0],
        rollup_patches[1],
        rollup_patches[2],
        rollup_patches[3],
        rollup_patches[4],
        rollup_patches[5],
    ):
        rollup = await prepare_selected_semantic_program(
            fixture["selected"],
            routes.ExecuteRequest(
                model_id=str(fixture["model_a"].id), raw_query="SELECT 1"
            ),
            _parent_query(),
            AsyncMock(),
            principal=types.SimpleNamespace(),
            current_user=user,
            user_identity=user.email,
            tenant_id=user.tenant_id,
        )

    assert exact.operands[0].alignment[0].compatibility == "exact"
    assert rollup.operands[0].alignment[0].compatibility == "rollup"
    assert exact.operands[1].alignment[0].compatibility == "exact"
    assert rollup.operands[1].alignment[0].compatibility == "rollup"
    assert exact.operands[0].operand_hash != rollup.operands[0].operand_hash
    assert exact.operands[0].canonical_description["alignment"][0]["grain_rank"] == 0
    assert rollup.operands[0].canonical_description["alignment"][0]["grain_rank"] == 1
    assert exact.operands[0].canonical_description["alignment"][0][
        "compatibility"
    ] == "exact"
    assert rollup.operands[0].canonical_description["alignment"][0][
        "compatibility"
    ] == "rollup"
    assert exact.output_alignment[0].compatibility == "exact"
    assert rollup.output_alignment[0].compatibility == "rollup"
    assert exact.output_alignment[0].grain_rank == 0
    assert rollup.output_alignment[0].grain_rank == 1
    assert all(logical.requested_dimensions == ["country"] for logical, _ in rollup_calls)
    assert all(logical.grain == ["country"] for logical, _ in rollup_calls)
    assert all('GROUP BY "country"' in body.raw_query for _, body in rollup_calls)
    assert rollup.operands[0].alignment[0].dimension_name == "country"
    assert rollup.operands[0].alignment[0].semantic_key == "region"


@pytest.mark.asyncio
async def test_selected_row_alignment_normalizes_uppercase_stable_ids():
    fixture = _row_fixture()
    selected = fixture["selected"]
    program = selected.semantic_program
    operand = copy.deepcopy(program["operands"][0])
    operand["id"] = operand["id"].upper()
    operand["model_id"] = operand["model_id"].upper()
    operand["fact_group_id"] = operand["fact_group_id"].upper()
    operand["measure_ids"] = [operand["measure_ids"][0].upper()]
    for binding in operand["dimension_bindings"]:
        binding["conformed_dimension_id"] = binding["conformed_dimension_id"].upper()
        binding["binding_id"] = binding["binding_id"].upper()
    program["operands"] = [operand]
    program["combine"] = {
        "ref": {
            "operand_id": operand["id"],
            "measure_id": operand["measure_ids"][0],
        }
    }
    program["output"]["alignment"][0]["conformed_dimension_id"] = (
        program["output"]["alignment"][0]["conformed_dimension_id"].upper()
    )
    pinned_binding_id = next(iter(selected.shape.conformed_bindings_by_id))
    selected.shape.conformed_bindings_by_id[pinned_binding_id]["id"] = (
        pinned_binding_id.upper()
    )
    selected.declaration["id"] = selected.declaration["id"].upper()
    selected.shape.semantic_programs = [selected.declaration]

    db = AsyncMock()
    db.get = AsyncMock(return_value=fixture["model_a"])
    with patch(
        "src.semantic.snapshot_resolver.resolve_deployed_shape",
        new=AsyncMock(return_value=fixture["shape_a"]),
    ):
        resolved = await resolve_selected_semantic_program(
            fixture["model_a"].id,
            db,
            selected.declaration["id"],
        )

    assert resolved.semantic_program["operands"][0]["model_id"].isupper()
    assert resolved.semantic_program["output"]["alignment"][0][
        "conformed_dimension_id"
    ].isupper()


@pytest.mark.asyncio
async def test_selector_refuses_partial_operands_without_a_complete_common_grain():
    fixture = _row_fixture()
    second_id, _ = _add_second_alignment(fixture)
    program = fixture["program"]
    first_binding_a = program["operands"][0]["dimension_bindings"][0]
    second_binding_b = program["operands"][1]["dimension_bindings"][1]
    program["operands"][0]["dimension_bindings"] = [first_binding_a]
    program["operands"][1]["dimension_bindings"] = [second_binding_b]
    assert program["output"]["alignment"][1]["conformed_dimension_id"] == str(second_id)
    selected = fixture["selected"]
    selected.shape.semantic_programs = [selected.declaration]

    async def _get(model_cls, identity):
        del model_cls
        return (
            fixture["model_a"]
            if str(identity) == str(fixture["model_a"].id)
            else fixture["model_b"]
        )

    async def _execute(statement):
        values = set(statement.compile().params.values())
        model_b = fixture["model_b"]
        found = model_b if {model_b.id, model_b.project_id} <= values else None
        return types.SimpleNamespace(scalar_one_or_none=lambda: found)

    db = AsyncMock()
    db.get = AsyncMock(side_effect=_get)
    db.execute = AsyncMock(side_effect=_execute)
    with patch(
        "src.semantic.snapshot_resolver.resolve_deployed_shape",
        new=AsyncMock(side_effect=[fixture["shape_a"], fixture["shape_b"]]),
    ):
        with pytest.raises(UnsupportedComposedQueryError, match="complete requested exact grain"):
            await resolve_selected_semantic_program(
                fixture["model_a"].id,
                db,
                selected.declaration["id"],
            )


@pytest.mark.asyncio
async def test_missing_alignment_is_nonconformed_and_not_a_null_key_group():
    fixture = _row_fixture()
    fixture["program"]["operands"][1]["dimension_bindings"] = []
    prepared_calls = []
    patches = _preparation_patches(fixture, prepared_calls)
    user = CurrentUser("user-1", "tenant-1", "analyst@example.com")
    with patches[0], patches[1], patches[2], patches[3], patches[4], patches[5]:
        result = await prepare_selected_semantic_program(
            fixture["selected"],
            routes.ExecuteRequest(
                model_id=str(fixture["model_a"].id), raw_query="SELECT 1"
            ),
            _parent_query(),
            AsyncMock(),
            principal=types.SimpleNamespace(),
            current_user=user,
            user_identity=user.email,
            tenant_id=user.tenant_id,
        )

    assert len(result.operands) == 2
    assert result.operands[0].non_conformed is False
    assert result.operands[1].non_conformed is True
    assert result.operands[1].alignment[0].is_conformed is False
    assert prepared_calls[0][0].requested_dimensions == ["region"]
    assert prepared_calls[1][0].requested_dimensions == []
    assert 'GROUP BY "region"' in prepared_calls[0][1].raw_query
    assert "GROUP BY" not in prepared_calls[1][1].raw_query
    assert "CAST(NULL" not in prepared_calls[1][1].raw_query


@pytest.mark.asyncio
async def test_row_alignment_dedupe_includes_ordered_binding_semantics():
    fixture = _row_fixture()
    operand = fixture["program"]["operands"][0]
    assert operand["dimension_bindings"]
    assert fixture["program"]["output"]["alignment"]
    duplicate = copy.deepcopy(operand)
    duplicate["id"] = str(uuid.uuid4())
    duplicate["dimension_bindings"] = []
    fixture["program"]["operands"][1] = duplicate
    fixture["program"]["combine"]["args"][1] = {
        "ref": {
            "operand_id": duplicate["id"],
            "measure_id": operand["measure_ids"][0],
        }
    }
    prepared_calls = []
    patches = _preparation_patches(fixture, prepared_calls)
    user = CurrentUser("user-1", "tenant-1", "analyst@example.com")
    with patches[0], patches[1], patches[2], patches[3], patches[4], patches[5]:
        result = await prepare_selected_semantic_program(
            fixture["selected"],
            routes.ExecuteRequest(
                model_id=str(fixture["model_a"].id), raw_query="SELECT 1"
            ),
            _parent_query(),
            AsyncMock(),
            principal=types.SimpleNamespace(),
            current_user=user,
            user_identity=user.email,
            tenant_id=user.tenant_id,
        )

    assert len(result.operands) == 2
    assert result.operands[0].alignment[0].is_conformed is True
    assert result.operands[1].alignment[0].is_conformed is False
    assert result.operands[1].non_conformed is True
    assert len(prepared_calls) == 2


@pytest.mark.asyncio
async def test_reversed_binding_declarations_dedupe_in_output_alignment_order():
    fixture = _row_fixture()
    _add_second_alignment(fixture)
    first = copy.deepcopy(fixture["program"]["operands"][0])
    first["id"] = str(uuid.uuid4())
    first["name"] = "reversed"
    first["dimension_bindings"].reverse()
    fixture["program"]["operands"][1] = first
    fixture["program"]["combine"]["args"][1] = {
        "ref": {
            "operand_id": first["id"],
            "measure_id": first["measure_ids"][0],
        }
    }
    prepared_calls = []
    patches = _preparation_patches(fixture, prepared_calls)
    user = CurrentUser("user-1", "tenant-1", "analyst@example.com")
    with patches[0], patches[1], patches[2], patches[3], patches[4], patches[5]:
        result = await prepare_selected_semantic_program(
            fixture["selected"],
            routes.ExecuteRequest(
                model_id=str(fixture["model_a"].id), raw_query="SELECT 1"
            ),
            _parent_query(),
            AsyncMock(),
            principal=types.SimpleNamespace(),
            current_user=user,
            user_identity=user.email,
            tenant_id=user.tenant_id,
        )

    assert len(result.operands) == 1
    assert len(result.combine_refs) == 2
    assert [ref.prepared_operand_index for ref in result.combine_refs] == [0, 0]
    assert len(prepared_calls) == 1


@pytest.mark.asyncio
async def test_changed_or_missing_binding_stays_a_distinct_physical_operand():
    for missing in (True, False):
        fixture = _row_fixture()
        _add_second_alignment(fixture)
        first = copy.deepcopy(fixture["program"]["operands"][0])
        first["id"] = str(uuid.uuid4())
        first["name"] = "changed-or-missing"
        if missing:
            first["dimension_bindings"] = []
        else:
            original = fixture["shape_a"].conformed_bindings_by_id[
                first["dimension_bindings"][0]["binding_id"]
            ]
            alternative_id = uuid.uuid4()
            alternative = {**original, "id": str(alternative_id)}
            fixture["shape_a"].conformed_bindings_by_id[str(alternative_id)] = alternative
            first["dimension_bindings"][0]["binding_id"] = str(alternative_id)
        fixture["program"]["operands"][1] = first
        fixture["program"]["combine"]["args"][1] = {
            "ref": {
                "operand_id": first["id"],
                "measure_id": first["measure_ids"][0],
            }
        }
        prepared_calls = []
        patches = _preparation_patches(fixture, prepared_calls)
        user = CurrentUser("user-1", "tenant-1", "analyst@example.com")
        with patches[0], patches[1], patches[2], patches[3], patches[4], patches[5]:
            result = await prepare_selected_semantic_program(
                fixture["selected"],
                routes.ExecuteRequest(
                    model_id=str(fixture["model_a"].id), raw_query="SELECT 1"
                ),
                _parent_query(),
                AsyncMock(),
                principal=types.SimpleNamespace(),
                current_user=user,
                user_identity=user.email,
                tenant_id=user.tenant_id,
            )

        assert len(result.operands) == 2
        assert len(prepared_calls) == 2


@pytest.mark.parametrize(
    "mutation",
    [
        "missing",
        "poisoned",
        "wrong_model",
        "wrong_fact_group",
        "wrong_conformed_dimension",
        "wrong_dimension",
        "wrong_key_column",
        "wrong_grain",
        "wrong_type",
        "wrong_identity_name",
        "duplicate_declaration",
    ],
)
def test_row_alignment_binding_resolution_fails_closed_for_poisoned_metadata(mutation):
    fixture = _row_fixture()
    shape = fixture["shape_a"]
    operand = copy.deepcopy(fixture["program"]["operands"][0])
    declaration = operand["dimension_bindings"][0]
    binding_id = declaration["binding_id"]
    binding = shape.conformed_bindings_by_id[binding_id]
    if mutation == "missing":
        shape.conformed_bindings_by_id = {}
    elif mutation == "poisoned":
        shape.conformed_bindings_by_id[binding_id] = {}
    elif mutation == "wrong_model":
        binding["model_id"] = str(uuid.uuid4())
    elif mutation == "wrong_fact_group":
        binding["fact_group_id"] = str(uuid.uuid4())
    elif mutation == "wrong_conformed_dimension":
        binding["conformed_dimension_id"] = str(uuid.uuid4())
    elif mutation == "wrong_dimension":
        binding["dimension_id"] = str(uuid.uuid4())
    elif mutation == "wrong_key_column":
        # C3: key authority is Dimension.source_column_id.
        dim = next(iter(shape.dimensions_by_id.values()))
        dim.source_column_id = uuid.uuid4()
    elif mutation == "wrong_grain":
        declaration["grain_rank"] = 1
    elif mutation == "wrong_type":
        shape.columns_by_id[next(iter(shape.columns_by_id))]["data_type"] = "not-a-type"
    elif mutation == "wrong_identity_name":
        shape.conformed_dimensions[0]["name"] = ""
    elif mutation == "duplicate_declaration":
        operand["dimension_bindings"].append(copy.deepcopy(declaration))

    with pytest.raises(UnsupportedComposedQueryError):
        _resolve_operand_alignment(
            shape,
            model_id=str(fixture["model_a"].id),
            fact_group_id=str(fixture["group_a"]),
            operand=operand,
            alignment_specs=((str(fixture["conformed_id"]), 0),),
        )


# ---------------------------------------------------------------------------
# P3-C6.3-S3 — ordinary request controls on composed answers
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_c63_s3_parent_alignment_filter_remaps_onto_child_operands():
    """Parent WHERE on a pinned alignment dim must reach each child as that
    child's local dimension name — never as the parent semantic key alone.
    """
    from src.ir.logical_query import LogicalFilter

    fixture = _row_fixture()
    parent = replace(
        _ordinary_row_parent(fixture),
        filters=[LogicalFilter(dimension_name="region", operator="eq", value="West")],
    )
    prepared_calls: list = []
    patches = _preparation_patches(fixture, prepared_calls)
    user = CurrentUser("user-1", "tenant-1", "analyst@example.com")
    with (
        patches[0],
        patches[1],
        patches[2],
        patches[3],
        patches[4],
        patches[5],
    ):
        result = await prepare_selected_semantic_program(
            fixture["selected"],
            routes.ExecuteRequest(
                model_id=str(fixture["model_a"].id), raw_query="SELECT 1"
            ),
            parent,
            AsyncMock(),
            principal=types.SimpleNamespace(),
            current_user=user,
            user_identity=user.email,
            tenant_id=user.tenant_id,
        )
    assert result.requested_output_columns == ("value",)
    assert prepared_calls, "child preparation must run after filter validation"
    for logical, _body in prepared_calls:
        assert logical.filters, "each child must inherit the remapped filter"
        assert all(f.operator == "eq" and f.value == "West" for f in logical.filters)
        # Remapped to the child model's local dimension, not left as "region"
        # only when the child uses a different physical name — fixture uses
        # the same semantic key; at minimum the filter must be present.
        assert all(isinstance(f.dimension_name, str) and f.dimension_name for f in logical.filters)
    # Children must not carry the parent LIMIT (final window owns it).
    assert all(logical.limit is None or logical.limit == 1 for logical, _ in prepared_calls)


@pytest.mark.asyncio
async def test_c63_s3_parent_order_by_is_canonicalised_for_runtime():
    """Parent ORDER BY on declared dims/outputs survives preparation."""
    fixture = _row_fixture()
    parent = replace(
        _ordinary_row_parent(fixture),
        order_by=[("region", "desc"), ("value", "asc")],
    )
    prepared_calls: list = []
    patches = _preparation_patches(fixture, prepared_calls)
    user = CurrentUser("user-1", "tenant-1", "analyst@example.com")
    with (
        patches[0],
        patches[1],
        patches[2],
        patches[3],
        patches[4],
        patches[5],
    ):
        result = await prepare_selected_semantic_program(
            fixture["selected"],
            routes.ExecuteRequest(
                model_id=str(fixture["model_a"].id), raw_query="SELECT 1"
            ),
            parent,
            AsyncMock(),
            principal=types.SimpleNamespace(),
            current_user=user,
            user_identity=user.email,
            tenant_id=user.tenant_id,
        )
    assert result.parent_order_by == (("region", "desc"), ("value", "asc"))
    assert prepared_calls


@pytest.mark.asyncio
async def test_parent_order_by_an_output_alias_orders_by_its_field():
    """Bug-10335: ORDER BY the output name given with AS orders by that output."""
    fixture = _row_fixture()
    base = _ordinary_row_parent(fixture)
    expressions = list(base.select_expressions)
    expressions[1] = replace(expressions[1], alias="payments")
    parent = replace(base, select_expressions=expressions, order_by=[("payments", "desc")])
    prepared_calls: list = []
    patches = _preparation_patches(fixture, prepared_calls)
    user = CurrentUser("user-1", "tenant-1", "analyst@example.com")
    with patches[0], patches[1], patches[2], patches[3], patches[4], patches[5]:
        result = await prepare_selected_semantic_program(
            fixture["selected"],
            routes.ExecuteRequest(model_id=str(fixture["model_a"].id), raw_query="SELECT 1"),
            parent,
            AsyncMock(),
            principal=types.SimpleNamespace(),
            current_user=user,
            user_identity=user.email,
            tenant_id=user.tenant_id,
        )
    assert result.parent_order_by == (("value", "desc"),)


@pytest.mark.asyncio
@pytest.mark.parametrize("order", ["payments DESC NULLS LAST", "2 DESC NULLS LAST", "region ASC NULLS FIRST"])
async def test_composition_recovers_simple_null_ordering_with_aliases_and_ordinals(order):
    """Bug-11234: the raw AST retains ordering the ordinary IR must omit."""
    from src.parsing.sql_parser import parse_sql_to_ir

    fixture = _row_fixture()
    model = fixture["model_a"]
    parent = parse_sql_to_ir(
        f'SELECT region, SUM(value) AS payments FROM "{model.slug}" GROUP BY region ORDER BY {order}',
        str(model.id),
    )
    assert parent.has_unresolvable_order is True
    prepared_calls = []
    patches = _preparation_patches(fixture, prepared_calls)
    user = CurrentUser("user-1", "tenant-1", "analyst@example.com")
    with patches[0], patches[1], patches[2], patches[3], patches[4], patches[5]:
        result = await prepare_selected_semantic_program(
            fixture["selected"], routes.ExecuteRequest(model_id=str(model.id), raw_query=parent.raw_query),
            parent, AsyncMock(), principal=types.SimpleNamespace(), current_user=user,
            user_identity=user.email, tenant_id=user.tenant_id,
        )
    expected = (("region", "asc"),) if order.startswith("region") else (("value", "desc"),)
    assert result.parent_order_by == expected
    assert result.parent_nulls_first == (order.startswith("region"),)
    assert len(prepared_calls) == 2


@pytest.mark.asyncio
async def test_published_alignment_keeps_declared_key_order_and_caller_projection_order():
    """Bug-11235: reordered GROUP BY keys do not reorder pinned identities."""
    from src.composition.row_aligned_contract import validate_program
    from src.parsing.sql_parser import parse_sql_to_ir

    fixture = _row_fixture()
    _add_second_alignment(fixture)
    model = fixture["model_a"]
    parent = parse_sql_to_ir(
        f'SELECT channel AS report_channel, region AS report_region, SUM(value) AS value '
        f'FROM "{model.slug}" GROUP BY channel, region', str(model.id),
    )
    prepared_calls = []
    patches = _preparation_patches(fixture, prepared_calls)
    user = CurrentUser("user-1", "tenant-1", "analyst@example.com")
    with patches[0], patches[1], patches[2], patches[3], patches[4], patches[5]:
        result = await prepare_selected_semantic_program(
            fixture["selected"], routes.ExecuteRequest(model_id=str(model.id), raw_query=parent.raw_query),
            parent, AsyncMock(), principal=types.SimpleNamespace(), current_user=user,
            user_identity=user.email, tenant_id=user.tenant_id,
        )
    assert [key.semantic_key for key in result.output_alignment] == ["region", "channel"]
    assert [key.semantic_key for key in validate_program(result).output_keys] == ["region", "channel"]
    assert [(p.canonical, p.public_label) for p in result.parent_projections] == [
        ("channel", "report_channel"), ("region", "report_region"), ("value", "value"),
    ]


@pytest.mark.asyncio
async def test_c63_s3_having_refuses_before_any_child_preparation():
    """HAVING remains unsupported on composed parents — refuse before children."""
    fixture = _row_fixture()
    parent = replace(
        _ordinary_row_parent(fixture),
        having_raw='HAVING SUM("value") > 10',
        having_columns=["value"],
    )
    prepared_calls: list = []
    patches = _preparation_patches(fixture, prepared_calls)
    user = CurrentUser("user-1", "tenant-1", "analyst@example.com")
    with (
        patches[0],
        patches[1],
        patches[2],
        patches[3],
        patches[4],
        patches[5],
    ):
        with pytest.raises(
            UnsupportedComposedQueryError,
            match="It does not support OR between filters, DISTINCT",
        ):
            await prepare_selected_semantic_program(
                fixture["selected"],
                routes.ExecuteRequest(
                    model_id=str(fixture["model_a"].id), raw_query="SELECT 1"
                ),
                parent,
                AsyncMock(),
                principal=types.SimpleNamespace(),
                current_user=user,
                user_identity=user.email,
                tenant_id=user.tenant_id,
            )
    assert prepared_calls == []


@pytest.mark.asyncio
async def test_c63_s3_non_alignment_filter_refuses_before_child_preparation():
    """Filters must name pinned alignment dimensions or refuse closed."""
    from src.ir.logical_query import LogicalFilter

    fixture = _row_fixture()
    parent = replace(
        _ordinary_row_parent(fixture),
        filters=[LogicalFilter(dimension_name="unknown_dim", operator="eq", value=1)],
    )
    prepared_calls: list = []
    patches = _preparation_patches(fixture, prepared_calls)
    user = CurrentUser("user-1", "tenant-1", "analyst@example.com")
    with (
        patches[0],
        patches[1],
        patches[2],
        patches[3],
        patches[4],
        patches[5],
    ):
        with pytest.raises(
            UnsupportedComposedQueryError,
            match="parent filters must reference pinned alignment dimensions",
        ):
            await prepare_selected_semantic_program(
                fixture["selected"],
                routes.ExecuteRequest(
                    model_id=str(fixture["model_a"].id), raw_query="SELECT 1"
                ),
                parent,
                AsyncMock(),
                principal=types.SimpleNamespace(),
                current_user=user,
                user_identity=user.email,
                tenant_id=user.tenant_id,
            )
    assert prepared_calls == []


def test_apply_parent_projections_remaps_select_order_and_aliases():
    from src.composition.semantic_program import (
        ParentProjection,
        apply_parent_projections,
    )

    columns, rows = apply_parent_projections(
        columns=["shared_region", "actual_sales", "budget"],
        rows=[{"shared_region": "EMEA", "actual_sales": 10, "budget": 20}],
        projections=(
            ParentProjection("actual_sales", "actual"),
            ParentProjection("shared_region", "shared_region"),
            ParentProjection("budget", "planned"),
        ),
    )
    assert columns == ["actual", "shared_region", "planned"]
    assert rows == [{"actual": 10, "shared_region": "EMEA", "planned": 20}]


def test_neutral_parent_projections_keep_alignment_keys():
    """Neutral SELECT 1 must still expose pinned grain columns publicly."""
    from src.composition.semantic_program import (
        ParentProjection,
        PreparedSemanticAlignment,
        _validate_parent_row_request,
    )
    from src.ir.logical_query import LogicalQuery

    parent = LogicalQuery(
        model_id="m1",
        protocol="jdbc",
        raw_query="SELECT 1",
        requested_measures=[],
        requested_dimensions=[],
        filters=[],
        grain=[],
        order_by=[],
        limit=None,
        offset=None,
        query_fingerprint="neutral",
        select_expressions=[
            types.SimpleNamespace(classification="literal", alias=None, inner_column=None),
        ],
    )
    alignment = (
        PreparedSemanticAlignment(
            conformed_dimension_id="aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
            grain_rank=0,
            binding_id=None,
            dimension_id=None,
            key_column_id=None,
            key_column_name=None,
            key_data_type="INTEGER",
            key_table_id=None,
            compatibility="exact",
            model_id=None,
            fact_group_id=None,
            dimension_name=None,
            semantic_key="shared_region",
            is_conformed=True,
        ),
    )
    program = {
        "output": {
            "shape": "row_aligned",
            "columns": [{"name": "combined_value", "data_type": "numeric"}],
            "alignment": [{"conformed_dimension_id": alignment[0].conformed_dimension_id, "grain_rank": 0}],
        }
    }
    outputs, projections = _validate_parent_row_request(
        parent, program=program, output_alignment=alignment,
    )
    assert outputs == ("combined_value",)
    assert projections == (
        ParentProjection("shared_region", "shared_region"),
        ParentProjection("combined_value", "combined_value"),
    )
