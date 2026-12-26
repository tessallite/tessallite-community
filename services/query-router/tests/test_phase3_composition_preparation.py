"""Focused tests for the pinned scalar composition preparation seam."""
from __future__ import annotations

import asyncio

import types
import uuid
import sqlite3
from dataclasses import replace
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import HTTPException

from shared.auth.middleware import CurrentUser
from src.api import routes
from src.composition.semantic_program import (
    PreparedSemanticAlignment,
    _canonical_operand_sql,
    prepare_selected_semantic_program,
)
from src.parsing.sql_parser import parse_sql_to_ir
from src.ir.logical_query import (
    LogicalQuery,
    RouteDecision,
    SelectExpression,
    UnsupportedComposedQueryError,
)
from src.semantic.snapshot_resolver import DeployedShape, SelectedSemanticProgram

import src.security.persona_gate as qr_persona_gate


@pytest.mark.parametrize("sql", [
    'SELECT "alpha__sales"."region" FROM "alpha__sales"',
    'SELECT "alpha__sales"."region", "alpha__sales"."value" FROM "alpha__sales"',
    'SELECT "alpha__sales"."region" FROM sales AS "alpha__sales"',
    'SELECT "alpha__sales"."region" FROM (SELECT region FROM sales) AS "alpha__sales"',
    'WITH "alpha__sales" AS (SELECT region FROM sales) '
    'SELECT "alpha__sales"."region" FROM "alpha__sales"',
])
async def test_from_qualifiers_are_not_composed_grouping_fields(sql):
    """Bug-11914: FROM names bind normally, including JDBC collision names."""
    body = routes.ExecuteRequest(model_id=str(uuid.uuid4()), raw_query=sql)
    body.relation_aliases = {"alpha__sales": body.model_id}
    logical = routes._parse(body)
    db = AsyncMock()

    assert await routes._resolve_qualified_grouping(
        body, logical, db, tenant_id="tenant",
        current_user=None, persona=None, service_scope_verified=False,
    ) is None
    db.get.assert_not_awaited()
    db.execute.assert_not_awaited()
    assert logical.raw_query == body.raw_query == sql


@pytest.mark.parametrize("form", ["plain", "parenthesized", "missing-group", "two-fields", "unknown", "unreferenced-protocol-alias"])
async def test_only_a_resolved_catalogue_uses_composed_grouping(form, monkeypatch):
    """Local names and protocol mappings do not replace declared shared bindings."""
    home = types.SimpleNamespace(id=uuid.uuid4(), slug="sales", project_id=uuid.uuid4())
    other = types.SimpleNamespace(id=uuid.uuid4(), slug="refunds", project_id=home.project_id)
    project = types.SimpleNamespace(slug="alpha")
    catalog = "tenant__alpha__refunds" if form != "unknown" else "unknown__refunds"
    field = f'"{catalog}".region'
    projection = f'({field}) AS area' if form == "parenthesized" else field
    if form == "two-fields":
        projection += f', "{catalog}".country'
    sql = f'SELECT {projection}' + ('' if form == "missing-group" else ', SUM(value)') + ' FROM sales'
    if form != "missing-group":
        sql += f' GROUP BY {field}'
    body = routes.ExecuteRequest(model_id=str(home.id), raw_query=sql,
        relation_aliases={catalog: str(home.id)} if form == "unreferenced-protocol-alias" else {})
    logical = routes._parse(body)
    db = AsyncMock()
    db.get.return_value = home
    db.execute.return_value = types.SimpleNamespace(all=lambda: [(home, project), (other, project)])
    other_shape = types.SimpleNamespace(
        dimensions=[types.SimpleNamespace(id="region-id", name="region")],
        conformed_bindings_by_id={"binding-id": {"dimension_id": "region-id", "conformed_dimension_id": "shared-id"}},
    )
    home_shape = types.SimpleNamespace(conformed_dimensions=[{"id": "shared-id", "name": "shared_region"}])
    shapes = AsyncMock(side_effect=lambda model, _db: other_shape if model is other else home_shape)
    monkeypatch.setattr('src.semantic.snapshot_resolver.resolve_deployed_shape', shapes)
    other_persona = types.SimpleNamespace(id="other-persona")
    monkeypatch.setattr('shared.auth.project_access.ensure_project_model_access', AsyncMock())
    monkeypatch.setattr(qr_persona_gate, 'resolve_execution_persona', AsyncMock(return_value=other_persona))
    bind = AsyncMock(return_value=types.SimpleNamespace(
        resolved_dimensions=[types.SimpleNamespace(id="region-id")], deployed_shape=other_shape,
    ))
    monkeypatch.setattr('src.security.persona_gate.bind_query_with_persona_surface', bind)
    caller = dict(tenant_id="tenant", current_user=types.SimpleNamespace(), persona=None,
                  service_scope_verified=False)
    if form in {"missing-group", "two-fields", "unknown"}:
        with pytest.raises(HTTPException) as refused:
            await routes._resolve_qualified_grouping(body, logical, db, **caller)
        assert refused.value.status_code == 422
        assert refused.value.detail["error_type"] == "composed_query_unsupported"
    else:
        assert await routes._resolve_qualified_grouping(body, logical, db, **caller) == (
            str(other.id), "shared-id", {"binding-id"},
        )
        # The qualified field binds over the qualified model's own persona surface.
        assert bind.await_args.kwargs["persona"] is other_persona
        assert bind.await_args.args[0].model_id == str(other.id)
        assert logical.requested_dimensions == logical.grain == ["shared_region"]
        assert logical.select_expressions[0].inner_column == "shared_region"
        assert logical.select_expressions[0].alias == ("area" if form == "parenthesized" else "region")
    assert body.raw_query == sql


def test_row_aligned_child_uses_bare_source_dimension_before_staging():
    alignment = PreparedSemanticAlignment(
        conformed_dimension_id=str(uuid.uuid4()),
        grain_rank=0,
        binding_id=str(uuid.uuid4()),
        dimension_id=str(uuid.uuid4()),
        key_column_id=str(uuid.uuid4()),
        key_column_name="region_id",
        key_data_type="INTEGER",
        key_table_id=str(uuid.uuid4()),
        compatibility="exact",
        model_id=str(uuid.uuid4()),
        fact_group_id=str(uuid.uuid4()),
        dimension_name="region_id",
        semantic_key="shared_region_id",
    )

    raw_query = _canonical_operand_sql(
        model_slug="sales",
        measure_name="revenue",
        aggregation="sum",
        alignment=(alignment,),
        output_alignment=(alignment,),
    )
    logical = parse_sql_to_ir(
        raw_query,
        str(uuid.uuid4()),
        protocol="jdbc",
        input_dialect="postgres",
    )

    assert 'AS "__tessallite_alignment_0"' not in raw_query
    assert logical.select_expressions[0].alias is None
    assert logical.select_expressions[-1].alias == "__tessallite_operand_value"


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


def _program_fixture():
    model_a = types.SimpleNamespace(
        id=uuid.uuid4(),
        slug="sales_a",
        display_name="Sales A",
        project_id=uuid.uuid4(),
        deployed_version_id=uuid.uuid4(),
    )
    model_b = types.SimpleNamespace(
        id=uuid.uuid4(),
        slug="sales_b",
        display_name="Sales B",
        project_id=model_a.project_id,
        deployed_version_id=uuid.uuid4(),
    )
    group_a, group_b = uuid.uuid4(), uuid.uuid4()
    table_a, table_b = uuid.uuid4(), uuid.uuid4()
    column_a, column_b = uuid.uuid4(), uuid.uuid4()
    measure_a, measure_b = uuid.uuid4(), uuid.uuid4()
    operand_a, operand_b = uuid.uuid4(), uuid.uuid4()
    program_id = uuid.uuid4()
    program = {
        "kind": "composite_measure",
        "operands": [
            {
                "id": str(operand_a),
                "name": "a",
                "model_id": str(model_a.id),
                "fact_group_id": str(group_a),
                "measure_ids": [str(measure_a)],
                "dimension_bindings": [],
            },
            {
                "id": str(operand_b),
                "name": "b",
                "model_id": str(model_b.id),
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
    declaration = {"id": str(program_id), "semantic_program": program}
    shape_a = DeployedShape(
        measures=[types.SimpleNamespace(
            id=measure_a,
            name="revenue",
            default_agg="sum",
            source_column_id=column_a,
        )],
        dimensions=[], hidden_column_ids=set(), physical_columns_all=set(),
        physical_columns_visible=set(),
        columns_by_id={
            str(column_a): {
                "id": str(column_a),
                "model_table_id": str(table_a),
                "column_name": "revenue_amount",
            },
        },
        tables_by_id={
            str(table_a): {"id": str(table_a), "table_type": "fact"},
        },
        fact_groups=[{
            "id": str(group_a),
            "table_bindings": [{"model_table_id": str(table_a)}],
        }],
    )
    shape_b = DeployedShape(
        measures=[types.SimpleNamespace(
            id=measure_b,
            name="cost",
            default_agg="sum",
            source_column_id=column_b,
        )],
        dimensions=[], hidden_column_ids=set(), physical_columns_all=set(),
        physical_columns_visible=set(),
        columns_by_id={
            str(column_b): {
                "id": str(column_b),
                "model_table_id": str(table_b),
                "column_name": "cost_amount",
            },
        },
        tables_by_id={
            str(table_b): {"id": str(table_b), "table_type": "fact"},
        },
        fact_groups=[{
            "id": str(group_b),
            "table_bindings": [{"model_table_id": str(table_b)}],
        }],
    )
    selected = SelectedSemanticProgram(
        model=model_a,
        shape=shape_a,
        declaration=declaration,
        semantic_program=program,
    )
    return selected, model_a, model_b, shape_a, shape_b, operand_a, operand_b, measure_a, measure_b


@pytest.mark.asyncio
@pytest.mark.parametrize("conflict", [None, "home", "foreign"])
async def test_requested_groups_forward_per_model_and_never_rewrite_published_operands(conflict):
    selected, model_a, model_b, shape_a, shape_b, *_ = _program_fixture()
    user = CurrentUser("user", "tenant", "analyst@example.test")
    declared = {operand["model_id"]: operand["fact_group_id"] for operand in selected.semantic_program["operands"]}
    requested = dict(declared)
    if conflict:
        requested[str(model_a.id) if conflict == "home" else str(model_b.id)] = str(uuid.uuid4())
    calls = []
    async def prepare(logical, body, _db, **kwargs):
        calls.append((body, logical))
        return routes.GovernedQueryPreparation(logical_query=logical,
            bound=types.SimpleNamespace(model=types.SimpleNamespace(id=body.model_id)),
            persona=kwargs["persona"], field_compatibility=None, compiled_rls=None, rls_policy_hash="")
    with (
        patch("src.composition.semantic_program.load_authorized_model", new=AsyncMock(
            side_effect=lambda *_a, **kw: {str(model_a.id): model_a, str(model_b.id): model_b}[kw["model_id"]])),
        patch("src.composition.semantic_program.resolve_deployed_shape", new=AsyncMock(
            side_effect=lambda model, _db: {str(model_a.id): shape_a, str(model_b.id): shape_b}[str(model.id)])),
        patch("src.security.persona_gate.resolve_execution_persona", new=AsyncMock(return_value=None)),
        patch("src.composition.semantic_program.ensure_deployed_query_execution_supported", new=AsyncMock()),
        patch('src.api.governed_query._prepare_governed_query', new=AsyncMock(side_effect=prepare)),
        patch('src.api.governed_query._route_prepared_query', new=AsyncMock(return_value=RouteDecision('source', '', 'probe'))),
    ):
        async def run():
            return await prepare_selected_semantic_program(selected,
                routes.ExecuteRequest(model_id=str(model_a.id), raw_query="SELECT 1",
                    fact_group_id=requested[str(model_a.id)], model_fact_groups={str(model_b.id): requested[str(model_b.id)]}),
                _parent_query(), AsyncMock(), principal=types.SimpleNamespace(), current_user=user,
                user_identity=user.email, tenant_id=user.tenant_id)
        if conflict:
            with pytest.raises(routes.UnsupportedComposedQueryError):
                await run()
            assert calls == []
        else:
            await run()
            assert {body.model_id: body.fact_group_id for body, _ in calls} == declared
            assert {body.model_id: logical.composed_fact_group_id for body, logical in calls} == declared
    assert {operand["model_id"]: operand["fact_group_id"] for operand in selected.semantic_program["operands"]} == declared


@pytest.mark.asyncio
@pytest.mark.parametrize("choices, expected_foreign", [
    (None, None),
    ("chosen", "chosen"),
    ("other-model-only", None),
])
async def test_foreign_operand_uses_the_callers_choice_for_its_own_model(choices, expected_foreign):
    """Bug-10452 (T20-A6-04): each operand asks the ordinary resolver with the
    caller's chosen Persona for ITS model; the home operand keeps persona_id; a
    model without a choice resolves exactly as before (no choice)."""
    (
        selected, model_a, model_b, shape_a, shape_b, *_rest,
    ) = _program_fixture()
    user = CurrentUser("user-1", "tenant-1", "analyst@example.com")
    home_persona, foreign_choice = str(uuid.uuid4()), str(uuid.uuid4())
    model_personas = {
        None: None,
        "chosen": {str(model_b.id).upper(): foreign_choice},
        "other-model-only": {str(uuid.uuid4()): foreign_choice},
    }[choices]
    requested: dict[str, str | None] = {}

    async def _resolve(*_args, **kwargs):
        requested[kwargs["model_id"]] = kwargs["requested_persona_id"]
        return types.SimpleNamespace(id=uuid.uuid4())

    async def _prepare(logical, body, _db, **kwargs):
        return routes.GovernedQueryPreparation(
            logical_query=logical,
            bound=types.SimpleNamespace(model=types.SimpleNamespace(id=body.model_id)),
            persona=kwargs["persona"], field_compatibility=None,
            compiled_rls=None, rls_policy_hash="",
        )

    with (
        patch("src.composition.semantic_program.load_authorized_model", new=AsyncMock(
            side_effect=lambda *_a, **kw: {str(model_a.id): model_a, str(model_b.id): model_b}[kw["model_id"]])),
        patch("src.composition.semantic_program.resolve_deployed_shape", new=AsyncMock(
            side_effect=lambda model, _db: {str(model_a.id): shape_a, str(model_b.id): shape_b}[str(model.id)])),
        patch("src.security.persona_gate.resolve_execution_persona", new=AsyncMock(side_effect=_resolve)),
        patch("src.composition.semantic_program.ensure_deployed_query_execution_supported", new=AsyncMock()),
        patch('src.api.governed_query._prepare_governed_query', new=AsyncMock(side_effect=_prepare)),
        patch('src.api.governed_query._route_prepared_query', new=AsyncMock(return_value=RouteDecision('source', 'SELECT', 'test'))),
    ):
        await prepare_selected_semantic_program(
            selected,
            routes.ExecuteRequest(model_id=str(model_a.id), raw_query="SELECT 1",
                                  persona_id=home_persona, model_personas=model_personas),
            _parent_query(), AsyncMock(),
            principal=types.SimpleNamespace(), current_user=user,
            user_identity=user.email, tenant_id=user.tenant_id,
        )

    assert requested[str(model_a.id)] == home_persona
    assert requested[str(model_b.id)] == (foreign_choice if expected_foreign else None)


@pytest.mark.asyncio
async def test_two_distinct_operands_use_shared_governed_preparation_once_each():
    (
        selected, model_a, model_b, shape_a, shape_b,
        operand_a, operand_b, measure_a, measure_b,
    ) = _program_fixture()
    db = AsyncMock()
    user = CurrentUser("user-1", "tenant-1", "analyst@example.com")
    aggregate_decision = RouteDecision("aggregate", "SELECT aggregate", "fixture aggregate")
    source_decision = RouteDecision("source", "SELECT source", "fixture source")
    personas = {
        str(model_a.id): types.SimpleNamespace(id=uuid.uuid4()),
        str(model_b.id): types.SimpleNamespace(id=uuid.uuid4()),
    }
    prepared_calls = []

    async def _authorized(*_args, **kwargs):
        return {str(model_a.id): model_a, str(model_b.id): model_b}[kwargs["model_id"]]

    async def _shape(model, _db):
        return {str(model_a.id): shape_a, str(model_b.id): shape_b}[str(model.id)]

    async def _prepare(logical, body, _db, **kwargs):
        prepared_calls.append((logical, body, kwargs))
        return routes.GovernedQueryPreparation(
            logical_query=logical,
            bound=types.SimpleNamespace(model=types.SimpleNamespace(id=body.model_id)),
            persona=kwargs["persona"],
            field_compatibility=None,
            compiled_rls=None,
            rls_policy_hash="",
        )

    with (
        patch(
            "src.composition.semantic_program.load_authorized_model",
            new=AsyncMock(side_effect=_authorized),
        ) as authorized,
        patch(
            "src.composition.semantic_program.resolve_deployed_shape",
            new=AsyncMock(side_effect=_shape),
        ),
        patch(
            "src.security.persona_gate.resolve_execution_persona",
            new=AsyncMock(side_effect=lambda *args, **kwargs: personas[kwargs["model_id"]]),
        ) as resolve_persona,
        patch(
            "src.composition.semantic_program.ensure_deployed_query_execution_supported",
            new=AsyncMock(),
        ) as ensure_supported,
        patch('src.api.governed_query._prepare_governed_query', new=AsyncMock(side_effect=_prepare)) as prepare,
        patch('src.api.governed_query._route_prepared_query', new=AsyncMock(side_effect=[aggregate_decision, source_decision, aggregate_decision, source_decision])) as route,
    ):
        result = await prepare_selected_semantic_program(
            selected,
            routes.ExecuteRequest(model_id=str(model_a.id), raw_query="SELECT 1"),
            _parent_query(),
            db,
            principal=types.SimpleNamespace(),
            current_user=user,
            user_identity=user.email,
            tenant_id=user.tenant_id,
        )
        other_parent = replace(_parent_query(), query_fingerprint="other-parent")
        other = await prepare_selected_semantic_program(
            selected,
            routes.ExecuteRequest(model_id=str(model_a.id), raw_query="SELECT 1"),
            other_parent,
            db,
            principal=types.SimpleNamespace(),
            current_user=user,
            user_identity=user.email,
            tenant_id=user.tenant_id,
        )

    assert len(result.operands) == 2
    assert [op.operand_hash for op in result.operands] == [
        op.operand_hash for op in other.operands
    ]
    assert [op.logical_query.query_fingerprint for op in result.operands] == [
        op.logical_query.query_fingerprint for op in other.operands
    ]
    assert [ref.prepared_operand_index for ref in result.combine_refs] == [0, 1]
    assert result.combine_operator == "add"
    assert result.operands[0].decision is aggregate_decision
    assert result.operands[1].decision is source_decision
    assert other.operands[0].decision is aggregate_decision
    assert other.operands[1].decision is source_decision
    assert [op.logical_query.requested_measures for op in result.operands] == [
        ["revenue"], ["cost"],
    ]
    assert [op.logical_query.requested_dimensions for op in result.operands] == [
        [], [],
    ]
    assert [op.logical_query.grain for op in result.operands] == [[], []]
    assert authorized.await_count == 4
    assert resolve_persona.await_count == 4
    assert ensure_supported.await_count == 4
    assert prepare.await_count == 4
    assert route.await_count == 4
    assert all(op.logical_query.composed_fact_group_id for op in result.operands)
    assert [call[0].requested_measures for call in prepared_calls] == [
        ["revenue"], ["cost"], ["revenue"], ["cost"],
    ]
    assert all("CREATE" not in call[1].raw_query.upper() for call in prepared_calls)


@pytest.mark.asyncio
async def test_unrelated_fact_group_refuses_before_binding_or_routing():
    selected, model_a, _model_b, shape_a, _shape_b, *_ = _program_fixture()
    unrelated_table_id = uuid.uuid4()
    unrelated_group_id = uuid.uuid4()
    shape_a.tables_by_id[str(unrelated_table_id)] = {
        "id": str(unrelated_table_id),
        "table_type": "fact",
    }
    shape_a.fact_groups.append({
        "id": str(unrelated_group_id),
        "table_bindings": [{"model_table_id": str(unrelated_table_id)}],
    })
    selected.semantic_program["operands"][0]["fact_group_id"] = str(
        unrelated_group_id
    )

    db = AsyncMock()
    user = CurrentUser("user-1", "tenant-1", "analyst@example.com")
    bind = AsyncMock()
    route = AsyncMock()

    with (
        patch(
            "src.composition.semantic_program.load_authorized_model",
            new=AsyncMock(return_value=model_a),
        ),
        patch(
            "src.composition.semantic_program.resolve_deployed_shape",
            new=AsyncMock(return_value=shape_a),
        ),
        patch(
            "src.composition.semantic_program.ensure_deployed_query_execution_supported",
            new=AsyncMock(),
        ) as ensure_supported,
        patch('src.api.governed_query._prepare_governed_query', new=bind),
        patch('src.api.governed_query._route_prepared_query', new=route),
    ):
        with pytest.raises(
            UnsupportedComposedQueryError,
            match="operand measure .* is outside fact group",
        ):
            await prepare_selected_semantic_program(
                selected,
                routes.ExecuteRequest(
                    model_id=str(model_a.id),
                    raw_query="SELECT 1",
                ),
                _parent_query(),
                db,
                principal=types.SimpleNamespace(),
                current_user=user,
                user_identity=user.email,
                tenant_id=user.tenant_id,
            )

    ensure_supported.assert_not_awaited()
    bind.assert_not_awaited()
    route.assert_not_awaited()


@pytest.mark.asyncio
async def test_identical_operands_prepare_once_but_keep_both_combine_references():
    selected, model_a, _model_b, shape_a, _shape_b, operand_a, _operand_b, measure_a, _measure_b = _program_fixture()
    duplicate_id = uuid.uuid4()
    program = selected.semantic_program
    program["operands"][1] = {
        **program["operands"][0],
        "id": str(duplicate_id),
        "name": "a-copy",
    }
    program["combine"]["args"][1] = {
        "ref": {"operand_id": str(duplicate_id), "measure_id": str(measure_a)}
    }
    shape = shape_a
    db = AsyncMock()
    user = CurrentUser("user-1", "tenant-1", "analyst@example.com")
    persona = types.SimpleNamespace(id=uuid.uuid4())

    async def _prepare(logical, _body, _db, **kwargs):
        return routes.GovernedQueryPreparation(
            logical_query=logical,
            bound=types.SimpleNamespace(model=types.SimpleNamespace(id=logical.model_id)),
            persona=kwargs["persona"],
            field_compatibility=None,
            compiled_rls=None,
            rls_policy_hash="",
        )

    with (
        patch("src.composition.semantic_program.load_authorized_model", new=AsyncMock(return_value=model_a)) as authorized,
        patch("src.composition.semantic_program.resolve_deployed_shape", new=AsyncMock(return_value=shape)),
        patch("src.security.persona_gate.resolve_execution_persona", new=AsyncMock(return_value=persona)),
        patch("src.composition.semantic_program.ensure_deployed_query_execution_supported", new=AsyncMock()),
        patch('src.api.governed_query._prepare_governed_query', new=AsyncMock(side_effect=_prepare)) as prepare,
        patch('src.api.governed_query._route_prepared_query', new=AsyncMock(return_value=RouteDecision('source', 'SELECT', 'test'))),
    ):
        result = await prepare_selected_semantic_program(
            selected,
            routes.ExecuteRequest(model_id=str(model_a.id), raw_query="SELECT 1"),
            _parent_query(),
            db,
            principal=types.SimpleNamespace(),
            current_user=user,
            user_identity=user.email,
            tenant_id=user.tenant_id,
        )

    assert len(result.operands) == 1
    assert len(result.combine_refs) == 2
    assert result.combine_refs[0].prepared_operand_index == result.combine_refs[1].prepared_operand_index == 0
    assert authorized.await_count == 1
    assert prepare.await_count == 1


@pytest.mark.asyncio
async def test_authorize_only_preparation_governs_every_operand_but_never_routes():
    """Receipt reads need the permission decision only (Lane A): every operand
    still passes the governed preparation, but no routing work happens."""
    selected, model_a, _model_b, shape_a, _shape_b, _oa, _ob, measure_a, _mb = _program_fixture()
    duplicate_id = uuid.uuid4()
    program = selected.semantic_program
    program["operands"][1] = {**program["operands"][0], "id": str(duplicate_id), "name": "a-copy"}
    program["combine"]["args"][1] = {
        "ref": {"operand_id": str(duplicate_id), "measure_id": str(measure_a)}
    }
    user = CurrentUser("user-1", "tenant-1", "analyst@example.com")
    persona = types.SimpleNamespace(id=uuid.uuid4())

    async def _prepare(logical, _body, _db, **kwargs):
        return routes.GovernedQueryPreparation(
            logical_query=logical,
            bound=types.SimpleNamespace(model=types.SimpleNamespace(id=logical.model_id)),
            persona=kwargs["persona"], field_compatibility=None,
            compiled_rls=None, rls_policy_hash="",
        )

    route = AsyncMock(return_value=RouteDecision("source", "SELECT", "test"))
    with (
        patch("src.composition.semantic_program.load_authorized_model", new=AsyncMock(return_value=model_a)),
        patch("src.composition.semantic_program.resolve_deployed_shape", new=AsyncMock(return_value=shape_a)),
        patch("src.security.persona_gate.resolve_execution_persona", new=AsyncMock(return_value=persona)),
        patch("src.composition.semantic_program.ensure_deployed_query_execution_supported", new=AsyncMock()),
        patch('src.api.governed_query._prepare_governed_query', new=AsyncMock(side_effect=_prepare)) as prepare,
        patch('src.api.governed_query._route_prepared_query', new=route),
    ):
        result = await prepare_selected_semantic_program(
            selected,
            routes.ExecuteRequest(model_id=str(model_a.id), raw_query="SELECT 1"),
            _parent_query(), AsyncMock(),
            principal=types.SimpleNamespace(), current_user=user,
            user_identity=user.email, tenant_id=user.tenant_id,
            route_operands=False,
        )

    assert prepare.await_count == len(result.operands) >= 1
    route.assert_not_awaited()
    assert all(operand.decision is None for operand in result.operands)


@pytest.mark.asyncio
async def test_authorize_only_operand_checks_are_shared_only_within_one_request_scope():
    """Lane A: inside a receipt listing, identical operand checks for the same
    caller and persona run once; outside that scope, or when routing, each runs."""
    selected, model_a, _model_b, shape_a, *_ = _program_fixture()
    user = CurrentUser("user-1", "tenant-1", "analyst@example.com")
    persona = types.SimpleNamespace(id=uuid.uuid4())

    async def _prepare(logical, _body, _db, **kwargs):
        await asyncio.sleep(0.01)
        return routes.GovernedQueryPreparation(
            logical_query=logical,
            bound=types.SimpleNamespace(model=types.SimpleNamespace(id=logical.model_id)),
            persona=kwargs["persona"], field_compatibility=None,
            compiled_rls=None, rls_policy_hash="",
        )

    async def run(**kwargs):
        return await prepare_selected_semantic_program(
            selected,
            routes.ExecuteRequest(model_id=str(model_a.id), raw_query="SELECT 1"),
            _parent_query(), AsyncMock(),
            principal=types.SimpleNamespace(), current_user=user,
            user_identity=user.email, tenant_id=user.tenant_id, **kwargs,
        )

    with (
        patch("src.composition.semantic_program.load_authorized_model",
              new=AsyncMock(side_effect=lambda *_a, **kw: model_a)),
        patch("src.composition.semantic_program.resolve_deployed_shape",
              new=AsyncMock(return_value=shape_a)),
        patch("src.security.persona_gate.resolve_execution_persona", new=AsyncMock(return_value=persona)),
        patch("src.composition.semantic_program.ensure_deployed_query_execution_supported", new=AsyncMock()),
        patch('src.api.governed_query._prepare_governed_query', new=AsyncMock(side_effect=_prepare)) as prepare,
        patch('src.api.governed_query._route_prepared_query', new=AsyncMock(return_value=RouteDecision('source', 'SELECT', 'test'))),
    ):
        program = selected.semantic_program
        program["operands"][1] = {**program["operands"][0], "id": str(uuid.uuid4()), "name": "copy"}
        program["combine"]["args"][1] = {"ref": {
            "operand_id": program["operands"][1]["id"],
            "measure_id": program["combine"]["args"][0]["ref"]["measure_id"],
        }}
        token = routes.request_preparation_memo.set({})
        try:
            await asyncio.gather(*(run(route_operands=False) for _ in range(3)))
            in_scope = prepare.await_count
            await run(route_operands=True)  # executing preparation never reuses
            routed = prepare.await_count - in_scope
        finally:
            routes.request_preparation_memo.reset(token)
        await run(route_operands=False)  # outside the request scope
        outside = prepare.await_count - in_scope - routed

    assert in_scope == 1
    assert routed == 1
    assert outside == 1


@pytest.mark.asyncio
async def test_sum_distinct_is_refused_before_any_composed_child_work():
    selected, model_a, *_ = _program_fixture()
    parent = parse_sql_to_ir(
        "SELECT SUM(DISTINCT revenue) AS total FROM sales_a",
        str(model_a.id),
        protocol="jdbc",
        input_dialect="postgres",
    )
    # Duplicate source values make a silently lowered SUM observably wrong.
    with sqlite3.connect(":memory:") as source:
        source.execute("CREATE TABLE amounts (revenue INTEGER)")
        source.executemany("INSERT INTO amounts VALUES (?)", [(10,), (10,)])
        exact = source.execute("SELECT SUM(DISTINCT revenue) FROM amounts").fetchone()[0]
        inflated = source.execute("SELECT SUM(revenue) FROM amounts").fetchone()[0]
    assert (exact, inflated) == (10, 20)

    with patch("src.composition.semantic_program.load_authorized_model", new=AsyncMock()) as load:
        with pytest.raises(UnsupportedComposedQueryError, match="aggregate DISTINCT other than COUNT DISTINCT"):
            await prepare_selected_semantic_program(
                selected,
                routes.ExecuteRequest(model_id=str(model_a.id), raw_query=parent.raw_query),
                parent,
                AsyncMock(),
                principal=types.SimpleNamespace(),
                current_user=CurrentUser("user-1", "tenant-1", "analyst@example.com"),
                user_identity="analyst@example.com",
                tenant_id="tenant-1",
            )
    load.assert_not_awaited()


@pytest.mark.asyncio
async def test_child_persona_denial_stops_before_binding_other_operands():
    selected, model_a, model_b, shape_a, shape_b, *_ = _program_fixture()
    db = AsyncMock()
    user = CurrentUser("user-1", "tenant-1", "analyst@example.com")
    denied = HTTPException(status_code=403, detail="denied")

    async def _resolve_persona(*_args, **kwargs):
        if kwargs["model_id"] == str(model_b.id):
            raise denied
        return types.SimpleNamespace(id=uuid.uuid4())

    with (
        patch(
            "src.composition.semantic_program.load_authorized_model",
            new=AsyncMock(side_effect=[model_a, model_b]),
        ),
        patch(
            "src.composition.semantic_program.resolve_deployed_shape",
            new=AsyncMock(side_effect=[shape_a, shape_b]),
        ),
        patch(
            "src.security.persona_gate.resolve_execution_persona",
            new=AsyncMock(side_effect=_resolve_persona),
        ),
        patch(
            "src.composition.semantic_program.ensure_deployed_query_execution_supported",
            new=AsyncMock(),
        ),
        patch('src.api.governed_query._prepare_governed_query', new=AsyncMock()) as prepare,
        patch('src.api.governed_query._route_prepared_query', new=AsyncMock(return_value=RouteDecision('source', 'SELECT', 'test'))),
    ):
        with pytest.raises(HTTPException) as exc:
            await prepare_selected_semantic_program(
                selected,
                routes.ExecuteRequest(model_id=str(model_a.id), raw_query="SELECT 1"),
                _parent_query(),
                db,
                principal=types.SimpleNamespace(),
                current_user=user,
                user_identity=user.email,
                tenant_id=user.tenant_id,
            )
    assert exc.value.status_code == 403
    prepare.assert_not_awaited()


@pytest.mark.asyncio
async def test_child_model_access_denial_stops_before_any_binding():
    selected, model_a, model_b, shape_a, shape_b, *_ = _program_fixture()
    db = AsyncMock()
    user = CurrentUser("user-1", "tenant-1", "analyst@example.com")
    denied = HTTPException(status_code=403, detail="model access denied")

    async def _authorize(*_args, **kwargs):
        if kwargs["model_id"] == str(model_b.id):
            raise denied
        return model_a

    with (
        patch(
            "src.composition.semantic_program.load_authorized_model",
            new=AsyncMock(side_effect=_authorize),
        ),
        patch(
            "src.composition.semantic_program.resolve_deployed_shape",
            new=AsyncMock(side_effect=[shape_a, shape_b]),
        ),
        patch(
            "src.security.persona_gate.resolve_execution_persona",
            new=AsyncMock(return_value=types.SimpleNamespace(id=uuid.uuid4())),
        ),
        patch('src.api.governed_query._prepare_governed_query', new=AsyncMock()) as prepare,
    ):
        with pytest.raises(HTTPException) as exc:
            await prepare_selected_semantic_program(
                selected,
                routes.ExecuteRequest(model_id=str(model_a.id), raw_query="SELECT 1"),
                _parent_query(),
                db,
                principal=types.SimpleNamespace(),
                current_user=user,
                user_identity=user.email,
                tenant_id=user.tenant_id,
            )
    assert exc.value.status_code == 403
    prepare.assert_not_awaited()


@pytest.mark.asyncio
async def test_non_neutral_parent_measure_or_projection_is_refused():
    selected, model_a, *_ = _program_fixture()
    parents = [
        replace(_parent_query(), requested_measures=["unrelated_measure"]),
        replace(
            _parent_query(),
            select_expressions=[
                SelectExpression(
                    raw_text="revenue",
                    alias=None,
                    classification="passthrough",
                    agg_function=None,
                    inner_column="revenue",
                    inner_literal=None,
                )
            ],
        ),
    ]
    for parent in parents:
        with pytest.raises(
            UnsupportedComposedQueryError, match="neutral literal parent projection"
        ):
            await prepare_selected_semantic_program(
                selected,
                routes.ExecuteRequest(model_id=str(model_a.id), raw_query="SELECT 1"),
                parent,
                AsyncMock(),
                principal=types.SimpleNamespace(),
                current_user=CurrentUser("user-1", "tenant-1", "analyst@example.com"),
                user_identity="analyst@example.com",
                tenant_id="tenant-1",
            )


@pytest.mark.asyncio
async def test_parent_filter_refuses_before_governed_child_preparation():
    selected, model_a, *_ = _program_fixture()
    parent = replace(
        _parent_query(),
        filters=[types.SimpleNamespace(field="region")],
    )
    prepare = AsyncMock()

    with patch('src.api.governed_query._prepare_governed_query', new=prepare):
        with pytest.raises(
            UnsupportedComposedQueryError,
            match="cannot be prepared:.*neutral literal parent projection",
        ):
            await prepare_selected_semantic_program(
                selected,
                routes.ExecuteRequest(model_id=str(model_a.id), raw_query="SELECT 1"),
                parent,
                AsyncMock(),
                principal=types.SimpleNamespace(),
                current_user=CurrentUser(
                    "user-1", "tenant-1", "analyst@example.com"
                ),
                user_identity="analyst@example.com",
                tenant_id="tenant-1",
            )

    prepare.assert_not_awaited()


def _three_measure_program_fixture():
    selected, model_a, _model_b, shape_a, _shape_b, operand_a, operand_b, measure_a, measure_b = (
        _program_fixture()
    )
    group_c = uuid.uuid4()
    table_b = uuid.uuid4()
    table_c = uuid.uuid4()
    column_b = uuid.uuid4()
    column_c = uuid.uuid4()
    measure_c = uuid.uuid4()
    operand_c = uuid.uuid4()
    program = selected.semantic_program
    group_b = uuid.UUID(program["operands"][1]["fact_group_id"])
    shape_a.measures.append(
        types.SimpleNamespace(
            id=measure_b,
            name="cost",
            default_agg="sum",
            source_column_id=column_b,
        )
    )
    shape_a.columns_by_id[str(column_b)] = {
        "id": str(column_b),
        "model_table_id": str(table_b),
        "column_name": "cost_amount",
    }
    shape_a.tables_by_id[str(table_b)] = {
        "id": str(table_b),
        "table_type": "fact",
    }
    shape_a.fact_groups.append({
        "id": str(group_b),
        "table_bindings": [{"model_table_id": str(table_b)}],
    })
    shape_a.measures.append(
        types.SimpleNamespace(
            id=measure_c,
            name="margin",
            default_agg="sum",
            source_column_id=column_c,
        )
    )
    shape_a.columns_by_id[str(column_c)] = {
        "id": str(column_c),
        "model_table_id": str(table_c),
        "column_name": "margin_amount",
    }
    shape_a.tables_by_id[str(table_c)] = {
        "id": str(table_c),
        "table_type": "fact",
    }
    shape_a.fact_groups.append({
        "id": str(group_c),
        "table_bindings": [{"model_table_id": str(table_c)}],
    })
    program["output"]["shape"] = "measure"
    program["operands"][1] = {
        **program["operands"][1],
        "model_id": str(model_a.id),
        "fact_group_id": str(program["operands"][1]["fact_group_id"]),
    }
    program["operands"].append({
        "id": str(operand_c),
        "name": "margin",
        "model_id": str(model_a.id),
        "fact_group_id": str(group_c),
        "measure_ids": [str(measure_c)],
        "dimension_bindings": [],
    })
    program["combine"] = {
        "op": "sum",
        "args": [
            {"ref": {"operand_id": str(operand_a), "measure_id": str(measure_a)}},
            {"ref": {"operand_id": str(operand_b), "measure_id": str(measure_b)}},
            {"ref": {"operand_id": str(operand_c), "measure_id": str(measure_c)}},
        ],
    }
    return selected, model_a, shape_a, operand_a, measure_a, operand_b, measure_b, operand_c, measure_c


@pytest.mark.asyncio
async def test_measure_preparation_supports_one_operand_direct_reference():
    selected, model_a, _model_b, shape_a, _shape_b, operand_a, _operand_b, measure_a, _measure_b = (
        _program_fixture()
    )
    program = selected.semantic_program
    program["output"]["shape"] = "measure"
    program["operands"] = [program["operands"][0]]
    program["combine"] = {
        "ref": {"operand_id": str(operand_a), "measure_id": str(measure_a)}
    }
    db = AsyncMock()
    user = CurrentUser("user-1", "tenant-1", "analyst@example.com")

    with (
        patch(
            "src.composition.semantic_program.load_authorized_model",
            new=AsyncMock(return_value=model_a),
        ),
        patch(
            "src.composition.semantic_program.resolve_deployed_shape",
            new=AsyncMock(return_value=shape_a),
        ),
        patch(
            "src.security.persona_gate.resolve_execution_persona",
            new=AsyncMock(return_value=types.SimpleNamespace(id=uuid.uuid4())),
        ),
        patch(
            "src.composition.semantic_program.ensure_deployed_query_execution_supported",
            new=AsyncMock(),
        ),
        patch('src.api.governed_query._prepare_governed_query', new=AsyncMock(return_value=routes.GovernedQueryPreparation(logical_query=types.SimpleNamespace(), bound=types.SimpleNamespace(), persona=None, field_compatibility=None, compiled_rls=None, rls_policy_hash=''))),
        patch('src.api.governed_query._route_prepared_query', new=AsyncMock(return_value=RouteDecision('source', 'SELECT', 'test'))),
    ):
        result = await prepare_selected_semantic_program(
            selected,
            routes.ExecuteRequest(model_id=str(model_a.id), raw_query="SELECT 1"),
            _parent_query(),
            db,
            principal=types.SimpleNamespace(),
            current_user=user,
            user_identity=user.email,
            tenant_id=user.tenant_id,
        )

    assert len(result.operands) == 1
    assert result.combine_operator == "ref"
    assert result.combine_refs[0].prepared_operand_index == 0


@pytest.mark.asyncio
async def test_measure_preparation_supports_nary_sum_in_reference_order():
    (
        selected,
        model_a,
        shape_a,
        operand_a,
        measure_a,
        operand_b,
        measure_b,
        operand_c,
        measure_c,
    ) = _three_measure_program_fixture()
    db = AsyncMock()
    user = CurrentUser("user-1", "tenant-1", "analyst@example.com")
    prepare = AsyncMock(
        return_value=routes.GovernedQueryPreparation(
            logical_query=types.SimpleNamespace(),
            bound=types.SimpleNamespace(),
            persona=None,
            field_compatibility=None,
            compiled_rls=None,
            rls_policy_hash="",
        )
    )

    with (
        patch(
            "src.composition.semantic_program.load_authorized_model",
            new=AsyncMock(return_value=model_a),
        ),
        patch(
            "src.composition.semantic_program.resolve_deployed_shape",
            new=AsyncMock(return_value=shape_a),
        ),
        patch(
            "src.security.persona_gate.resolve_execution_persona",
            new=AsyncMock(return_value=types.SimpleNamespace(id=uuid.uuid4())),
        ),
        patch(
            "src.composition.semantic_program.ensure_deployed_query_execution_supported",
            new=AsyncMock(),
        ),
        patch('src.api.governed_query._prepare_governed_query', new=prepare),
        patch('src.api.governed_query._route_prepared_query', new=AsyncMock(return_value=RouteDecision('source', 'SELECT', 'test'))),
    ):
        result = await prepare_selected_semantic_program(
            selected,
            routes.ExecuteRequest(model_id=str(model_a.id), raw_query="SELECT 1"),
            _parent_query(),
            db,
            principal=types.SimpleNamespace(),
            current_user=user,
            user_identity=user.email,
            tenant_id=user.tenant_id,
        )

    assert len(result.operands) == 3
    assert result.combine_operator == "sum"
    assert [(ref.operand_id, ref.measure_id, ref.prepared_operand_index) for ref in result.combine_refs] == [
        (str(operand_a), str(measure_a), 0),
        (str(operand_b), str(measure_b), 1),
        (str(operand_c), str(measure_c), 2),
    ]
    assert prepare.await_count == 3


def test_child_logical_query_fingerprint_includes_security_scope():
    """Bug-10040: same semantic child, different persona/user must not collide."""
    from src.composition.semantic_program import _child_logical_query

    body = types.SimpleNamespace(protocol="jdbc", resolved_parameters={})
    common = dict(
        body=body,
        model_id=str(uuid.uuid4()),
        model_slug="sales",
        measure_name="revenue",
        aggregation="sum",
        fact_group_id=str(uuid.uuid4()),
        deployed_version_id=str(uuid.uuid4()),
        alignment=(),
        output_alignment=(),
        filters=(),
    )
    persona = str(uuid.uuid4())
    a = _child_logical_query(
        **common, persona_id=persona, user_identity="alice@example.com"
    )
    b = _child_logical_query(
        **common, persona_id=str(uuid.uuid4()), user_identity="alice@example.com"
    )
    c = _child_logical_query(
        **common, persona_id=persona, user_identity="bob@example.com"
    )
    d = _child_logical_query(
        **common, persona_id=persona, user_identity="alice@example.com"
    )
    assert a.query_fingerprint != b.query_fingerprint
    assert a.query_fingerprint != c.query_fingerprint
    assert a.query_fingerprint == d.query_fingerprint
