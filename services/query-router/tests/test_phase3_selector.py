"""Phase 3-A semantic-program selector and refusal boundary tests."""
from __future__ import annotations

import copy
import types
import uuid
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import HTTPException, status
from pydantic import ValidationError

from src.ir.logical_query import LogicalQuery, UnsupportedComposedQueryError
from src.parsing.sql_parser import parse_sql_to_ir
from src.semantic.snapshot_resolver import (
    DeployedShape,
    SelectedSemanticProgram,
    resolve_ordinary_semantic_program_id,
    resolve_selected_semantic_program,
)


def _logical_query() -> LogicalQuery:
    return LogicalQuery(
        model_id="model-1",
        protocol="jdbc",
        raw_query="SELECT 1",
        requested_measures=[],
        requested_dimensions=[],
        filters=[],
        grain=[],
        order_by=[],
        limit=None,
        offset=None,
        query_fingerprint="selector-test",
    )


def _fixture():
    model_id = uuid.uuid4()
    group_a = uuid.uuid4()
    group_b = uuid.uuid4()
    table_a = uuid.uuid4()
    table_b = uuid.uuid4()
    column_a = uuid.uuid4()
    column_b = uuid.uuid4()
    measure_a = uuid.uuid4()
    measure_b = uuid.uuid4()
    operand_a = uuid.uuid4()
    operand_b = uuid.uuid4()
    program_id = uuid.uuid4()
    program = {
        "kind": "composite_measure",
        "operands": [
            {
                "id": str(operand_a),
                "name": "orders",
                "model_id": str(model_id),
                "fact_group_id": str(group_a),
                "measure_ids": [str(measure_a)],
                "dimension_bindings": [],
            },
            {
                "id": str(operand_b),
                "name": "payments",
                "model_id": str(model_id),
                "fact_group_id": str(group_b),
                "measure_ids": [str(measure_b)],
                "dimension_bindings": [],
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
            "shape": "scalar",
            "columns": [{"name": "value", "data_type": "numeric", "source": None}],
            "alignment": [],
        },
    }
    declaration = {
        "id": str(program_id),
        "name": "Orders plus payments",
        "semantic_program": program,
    }
    shape = DeployedShape(
        measures=[
            types.SimpleNamespace(
                id=measure_a,
                name="orders",
                default_agg="sum",
                source_column_id=column_a,
            ),
            types.SimpleNamespace(
                id=measure_b,
                name="payments",
                default_agg="sum",
                source_column_id=column_b,
            ),
        ],
        dimensions=[],
        hidden_column_ids=set(),
        physical_columns_all=set(),
        physical_columns_visible=set(),
        columns_by_id={
            str(column_a): {
                "id": str(column_a),
                "model_table_id": str(table_a),
                "column_name": "orders_amount",
            },
            str(column_b): {
                "id": str(column_b),
                "model_table_id": str(table_b),
                "column_name": "payments_amount",
            },
        },
        tables_by_id={
            str(table_a): {"id": str(table_a), "table_type": "fact"},
            str(table_b): {"id": str(table_b), "table_type": "fact"},
        },
        fact_groups=[
            {
                "id": str(group_a),
                "table_bindings": [{"model_table_id": str(table_a)}],
            },
            {
                "id": str(group_b),
                "table_bindings": [{"model_table_id": str(table_b)}],
            },
        ],
        semantic_programs=[declaration],
    )
    model = types.SimpleNamespace(
        id=model_id,
        display_name="Sales",
        project_id=uuid.uuid4(),
        deployed_version_id=uuid.uuid4(),
    )
    return model, shape, declaration, program, program_id


def _ordinary_fixture():
    model_id = uuid.uuid4()
    period_id = uuid.uuid4()
    region_id = uuid.uuid4()
    program_id = uuid.uuid4()
    program = {
        "kind": "table_program",
        "operands": [],
        "combine": {"const": 1},
        "output": {
            "shape": "row_aligned",
            "columns": [
                {"name": "actual_sales", "data_type": "numeric", "source": None},
                {"name": "budget", "data_type": "numeric", "source": None},
                {"name": "variance", "data_type": "numeric", "source": None},
            ],
            "alignment": [
                {"conformed_dimension_id": str(period_id), "grain_rank": 0},
                {"conformed_dimension_id": str(region_id), "grain_rank": 0},
            ],
        },
    }
    declaration = {
        "id": str(program_id),
        "name": "Sales budget",
        "semantic_program": program,
    }
    shape = DeployedShape(
        measures=[],
        dimensions=[],
        hidden_column_ids=set(),
        physical_columns_all=set(),
        physical_columns_visible=set(),
        conformed_dimensions=[
            {"id": str(period_id), "name": "shared_period"},
            {"id": str(region_id), "name": "shared_region"},
        ],
        semantic_programs=[declaration],
    )
    model = types.SimpleNamespace(
        id=model_id,
        slug="phase3orders",
        display_name="Phase 3 orders",
        deployed_version_id=uuid.uuid4(),
    )
    raw_query = (
        "SELECT shared_period, shared_region, "
        "SUM(actual_sales) AS actual_sales, SUM(budget) AS budget, "
        "SUM(variance) AS variance FROM phase3orders "
        "GROUP BY shared_period, shared_region "
        "ORDER BY shared_period, shared_region"
    )
    query = parse_sql_to_ir(raw_query, model_id=str(model_id), protocol="jdbc")
    return model, shape, declaration, program, program_id, query


async def _resolve_ordinary_with_shape(shape, model, query):
    db = AsyncMock()
    db.get = AsyncMock(return_value=model)
    with patch(
        "src.semantic.snapshot_resolver.resolve_deployed_shape",
        new=AsyncMock(return_value=shape),
    ):
        return await resolve_ordinary_semantic_program_id(model.id, db, query)


async def _resolve_with_shape(shape, model, selector):
    db = AsyncMock()
    db.get = AsyncMock(return_value=model)
    db.execute = _project_model_lookup()
    with patch(
        "src.semantic.snapshot_resolver.resolve_deployed_shape",
        new=AsyncMock(return_value=shape),
    ):
        return await resolve_selected_semantic_program(model.id, db, selector)


@pytest.mark.asyncio
async def test_selected_program_is_read_from_the_pinned_shape():
    model, shape, declaration, program, program_id = _fixture()

    selected = await _resolve_with_shape(shape, model, str(program_id))

    assert selected.model is model
    assert selected.shape is shape
    assert selected.declaration is declaration
    assert selected.semantic_program == program


@pytest.mark.asyncio
async def test_selected_program_refuses_a_group_that_binds_only_an_alias_of_the_measure_table():
    """Bug-11709 (owner decision): a measure belongs to its own fact table."""
    model, shape, declaration, program, program_id = _fixture()
    canonical_measure_id = program["operands"][0]["measure_ids"][0]
    canonical_table_id = next(
        table_id
        for table_id, table in shape.tables_by_id.items()
        if table.get("table_type") == "fact"
    )
    alias_table_id = str(uuid.uuid4())
    shape.tables_by_id[alias_table_id] = {
        "id": alias_table_id,
        "table_type": "fact",
        "alias_of_table_id": canonical_table_id,
    }
    alias_group = program["operands"][1]["fact_group_id"]
    shape.fact_groups[1]["table_bindings"] = [
        {"model_table_id": alias_table_id}
    ]
    shape.measures = [shape.measures[0]]
    program["operands"][1]["measure_ids"] = [canonical_measure_id]
    program["combine"]["args"][1]["ref"]["measure_id"] = canonical_measure_id

    with pytest.raises(UnsupportedComposedQueryError, match=f"is outside fact group {alias_group}"):
        await _resolve_with_shape(shape, model, str(program_id))


@pytest.mark.asyncio
async def test_ordinary_query_selects_one_matching_deployed_program():
    model, shape, _declaration, _program, program_id, query = _ordinary_fixture()

    selected_id = await _resolve_ordinary_with_shape(shape, model, query)

    assert selected_id == str(program_id)


@pytest.mark.asyncio
async def test_ordinary_query_selects_program_for_declared_alignment_subset():
    model, shape, _declaration, _program, program_id, query = _ordinary_fixture()
    query.requested_dimensions = ["shared_period"]
    query.grain = ["shared_period"]

    selected_id = await _resolve_ordinary_with_shape(shape, model, query)

    assert selected_id == str(program_id)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("requested_dimensions", "grain"),
    [
        ([], []),
        (["unknown_dimension"], ["unknown_dimension"]),
        (["shared_period"], ["shared_region"]),
    ],
)
async def test_ordinary_query_does_not_select_for_invalid_or_empty_grouping(
    requested_dimensions,
    grain,
):
    model, shape, _declaration, _program, _program_id, query = _ordinary_fixture()
    query.requested_dimensions = requested_dimensions
    query.grain = grain

    selected_id = await _resolve_ordinary_with_shape(shape, model, query)

    assert selected_id is None


@pytest.mark.asyncio
async def test_ordinary_query_with_no_matching_fields_keeps_ordinary_path_available():
    model, shape, _declaration, _program, _program_id, query = _ordinary_fixture()
    query.requested_measures = ["actual_sales", "budget", "other_value"]

    selected_id = await _resolve_ordinary_with_shape(shape, model, query)

    assert selected_id is None


@pytest.mark.asyncio
async def test_ordinary_query_refuses_ambiguous_deployed_programs():
    model, shape, declaration, _program, _program_id, query = _ordinary_fixture()
    duplicate = copy.deepcopy(declaration)
    duplicate["id"] = str(uuid.uuid4())
    shape.semantic_programs.append(duplicate)

    with pytest.raises(
        UnsupportedComposedQueryError,
        match="published field set must be made unambiguous",
    ):
        await _resolve_ordinary_with_shape(shape, model, query)


@pytest.mark.asyncio
async def test_ordinary_query_ignores_live_draft_and_reads_deployed_shape_only():
    model, shape, declaration, _program, program_id, query = _ordinary_fixture()
    draft = copy.deepcopy(declaration)
    draft["id"] = str(uuid.uuid4())
    draft["semantic_program"]["output"]["columns"][0]["name"] = "draft_sales"
    model.live_semantic_program = draft

    selected_id = await _resolve_ordinary_with_shape(shape, model, query)

    assert selected_id == str(program_id)


@pytest.mark.asyncio
@pytest.mark.real_snapshot_resolver
async def test_selected_program_uses_the_request_pinned_deployed_snapshot():
    from shared.db.models import Model, ModelVersion

    model, shape, declaration, program, program_id = _fixture()
    version = types.SimpleNamespace(snapshot_json={
        "measures": [
            {
                "id": str(measure.id),
                "name": f"measure-{index}",
                "default_agg": "sum",
                "source_column_id": str(measure.source_column_id),
            }
            for index, measure in enumerate(shape.measures)
        ],
        "columns": list(shape.columns_by_id.values()),
        "tables": list(shape.tables_by_id.values()),
        "fact_groups": shape.fact_groups,
        "semantic_programs": shape.semantic_programs,
    })

    async def _get(cls, _ident):
        return model if cls is Model else version if cls is ModelVersion else None

    db = AsyncMock()
    db.get = AsyncMock(side_effect=_get)
    selected = await resolve_selected_semantic_program(model.id, db, program_id)

    assert selected.semantic_program == program
    assert selected.declaration == declaration
    assert selected.shape.semantic_programs == [declaration]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case",
    ["missing", "duplicate", "malformed", "retracted_kind", "alignment", "scope"],
)
async def test_selected_program_refusals_are_typed_and_fail_closed(case):
    model, shape, _declaration, _program, program_id = _fixture()
    shape = copy.deepcopy(shape)
    if case == "missing":
        selector = uuid.uuid4()
    elif case == "duplicate":
        shape.semantic_programs.append(copy.deepcopy(shape.semantic_programs[0]))
        selector = program_id
    elif case == "malformed":
        shape.semantic_programs[0]["semantic_program"] = {"kind": "composite_measure"}
        selector = program_id
    elif case == "retracted_kind":
        shape.semantic_programs[0]["semantic_program"]["kind"] = "stacked_program"
        selector = program_id
    elif case == "alignment":
        program = shape.semantic_programs[0]["semantic_program"]
        conformed_id = str(uuid.uuid4())
        program["operands"][0]["dimension_bindings"] = [{
            "conformed_dimension_id": conformed_id,
            "binding_id": str(uuid.uuid4()),
            "grain_rank": 0,
        }]
        program["output"]["alignment"] = [{
            "conformed_dimension_id": conformed_id,
            "grain_rank": 0,
        }]
        selector = program_id
    else:
        shape.semantic_programs[0]["semantic_program"]["operands"][0]["model_id"] = str(
            uuid.uuid4()
        )
        selector = program_id

    with pytest.raises(UnsupportedComposedQueryError) as exc:
        await _resolve_with_shape(shape, model, selector)

    assert "cannot answer this question" in str(exc.value)


@pytest.mark.asyncio
async def test_malformed_selector_id_is_a_composed_query_refusal():
    model, shape, _declaration, _program, _program_id = _fixture()

    with pytest.raises(UnsupportedComposedQueryError, match="stable UUID selector"):
        await _resolve_with_shape(shape, model, "not-a-stable-id")


@pytest.mark.asyncio
async def test_measure_shape_allows_one_operand_direct_reference():
    model, shape, _declaration, _program, program_id = _fixture()
    measure_program = copy.deepcopy(shape.semantic_programs[0]["semantic_program"])
    operand = measure_program["operands"][0]
    measure_program["operands"] = [operand]
    measure_program["combine"] = {
        "ref": {
            "operand_id": operand["id"],
            "measure_id": operand["measure_ids"][0],
        }
    }
    measure_program["output"]["shape"] = "measure"
    shape.semantic_programs[0]["semantic_program"] = measure_program

    selected = await _resolve_with_shape(shape, model, program_id)

    assert selected.semantic_program["output"]["shape"] == "measure"
    assert len(selected.semantic_program["operands"]) == 1


@pytest.mark.asyncio
async def test_measure_shape_allows_nary_declarations_without_a_fixed_cap():
    model, shape, _declaration, _program, program_id = _fixture()
    measure_program = copy.deepcopy(shape.semantic_programs[0]["semantic_program"])
    first = measure_program["operands"][0]
    third = copy.deepcopy(first)
    third["id"] = str(uuid.uuid4())
    third["name"] = "orders-copy"
    measure_program["operands"].append(third)
    refs = [
        {"ref": {"operand_id": item["id"], "measure_id": item["measure_ids"][0]}}
        for item in measure_program["operands"]
    ]
    measure_program["combine"] = {"op": "sum", "args": refs}
    measure_program["output"]["shape"] = "measure"
    shape.semantic_programs[0]["semantic_program"] = measure_program

    selected = await _resolve_with_shape(shape, model, program_id)

    assert len(selected.semantic_program["operands"]) == 3
    assert selected.semantic_program["combine"]["op"] == "sum"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "combine",
    [
        {"const": True},
        {"op": "eq", "args": []},
    ],
)
async def test_measure_shape_rejects_non_numeric_combine_nodes(combine):
    model, shape, _declaration, _program, program_id = _fixture()
    shape = copy.deepcopy(shape)
    program = shape.semantic_programs[0]["semantic_program"]
    program["output"]["shape"] = "measure"
    program["combine"] = combine

    with pytest.raises(UnsupportedComposedQueryError):
        await _resolve_with_shape(shape, model, program_id)


@pytest.mark.asyncio
async def test_measure_shape_rejects_multiple_output_columns():
    model, shape, _declaration, _program, program_id = _fixture()
    shape = copy.deepcopy(shape)
    program = shape.semantic_programs[0]["semantic_program"]
    program["output"]["shape"] = "measure"
    program["output"]["columns"].append({
        "name": "other",
        "data_type": "numeric",
        "source": None,
    })

    with pytest.raises(UnsupportedComposedQueryError, match="exactly one output column"):
        await _resolve_with_shape(shape, model, program_id)


@pytest.mark.parametrize("request_model", ["home-model", "operand-model"])
def test_explicit_selection_is_refused_before_routing(request_model):
    from src.api import routes

    selector = str(uuid.uuid4())
    with pytest.raises(ValidationError, match="semantic_program_id is not a public query selector"):
        routes.ExecuteRequest(
            model_id=request_model,
            raw_query="SELECT 1",
            protocol="jdbc",
            semantic_program_id=selector,
        )


@pytest.mark.asyncio
async def test_ordinary_query_without_selector_enters_existing_composition_path():
    import src.api.composite_execution as qr_composite_execution
    import src.api.query_parameters as qr_query_parameters
    import src.semantic.snapshot_resolver as qr_snapshot_resolver

    from src.api import routes

    model, shape, declaration, program, program_id, query = _ordinary_fixture()
    body = routes.ExecuteRequest(
        model_id=str(model.id),
        raw_query=query.raw_query,
        protocol="jdbc",
    )
    auto_selector = AsyncMock(return_value=str(program_id))
    # The selected program carries its model and pinned shape: composition
    # admits the caller's FROM relations against them before any child runs.
    strict_resolver = AsyncMock(return_value=SelectedSemanticProgram(
        model=model, shape=shape, declaration=declaration, semantic_program=program,
    ))
    prepared = types.SimpleNamespace(
        selected=types.SimpleNamespace(
            semantic_program={"output": {"shape": "row_aligned"}},
        )
    )
    composer = AsyncMock(return_value=prepared)
    orchestrator = AsyncMock(return_value="ordinary-composite-response")
    with (
        patch.object(qr_query_parameters, "_bind_query_parameters", new=AsyncMock()),
        patch('src.api.query_parameters._parse', new=lambda _body: query),
        patch.object(qr_snapshot_resolver, "resolve_ordinary_semantic_program_id", new=auto_selector),
        patch.object(qr_snapshot_resolver, "resolve_selected_semantic_program", new=strict_resolver),
        patch(
            "src.composition.semantic_program.prepare_selected_semantic_program",
            new=composer,
        ),
        patch.object(qr_composite_execution, "_execute_selected_row_aligned_program", new=orchestrator),
    ):
        response = await routes._handle_execute(
            body,
            AsyncMock(),
            user_identity="analyst@example.com",
            tenant_id="tenant-1",
        )

    assert response == "ordinary-composite-response"
    auto_selector.assert_awaited_once()
    strict_resolver.assert_awaited_once()
    composer.assert_awaited_once()
    orchestrator.assert_awaited_once()
    assert orchestrator.await_args.kwargs["semantic_program_id"] == str(program_id)


@pytest.mark.asyncio
async def test_ordinary_query_without_matching_program_keeps_legacy_path():
    import src.api.query_parameters as qr_query_parameters
    import src.semantic.snapshot_resolver as qr_snapshot_resolver

    from src.api import routes

    model, _shape, _declaration, _program, _program_id, query = _ordinary_fixture()
    body = routes.ExecuteRequest(
        model_id=str(model.id),
        raw_query=query.raw_query,
        protocol="jdbc",
    )
    auto_selector = AsyncMock(return_value=None)
    separate_groups = AsyncMock(return_value=None)
    strict_resolver = AsyncMock()
    ordinary_gate = AsyncMock()
    ordinary_prepare = AsyncMock(side_effect=RuntimeError("ordinary path reached"))
    with (
        patch.object(qr_query_parameters, "_bind_query_parameters", new=AsyncMock()),
        patch('src.api.query_parameters._parse', new=lambda _body: query),
        patch.object(qr_snapshot_resolver, "resolve_ordinary_semantic_program_id", new=auto_selector),
        patch.object(
            qr_snapshot_resolver,
            "resolve_ordinary_separate_group_composition",
            new=separate_groups,
        ),
        patch.object(qr_snapshot_resolver, "resolve_selected_semantic_program", new=strict_resolver),
        patch.object(qr_snapshot_resolver, "ensure_deployed_query_execution_supported", new=ordinary_gate),
        patch('src.api.governed_query._prepare_governed_query', new=ordinary_prepare),
    ):
        with pytest.raises(RuntimeError, match="ordinary path reached"):
            await routes._handle_execute(
                body,
                AsyncMock(),
                user_identity="analyst@example.com",
                tenant_id="tenant-1",
            )

    auto_selector.assert_awaited_once()
    separate_groups.assert_awaited_once()
    strict_resolver.assert_not_awaited()
    ordinary_gate.assert_not_awaited()
    ordinary_prepare.assert_awaited_once()


@pytest.mark.asyncio
async def test_ordinary_query_without_program_uses_separate_group_composition():
    import src.api.composite_execution as qr_composite_execution
    import src.api.query_parameters as qr_query_parameters
    import src.semantic.snapshot_resolver as qr_snapshot_resolver

    from src.api import routes

    model, shape, _declaration, _program, _program_id, query = _ordinary_fixture()
    body = routes.ExecuteRequest(
        model_id=str(model.id),
        raw_query=query.raw_query,
        protocol="jdbc",
    )
    derived_id = str(uuid.uuid4())
    selected = SelectedSemanticProgram(
        model=model,
        shape=shape,
        declaration={"id": derived_id, "ordinary_derived": True},
        semantic_program={"output": {"shape": "row_aligned"}},
    )
    auto_selector = AsyncMock(return_value=None)
    separate_groups = AsyncMock(return_value=selected)
    strict_resolver = AsyncMock()
    prepared = types.SimpleNamespace(
        selected=types.SimpleNamespace(
            semantic_program={"output": {"shape": "row_aligned"}},
        )
    )
    composer = AsyncMock(return_value=prepared)
    orchestrator = AsyncMock(return_value="ordinary-separate-group-response")
    with (
        patch.object(qr_query_parameters, "_bind_query_parameters", new=AsyncMock()),
        patch('src.api.query_parameters._parse', new=lambda _body: query),
        patch.object(qr_snapshot_resolver, "resolve_ordinary_semantic_program_id", new=auto_selector),
        patch.object(
            qr_snapshot_resolver,
            "resolve_ordinary_separate_group_composition",
            new=separate_groups,
        ),
        patch.object(qr_snapshot_resolver, "resolve_selected_semantic_program", new=strict_resolver),
        patch(
            "src.composition.semantic_program.prepare_selected_semantic_program",
            new=composer,
        ),
        patch.object(qr_composite_execution, "_execute_selected_row_aligned_program", new=orchestrator),
    ):
        response = await routes._handle_execute(
            body,
            AsyncMock(),
            user_identity="analyst@example.com",
            tenant_id="tenant-1",
        )

    assert response == "ordinary-separate-group-response"
    auto_selector.assert_awaited_once()
    separate_groups.assert_awaited_once()
    strict_resolver.assert_not_awaited()
    composer.assert_awaited_once()
    orchestrator.assert_awaited_once()
    assert orchestrator.await_args.kwargs["semantic_program_id"] == derived_id


@pytest.mark.asyncio
@pytest.mark.parametrize("binding_case", ["stale", "missing", "matching"])
async def test_ordinary_derived_expected_deployment_checked_before_prepare(
    binding_case,
):
    """No-program composition must honor expected_deployments like published SP."""
    import src.api.composite_execution as qr_composite_execution
    import src.api.query_parameters as qr_query_parameters
    import src.semantic.snapshot_resolver as qr_snapshot_resolver

    from src.api import routes

    model, shape, _declaration, _program, _program_id, query = _ordinary_fixture()
    model.deploy_epoch = 7
    if binding_case == "stale":
        expected = {
            str(model.id): routes.ExpectedDeploymentBinding(
                model_id=str(model.id),
                deployed_version_id=str(model.deployed_version_id),
                deploy_epoch=model.deploy_epoch - 1,
            )
        }
    elif binding_case == "missing":
        expected = {}
    else:
        expected = {
            str(model.id): routes.ExpectedDeploymentBinding(
                model_id=str(model.id),
                deployed_version_id=str(model.deployed_version_id),
                deploy_epoch=model.deploy_epoch,
            )
        }

    body = routes.ExecuteRequest(
        model_id=str(model.id),
        raw_query=query.raw_query,
        protocol="jdbc",
        expected_deployments=expected,
    )
    db = AsyncMock()
    db.get = AsyncMock(return_value=model)
    selected = SelectedSemanticProgram(
        model=model,
        shape=shape,
        declaration={"id": str(uuid.uuid4()), "ordinary_derived": True},
        semantic_program={
            "operands": [{"model_id": str(model.id)}],
            "output": {"shape": "row_aligned"},
        },
    )
    prepared = types.SimpleNamespace(
        selected=types.SimpleNamespace(
            semantic_program={"output": {"shape": "row_aligned"}},
        )
    )
    composer = AsyncMock(return_value=prepared)
    orchestrator = AsyncMock(return_value="ordinary-derived-expected-ok")

    with (
        patch.object(qr_query_parameters, "_bind_query_parameters", new=AsyncMock()),
        patch('src.api.query_parameters._parse', new=lambda _body: query),
        patch.object(
            qr_snapshot_resolver,
            "resolve_ordinary_semantic_program_id",
            new=AsyncMock(return_value=None),
        ),
        patch(
            "src.semantic.snapshot_resolver.resolve_deployed_shape",
            new=AsyncMock(return_value=shape),
        ),
        patch(
            "src.semantic.ordinary_programs._separate_group_inputs",
            return_value=(query.requested_measures, [], query.requested_dimensions, False),
        ),
        patch("src.semantic.ordinary_programs._one_group_covers_measures", return_value=False),
        patch("src.api.governed_query.bind_composition_fields", new=AsyncMock()),
        patch(
            "src.semantic.ordinary_programs.build_ordinary_separate_group_program",
            new=lambda **_kwargs: selected,
        ),
        patch(
            "src.composition.semantic_program.prepare_selected_semantic_program",
            new=composer,
        ),
        patch.object(
            qr_composite_execution,
            "_execute_selected_row_aligned_program",
            new=orchestrator,
        ),
    ):
        # Real resolve_ordinary_separate_group_composition enforces deployments.
        if binding_case == "matching":
            response = await routes._handle_execute(
                body,
                db,
                user_identity="analyst@example.com",
                tenant_id="tenant-1",
            )
            assert response == "ordinary-derived-expected-ok"
            composer.assert_awaited_once()
            orchestrator.assert_awaited_once()
        else:
            with pytest.raises(HTTPException) as exc:
                await routes._handle_execute(
                    body,
                    db,
                    user_identity="analyst@example.com",
                    tenant_id="tenant-1",
                )
            assert exc.value.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT
            expected_message = (
                "deployment changed"
                if binding_case == "stale"
                else "binding is missing"
            )
            assert expected_message in str(exc.value.detail)
            composer.assert_not_awaited()
            orchestrator.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("binding_case", ["stale", "missing"])
async def test_expected_deployment_mismatch_refuses_before_prepare_or_child_work(
    binding_case,
):
    import src.api.query_parameters as qr_query_parameters
    import src.semantic.snapshot_resolver as qr_snapshot_resolver

    from src.api import routes

    model, shape, _declaration, _program, program_id = _fixture()
    model.deploy_epoch = 7
    body = routes.ExecuteRequest(
        model_id=str(model.id),
        raw_query="SELECT 1",
        protocol="jdbc",
        expected_deployments=(
            {
                str(model.id): routes.ExpectedDeploymentBinding(
                    model_id=str(model.id),
                    deployed_version_id=str(model.deployed_version_id),
                    deploy_epoch=model.deploy_epoch - 1,
                )
            }
            if binding_case == "stale"
            else {}
        ),
    )
    db = AsyncMock()
    db.get = AsyncMock(return_value=model)
    composer = AsyncMock()

    with (
        patch.object(qr_query_parameters, "_bind_query_parameters", new=AsyncMock()),
        patch('src.api.query_parameters._parse', new=lambda _body: _logical_query()),
        patch.object(qr_snapshot_resolver, "resolve_ordinary_semantic_program_id", new=AsyncMock(return_value=str(program_id))),
        patch(
            "src.semantic.snapshot_resolver.resolve_deployed_shape",
            new=AsyncMock(return_value=shape),
        ),
        patch(
            "src.composition.semantic_program.prepare_selected_semantic_program",
            new=composer,
        ),
    ):
        with pytest.raises(HTTPException) as exc:
            await routes._handle_execute(
                body,
                db,
                user_identity="analyst@example.com",
                tenant_id="tenant-1",
            )

    assert exc.value.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT
    expected_message = (
        "deployment changed" if binding_case == "stale" else "binding is missing"
    )
    assert expected_message in str(exc.value.detail)
    composer.assert_not_awaited()
    assert db.get.await_count == 1


@pytest.mark.asyncio
async def test_second_operand_deployment_mismatch_refuses_before_child_shape_or_prepare():
    import src.api.query_parameters as qr_query_parameters
    import src.semantic.snapshot_resolver as qr_snapshot_resolver

    from src.api import routes

    root_model, shape, _declaration, source_program, program_id = _fixture()
    root_model.deploy_epoch = 4
    child_model_id = uuid.uuid4()
    child_model = types.SimpleNamespace(
        id=child_model_id,
        display_name="Payments",
        project_id=root_model.project_id,
        deployed_version_id=uuid.uuid4(),
        deploy_epoch=9,
    )
    program = copy.deepcopy(source_program)
    program["operands"][1]["model_id"] = str(child_model_id)
    shape.semantic_programs[0]["semantic_program"] = program

    body = routes.ExecuteRequest(
        model_id=str(root_model.id),
        raw_query="SELECT 1",
        protocol="jdbc",
        expected_deployments={
            str(root_model.id): routes.ExpectedDeploymentBinding(
                model_id=str(root_model.id),
                deployed_version_id=str(root_model.deployed_version_id),
                deploy_epoch=root_model.deploy_epoch,
            ),
            str(child_model_id): routes.ExpectedDeploymentBinding(
                model_id=str(child_model_id),
                deployed_version_id=str(child_model.deployed_version_id),
                deploy_epoch=child_model.deploy_epoch - 1,
            ),
        },
    )
    db = AsyncMock()
    db.get = AsyncMock(return_value=root_model)
    db.execute = _project_model_lookup(child_model)
    child_shape = AsyncMock(return_value=shape)
    composer = AsyncMock()

    with (
        patch.object(qr_query_parameters, "_bind_query_parameters", new=AsyncMock()),
        patch('src.api.query_parameters._parse', new=lambda _body: _logical_query()),
        patch.object(qr_snapshot_resolver, "resolve_ordinary_semantic_program_id", new=AsyncMock(return_value=str(program_id))),
        patch(
            "src.semantic.snapshot_resolver.resolve_deployed_shape",
            new=child_shape,
        ),
        patch(
            "src.composition.semantic_program.prepare_selected_semantic_program",
            new=composer,
        ),
    ):
        with pytest.raises(HTTPException) as exc:
            await routes._handle_execute(
                body,
                db,
                user_identity="analyst@example.com",
                tenant_id="tenant-1",
            )

    assert exc.value.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT
    assert "deployment changed" in str(exc.value.detail)
    assert child_shape.await_count == 1
    composer.assert_not_awaited()
    assert db.get.await_count == 1


def _project_model_lookup(*models):
    """``db.execute`` for a model lookup: a row only when id and project are both bound."""
    async def execute(statement):
        values = set(statement.compile().params.values())
        found = next((m for m in models if {m.id, m.project_id} <= values), None)
        return types.SimpleNamespace(scalar_one_or_none=lambda: found)

    return AsyncMock(side_effect=execute)


@pytest.mark.asyncio
@pytest.mark.parametrize("operand_model", ["other_project", "unknown"])
async def test_an_operand_model_of_another_project_reads_as_unknown(operand_model):
    """Bug-14129: another project's model and an unknown id give one refusal."""
    root_model, shape, _declaration, source_program, program_id = _fixture()
    foreign = types.SimpleNamespace(
        id=uuid.uuid4(), display_name="Payments", project_id=uuid.uuid4(),
        deployed_version_id=uuid.uuid4(), deploy_epoch=1,
    )
    program = copy.deepcopy(source_program)
    program["operands"][1]["model_id"] = str(foreign.id if operand_model == "other_project" else uuid.uuid4())
    shape.semantic_programs[0]["semantic_program"] = program
    db = AsyncMock()
    db.get = AsyncMock(return_value=root_model)
    db.execute = _project_model_lookup(foreign)
    with patch(
        "src.semantic.snapshot_resolver.resolve_deployed_shape",
        new=AsyncMock(return_value=shape),
    ), pytest.raises(UnsupportedComposedQueryError) as refused:
        await resolve_selected_semantic_program(root_model.id, db, program_id)

    assert str(refused.value) == (
        f'Model "{root_model.display_name}" cannot answer this question: '
        "a model this calculation reads is not a model of this project"
    )


@pytest.mark.asyncio
async def test_selected_program_accepts_alias_group_without_copying_measure():
    model, shape, declaration, program, program_id = _fixture()
    canonical_measure_id = program["operands"][0]["measure_ids"][0]
    canonical_table_id = next(
        table_id
        for table_id, table in shape.tables_by_id.items()
        if table.get("table_type") == "fact"
    )
    alias_table_id = str(uuid.uuid4())
    shape.tables_by_id[alias_table_id] = {
        "id": alias_table_id,
        "table_type": "fact",
        "alias_of_table_id": canonical_table_id,
    }
    # The selected alias reuses the canonical measure row only because this
    # occurrence explicitly aliases that measure's pinned source column too.
    canonical_column_id = str(shape.measures[0].source_column_id)
    canonical_column = shape.columns_by_id[canonical_column_id]
    alias_column_id = str(uuid.uuid4())
    shape.columns_by_id[alias_column_id] = {
        **canonical_column,
        "id": alias_column_id,
        "model_table_id": alias_table_id,
        "alias_of_column_id": canonical_column_id,
    }
    alias_group = program["operands"][1]["fact_group_id"]
    shape.fact_groups[1]["table_bindings"] = [
        {"model_table_id": alias_table_id}
    ]
    shape.measures = [shape.measures[0]]
    program["operands"][1]["measure_ids"] = [canonical_measure_id]
    program["combine"]["args"][1]["ref"]["measure_id"] = canonical_measure_id

    selected = await _resolve_with_shape(shape, model, str(program_id))

    assert selected.declaration is declaration
    assert selected.semantic_program["operands"][1]["fact_group_id"] == alias_group
    assert len(selected.shape.measures) == 1
