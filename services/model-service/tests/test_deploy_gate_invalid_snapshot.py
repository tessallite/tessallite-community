"""F-013-14 / F-101-11 / F-016-12 (Bug-9052) — deploy refuses invalid snapshots.

``_validate_snapshot_for_deploy`` previously proved only that a snapshot had
SHAPE (some measures/dimensions/columns). It did not prove the content was
SERVABLE, so a model with an ``is_invalid`` measure/dimension (the binder skips
the matcher and falls back to source for these) or a UDA that never validated
(a generated date-hierarchy key invalidated by schema drift) published cleanly
and then failed / misrouted at query time — Deploy looked like a health
certificate it was not. The gate now refuses these with a 409.
"""
from __future__ import annotations

import copy
import types
import uuid
from contextlib import nullcontext
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException

from shared.db.models import Model, ModelColumn, ModelVersion, UserDefinedAttribute
from shared.model_snapshot.import_contracts import SnapshotSchemaError
from shared.model_snapshot.preflight import validate_snapshot_values
from src.api.versions import _validate_snapshot_for_deploy

from .conftest import (
    NOW,
    TEST_MODEL_ID,
    TEST_PROJECT_ID,
    bound_model_session,
    get_by_class,
    make_mock_db,
    make_model,
    routed_execute,
)


def _base_snapshot(**extra):
    snap = {
        "schema_version": 5,
        "tables": [{"id": str(uuid.uuid4()), "physical_name": "events", "table_type": "dim_detail"}],
        "measures": [],
        "dimensions": [{"id": str(uuid.uuid4()), "name": "region"}],
        "columns": [{"id": str(uuid.uuid4()), "column_name": "amount", "data_type": "numeric"}],
    }
    snap.update(extra)
    if "columns" not in extra:
        snap["columns"][0]["model_table_id"] = snap["tables"][0]["id"]
        for table in snap["tables"]:
            for column in list(snap["columns"]):
                if table.get("alias_of_table_id") == column["model_table_id"]:
                    snap["columns"].append({
                        **column,
                        "id": str(uuid.uuid4()),
                        "model_table_id": table["id"],
                        "alias_of_column_id": column["id"],
                    })
    if "measures" not in extra and snap["tables"][0]["table_type"] == "fact":
        snap["measures"].append({
            "id": str(uuid.uuid4()), "name": "revenue", "source_column_id": snap["columns"][0]["id"],
        })
    return snap


def _measure_snapshot():
    table_id = str(uuid.uuid4())
    return _base_snapshot(
        tables=[{"id": table_id, "physical_name": "events", "table_type": "fact"}],
        fact_groups=[{"id": str(uuid.uuid4()), "table_bindings": [{"model_table_id": table_id}]}],
        joins=[],
    )


def _deploy(snapshot):
    _validate_snapshot_for_deploy(snapshot, uuid.uuid4(), 5)


def test_valid_snapshot_passes():
    # No is_invalid / unvalidated content -> no raise.
    _deploy(_measure_snapshot())


def test_published_snapshot_with_multiple_fact_groups_passes_the_shape_gate():
    """Phase 1 publishes the complete immutable definition.

    The query-router's interim composed-query guard refuses serving this shape
    until Phase 3; model-service must still be able to deploy the snapshot so
    that the published declaration is available to that later phase.
    """
    _deploy(
        _base_snapshot(
            fact_groups=[
                {"id": str(uuid.uuid4()), "name": "Orders", "slug": "orders"},
                {"id": str(uuid.uuid4()), "name": "Payments", "slug": "payments"},
            ]
        )
    )


def test_complete_multi_fact_population_passes_deploy_gate():
    sales_id = str(uuid.uuid4())
    budget_id = str(uuid.uuid4())
    sales_group_id = str(uuid.uuid4())
    budget_group_id = str(uuid.uuid4())
    snapshot = _base_snapshot(
        tables=[
            {"id": sales_id, "physical_name": "sales", "table_type": "fact"},
            {"id": budget_id, "physical_name": "budget", "table_type": "fact"},
            {"id": str(uuid.uuid4()), "physical_name": "region", "table_type": "dim_detail"},
        ],
        fact_groups=[
            {
                "id": sales_group_id,
                "table_bindings": [
                    {
                        "fact_group_id": sales_group_id,
                        "model_table_id": sales_id,
                    }
                ],
            },
            {
                "id": budget_group_id,
                "table_bindings": [
                    {
                        "fact_group_id": budget_group_id,
                        "model_table_id": budget_id,
                    }
                ],
            },
        ],
    )
    _deploy(snapshot)


def test_duplicate_canonical_fact_membership_is_refused_at_deploy():
    sales_id = str(uuid.uuid4())
    budget_id = str(uuid.uuid4())
    sales_group_id = str(uuid.uuid4())
    budget_group_id = str(uuid.uuid4())
    snapshot = _base_snapshot(
        tables=[
            {"id": sales_id, "physical_name": "sales", "table_type": "fact"},
            {"id": budget_id, "physical_name": "budget", "table_type": "fact"},
        ],
        fact_groups=[
            {
                "id": sales_group_id,
                "table_bindings": [
                    {"fact_group_id": sales_group_id, "model_table_id": sales_id}
                ],
            },
            {
                "id": budget_group_id,
                "table_bindings": [
                    {"fact_group_id": budget_group_id, "model_table_id": budget_id}
                ],
            },
            {
                "id": str(uuid.uuid4()),
                "table_bindings": [{"model_table_id": sales_id}],
            },
        ],
        measures=[],
    )
    with pytest.raises(HTTPException, match="exactly one FactGroup owner"):
        _deploy(snapshot)


def test_combined_fact_group_and_alias_in_another_group_pass_deploy():
    sales_id = str(uuid.uuid4())
    budget_id = str(uuid.uuid4())
    alias_id = str(uuid.uuid4())
    combined_id = str(uuid.uuid4())
    alias_group_id = str(uuid.uuid4())
    model_id, source_id = map(str, (uuid.uuid4(), uuid.uuid4()))
    snapshot = _base_snapshot(
        model={"id": model_id}, data_sources=[{"id": source_id, "model_id": model_id}],
        tables=[
            {
                "id": sales_id,
                "model_id": model_id,
                "source_id": source_id,
                "physical_name": "sales",
                "table_type": "fact",
            },
            {
                "id": budget_id,
                "model_id": model_id,
                "source_id": source_id,
                "physical_name": "budget",
                "table_type": "fact",
            },
            {
                "id": alias_id,
                "alias_of_table_id": sales_id,
                "model_id": model_id,
                "source_id": source_id,
                "physical_name": "sales",
                "table_type": "fact",
            },
        ],
        fact_groups=[
            {
                "id": combined_id,
                "table_bindings": [
                    {"fact_group_id": combined_id, "model_table_id": sales_id},
                    {"fact_group_id": combined_id, "model_table_id": budget_id},
                ],
            },
            {
                "id": alias_group_id,
                "table_bindings": [
                    {"fact_group_id": alias_group_id, "model_table_id": alias_id},
                ],
            },
        ],
    )
    lookup_id = str(uuid.uuid4())
    lookup_key_id = str(uuid.uuid4())
    snapshot["tables"].append({"id": lookup_id, "physical_name": "regions", "table_type": "dim_detail"})
    snapshot["columns"].append({
        "id": lookup_key_id, "model_table_id": lookup_id, "column_name": "region_key", "data_type": "numeric",
    })
    alias_key = next(column for column in snapshot["columns"] if column["model_table_id"] == alias_id)
    snapshot["joins"] = [{
        "id": str(uuid.uuid4()), "left_table_id": alias_id, "right_table_id": lookup_id,
        "left_column_id": alias_key["id"], "right_column_id": lookup_key_id,
        "join_type": "left", "cardinality": "many_to_one",
    }]
    _deploy(snapshot)


def test_canonical_and_alias_in_the_same_group_are_refused_at_deploy():
    sales_id = str(uuid.uuid4())
    alias_id = str(uuid.uuid4())
    group_id = str(uuid.uuid4())
    snapshot = _base_snapshot(
        tables=[
            {
                "id": sales_id,
                "model_id": "model",
                "source_id": "source",
                "physical_name": "sales",
                "table_type": "fact",
            },
            {
                "id": alias_id,
                "alias_of_table_id": sales_id,
                "model_id": "model",
                "source_id": "source",
                "physical_name": "sales",
                "table_type": "fact",
            },
        ],
        fact_groups=[
            {
                "id": group_id,
                "table_bindings": [
                    {"fact_group_id": group_id, "model_table_id": sales_id},
                    {"fact_group_id": group_id, "model_table_id": alias_id},
                ],
            }
        ],
        measures=[],
    )
    with pytest.raises(HTTPException, match="more than one occurrence"):
        _deploy(snapshot)


def test_invalid_measure_is_refused():
    snap = _measure_snapshot()
    snap["measures"][0].update(name="broken", is_invalid=True)
    with pytest.raises(HTTPException) as ei:
        _deploy(snap)
    assert ei.value.status_code == 409
    assert "broken" in ei.value.detail


@pytest.mark.parametrize("mode,refused", [
    (None, True), ("row_first", True),
    ("expression_as_written", False), ("per_row_then_aggregate", False),
])
def test_calculated_measure_publishes_only_with_a_declared_mode(mode, refused):
    """Deploy publishes the stored snapshot, so a calculated measure saved
    without one of the two modes is refused there too. Bug-17002."""
    snap = _measure_snapshot()
    snap["measures"].append({
        "id": str(uuid.uuid4()), "name": "margin", "measure_type": "calculated",
        "expression": 'measure("revenue") / 2', "calc_agg_mode": mode,
    })
    if not refused:
        _deploy(snap)
        return
    with pytest.raises(HTTPException) as ei:
        _deploy(snap)
    assert ei.value.status_code == 409
    assert "margin" in ei.value.detail and "calc_agg_mode" in ei.value.detail


def test_invalid_dimension_is_refused():
    snap = _base_snapshot(
        dimensions=[{"id": str(uuid.uuid4()), "name": "bad_dim", "is_invalid": True}]
    )
    with pytest.raises(HTTPException) as ei:
        _deploy(snap)
    assert ei.value.status_code == 409
    assert "bad_dim" in ei.value.detail


def test_unvalidated_uda_is_refused():
    snap = _base_snapshot(
        user_defined_attributes=[
            {"id": str(uuid.uuid4()), "name": "fy_year", "validated": False}
        ]
    )
    with pytest.raises(HTTPException) as ei:
        _deploy(snap)
    assert ei.value.status_code == 409
    assert "fy_year" in ei.value.detail


def test_uda_with_validation_error_is_refused():
    snap = _base_snapshot(
        user_defined_attributes=[
            {
                "id": str(uuid.uuid4()),
                "name": "fy_qtr",
                "validated": True,
                "validation_error": "column dropped",
            }
        ]
    )
    with pytest.raises(HTTPException) as ei:
        _deploy(snap)
    assert ei.value.status_code == 409
    assert "fy_qtr" in ei.value.detail


def test_validated_uda_passes():
    snap = _base_snapshot(
        user_defined_attributes=[
            {"id": str(uuid.uuid4()), "name": "fy_year", "validated": True}
        ]
    )
    _deploy(snap)  # no raise


@pytest.mark.parametrize("field", ["expression", "target_expression", "guided"])
def test_kpi_reference_to_a_kpi_missing_from_the_version_is_refused(field):
    """Bug-14557: a kpi() reference the version cannot resolve never deploys."""
    def _kpi(name, **fields):
        return {"id": str(uuid.uuid4()), "name": name, "expression": 'measure("revenue")', **fields}

    reference = {field: 'kpi("Gross Margin")'}
    if field == "target_expression":
        reference["target_type"] = "expression"
    elif field == "guided":
        generated = '(literal(1.0) * kpi("Gross Margin"))'
        reference = {
            "expression": "literal(11)",
            "business_definition": {
                "builder": "business_kpi", "version": 1,
                "formula": {"type": "composite_score", "components": [{"kpi_name": "Gross Margin", "weight": 1.0}]},
                "_compiled": {"expression": generated, "base_expression": generated},
            },
        }
    resolved = _base_snapshot(kpis=[_kpi("Gross Margin"), _kpi("Margin Share", **reference)])
    _deploy(resolved)

    with pytest.raises(HTTPException) as ei:
        _deploy(_base_snapshot(kpis=[_kpi("Margin Share", **reference)]))
    assert ei.value.status_code == 409
    assert "KPI 'Margin Share' refers to KPI 'Gross Margin'" in ei.value.detail


def test_multi_table_snapshot_without_fact_is_allowed_as_a_draft_shape():
    snap = _base_snapshot(
        tables=[
            {"id": str(uuid.uuid4()), "physical_name": "customers", "table_type": "dim_detail"},
            {"id": str(uuid.uuid4()), "physical_name": "regions", "table_type": "dim_detail"},
        ]
    )
    _deploy(snap)


def test_bug_8614_single_table_snapshot_is_implicitly_fact():
    snap = _base_snapshot(
        tables=[{"id": str(uuid.uuid4()), "physical_name": "events", "table_type": "dim_detail"}]
    )
    _deploy(snap)


def test_bug_11510_legacy_join_token_is_refused_at_deploy():
    """A version saved before the join-orientation migration still carries a
    legacy token; deploying it as-is would serve the pre-migration orientation."""
    snapshot = _base_snapshot(
        joins=[{"id": "j1", "join_type": "many_to_one", "cardinality": None}]
    )
    with pytest.raises(HTTPException) as exc:
        _deploy(snapshot)
    assert exc.value.status_code == 409
    assert "Revert to this version" in exc.value.detail
    assert snapshot["joins"][0]["join_type"] == "many_to_one"


def test_bug_11510_declared_join_orientation_passes_deploy():
    snapshot = _base_snapshot()
    right_table, right_column = str(uuid.uuid4()), str(uuid.uuid4())
    snapshot["tables"].append({"id": right_table, "physical_name": "orders", "table_type": "dim_detail"})
    snapshot["columns"].append({"id": right_column, "model_table_id": right_table, "column_name": "amount"})
    snapshot["joins"] = [{
        "id": str(uuid.uuid4()), "join_type": "left", "cardinality": "many_to_one",
        "left_table_id": snapshot["tables"][0]["id"], "right_table_id": right_table,
        "left_column_id": snapshot["columns"][0]["id"], "right_column_id": right_column,
    }]
    _deploy(snapshot)


@pytest.mark.parametrize(
    "join",
    [
        {"id": "j1", "join_type": 123, "cardinality": None},
        {"id": "j1", "join_type": "left", "cardinality": 7},
    ],
)
def test_bug_11620_malformed_join_declaration_is_refused_at_deploy(join):
    """A join the non-strict normaliser leaves unchanged must still be refused:
    deployed as-is it later fails join rendering."""
    with pytest.raises(HTTPException) as exc:
        _deploy(_base_snapshot(joins=[join]))
    assert exc.value.status_code == 409
    assert "malformed join declaration" in exc.value.detail


@pytest.mark.parametrize(
    "defect", ["dimension backing", "conflicting sources", "calculated", "composite"],
)
def test_import_and_publish_refuse_the_same_invalid_definition(defect):
    snapshot = _measure_snapshot()
    measure = snapshot["measures"][0]
    if defect == "dimension backing":
        snapshot["tables"][0]["table_type"] = "dim_detail"
        message = "events.*not a fact table"
    elif defect == "conflicting sources":
        measure.update(
            cross_model_source_model_id=str(uuid.uuid4()),
            cross_model_source_measure_id=str(uuid.uuid4()),
        )
        message = "cross-model measure cannot also have a local source"
    else:
        measure["measure_type"] = defect
        message = (
            "Composite measures take only composite_program: no source column"
            if defect == "composite" else "Calculated measures cannot have a source column"
        )

    with pytest.raises(SnapshotSchemaError, match=message):
        validate_snapshot_values(snapshot)
    with pytest.raises(HTTPException, match=message) as refused:
        _deploy(snapshot)
    assert refused.value.status_code == 409

    if defect == "dimension backing":
        snapshot["tables"][0]["table_type"] = "fact"
    else:
        measure.pop("source_column_id")
    if defect == "calculated":
        measure.update(expression="1", calc_agg_mode="expression_as_written")
    elif defect == "composite":
        measure["semantic_program_id"] = str(uuid.uuid4())
    validate_snapshot_values(snapshot)
    _deploy(snapshot)


@pytest.mark.parametrize("name", [" revenue ", "", 'bad"name', None, "x" * 256])
def test_noncanonical_measure_names_are_refused_without_rewriting(name):
    snapshot = _measure_snapshot()
    snapshot["measures"][0]["name"] = name
    original = copy.deepcopy(snapshot)
    with pytest.raises(SnapshotSchemaError) as imported:
        validate_snapshot_values(snapshot)
    with pytest.raises(HTTPException) as deployed:
        _deploy(snapshot)
    assert deployed.value.status_code == 409
    for error in (str(imported.value), deployed.value.detail):
        assert "measures[0]" in error and ".name:" in error
    assert snapshot == original


@pytest.mark.parametrize("backing", ["column", "attribute", "cross-model", "missing"])
def test_snapshot_requires_a_measure_backing(backing):
    snapshot = _measure_snapshot()
    measure = snapshot["measures"][0]
    if backing != "column":
        measure.pop("source_column_id")
    if backing == "attribute":
        measure["user_defined_attribute_id"] = str(uuid.uuid4())
        snapshot["user_defined_attributes"] = [{
            "id": measure["user_defined_attribute_id"], "table_id": snapshot["tables"][0]["id"],
            "name": "adjusted", "expression": "amount * 2", "output_data_type": "numeric", "validated": True,
        }]
    elif backing == "cross-model":
        measure.update(cross_model_source_model_id=str(uuid.uuid4()),
                       cross_model_source_measure_id=str(uuid.uuid4()), is_additive=False)
    elif backing == "missing":
        with pytest.raises(SnapshotSchemaError, match="revenue.*no source mapping"):
            validate_snapshot_values(snapshot)
        with pytest.raises(HTTPException, match="revenue.*no source mapping") as refused:
            _deploy(snapshot)
        assert refused.value.status_code == 409
        return
    validate_snapshot_values(snapshot)
    _deploy(snapshot)


@pytest.mark.parametrize("operand", ["column", "composite", "cross-model"])
def test_snapshot_calculation_requires_supported_operands(operand):
    snapshot = _measure_snapshot()
    revenue = snapshot["measures"][0]
    if operand != "column":
        revenue.pop("source_column_id")
        if operand == "composite":
            revenue.update(measure_type="composite", semantic_program_id=str(uuid.uuid4()))
        else:
            revenue.update(cross_model_source_model_id=str(uuid.uuid4()),
                           cross_model_source_measure_id=str(uuid.uuid4()), is_additive=False)
    snapshot["measures"].insert(0, {
        "id": str(uuid.uuid4()), "name": "double", "measure_type": "calculated",
        "expression": 'measure("revenue") * 2', "calc_agg_mode": "expression_as_written",
    })
    if operand == "column":
        validate_snapshot_values(snapshot)
        _deploy(snapshot)
        return
    message = r"double\)\.expression: .*composite or cross-model.*revenue"
    with pytest.raises(SnapshotSchemaError, match=message):
        validate_snapshot_values(snapshot)
    with pytest.raises(HTTPException, match=message) as refused:
        _deploy(snapshot)
    assert refused.value.status_code == 409


@pytest.mark.parametrize(
    ("measure_fields", "message"),
    [
        ({"measure_type": "calculated"}, "require a non-empty expression"),
        ({"measure_type": "calculated", "expression": "  "}, "require a non-empty expression"),
        ({"measure_type": "composite", "semantic_program_id": None}, "require a semantic_program_id"),
    ],
)
def test_snapshot_admission_requires_a_derived_measure_definition(measure_fields, message):
    snapshot = _measure_snapshot()
    snapshot["measures"][0].pop("source_column_id")
    snapshot["measures"][0].update(measure_fields)
    with pytest.raises(SnapshotSchemaError, match=message):
        validate_snapshot_values(snapshot)
    with pytest.raises(HTTPException, match=message) as refused:
        _deploy(snapshot)
    assert refused.value.status_code == 409


@pytest.mark.parametrize(
    ("program", "field"),
    [
        ({"kind": [], "output": {"shape": "scalar"}}, "kind"),
        ({"kind": "composite_measure", "output": {"shape": {}}}, "output.shape"),
    ],
)
def test_invalid_program_field_has_a_controlled_import_and_deploy_error(program, field):
    snapshot = _base_snapshot(semantic_programs=[{"id": str(uuid.uuid4()), "semantic_program": program}])
    path = f"semantic_programs[0].semantic_program.{field}"
    with pytest.raises(SnapshotSchemaError) as imported:
        validate_snapshot_values(snapshot)
    assert path in str(imported.value)
    with pytest.raises(HTTPException) as deployed:
        _deploy(snapshot)
    assert deployed.value.status_code == 409
    assert path in deployed.value.detail


@pytest.mark.asyncio
async def test_deploy_judges_the_definitions_not_only_their_stored_flags(client):
    """A version whose stored flags say valid is still refused when it is not.

    Guards Bug-14527: the measure was saved valid, then its source column was
    removed from the source; deploy read only the stored flag and published it.
    """
    snapshot = _measure_snapshot()
    snapshot["model"] = {"id": str(TEST_MODEL_ID)}
    snapshot["fact_groups"][0]["model_id"] = str(TEST_MODEL_ID)
    column = snapshot["columns"][0]
    snapshot["measures"][0].update(default_agg="sum", is_invalid=False)
    removed = types.SimpleNamespace(id=uuid.UUID(column["id"]), data_type="numeric", drift_removed=True)
    model = make_model()
    model.deploy_epoch = 5
    version = types.SimpleNamespace(
        id=uuid.uuid4(), model_id=TEST_MODEL_ID, version_number=5, summary=None,
        snapshot_json=snapshot, created_at=NOW, created_by="user@example.com",
    )
    db = make_mock_db()
    db.get = get_by_class({Model: model, ModelVersion: version})
    other = MagicMock()
    other.scalar_one_or_none.return_value = None
    other.scalars.return_value.all.return_value = []
    other.first.return_value = None
    db.execute = AsyncMock(side_effect=routed_execute(
        selected_rows={ModelColumn: [removed]}, fallback=AsyncMock(return_value=other),
    ))

    with patch("src.api.versions.get_tenant_db", bound_model_session(db)):
        response = await client.post(
            f"/api/v1/projects/{TEST_PROJECT_ID}/models/{TEST_MODEL_ID}/deploy",
            json={"version_id": str(version.id)},
        )

    assert response.status_code == 409, response.text
    assert "measure 'revenue' (Source column 'amount' was removed.)" in response.json()["detail"]
    assert model.deployed_version_id is None
    assert model.deploy_epoch == 5
    db.add.assert_not_called()
    db.flush.assert_not_awaited()
    db.commit.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("removed", "draft_expression", "draft_error", "drift_during_replay", "refusal"),
    [
        (True, "events.adjustment * 2", None, False, "Source column 'adjustment' no longer exists."),
        (True, "amount * 2", None, False, "Source column 'adjustment' no longer exists."),
        (False, "events.adjustment * 2", "Source rejected the calculation.", False, "Source rejected the calculation."),
        (False, "amount * 2", "Draft calculation failed.", False, None),
        (False, "events.adjustment * 2", None, True, "Source column 'adjustment' no longer exists."),
    ],
    ids=["removed-column", "draft-repaired", "live-validation-error", "valid-saved-definition", "drift-during-replay"],
)
async def test_deploy_checks_independent_calculated_attributes_in_the_saved_definition(
    client, removed, draft_expression, draft_error, drift_during_replay, refusal,
):
    """Guard Bug-14527 and Bug-18003 with an attribute no field depends on."""
    snapshot = _measure_snapshot()
    table = snapshot["tables"][0]
    snapshot["model"] = {"id": str(TEST_MODEL_ID)}
    snapshot["fact_groups"][0]["model_id"] = str(TEST_MODEL_ID)
    amount = snapshot["columns"][0]
    adjustment = {**amount, "id": str(uuid.uuid4()), "column_name": "adjustment"}
    region = {**amount, "id": str(uuid.uuid4()), "column_name": "region", "data_type": "text"}
    snapshot["columns"].extend([adjustment, region])
    snapshot["measures"][0].update(default_agg="sum", is_invalid=False)
    snapshot["dimensions"][0].update(source_column_id=region["id"], is_invalid=False)
    attribute = {
        "id": str(uuid.uuid4()), "model_id": str(TEST_MODEL_ID), "table_id": table["id"],
        "name": "Adjusted amount", "expression": "events.adjustment * 2", "output_data_type": "numeric",
        "validated": True, "validation_error": None,
    }
    snapshot["user_defined_attributes"] = [attribute]
    current_columns = [
        ModelColumn(
            id=uuid.UUID(column["id"]), model_table_id=uuid.UUID(table["id"]),
            column_name=column["column_name"], data_type=column["data_type"],
            drift_removed=removed and column is adjustment,
        )
        for column in snapshot["columns"]
    ]
    draft_attribute = UserDefinedAttribute(
        id=uuid.UUID(attribute["id"]), model_id=TEST_MODEL_ID, table_id=uuid.UUID(table["id"]),
        name=attribute["name"], expression=draft_expression, output_data_type=attribute["output_data_type"],
        validated=True, validation_error=draft_error,
    )

    model = make_model()
    previous = types.SimpleNamespace(id=uuid.uuid4(), model_id=TEST_MODEL_ID, snapshot_json=snapshot)
    model.deployed_version_id = model.last_published_version_id = previous.id
    model.deploy_epoch = 5
    version = types.SimpleNamespace(
        id=uuid.uuid4(), model_id=TEST_MODEL_ID, version_number=6, summary=None,
        snapshot_json=snapshot, created_at=NOW, created_by="user@example.com",
    )
    db = make_mock_db()

    async def get_row(owner, key, **_kwargs):
        if owner is Model:
            return model
        if owner is ModelVersion:
            return {previous.id: previous, version.id: version}.get(key)
        return None

    async def scalar_rows(statement):
        return (await db.execute(statement)).scalars()

    db.get = AsyncMock(side_effect=get_row)
    db.execute = AsyncMock(side_effect=routed_execute(
        selected_rows={ModelColumn: current_columns, UserDefinedAttribute: [draft_attribute]},
        fallback=db.execute,
    ))
    db.scalars = AsyncMock(side_effect=scalar_rows)

    async def replay_with_drift(*_args, **_kwargs):
        current_adjustment = next(column for column in current_columns if column.column_name == "adjustment")
        current_adjustment.drift_removed = True
        return types.SimpleNamespace()

    replay = (
        patch.multiple("src.api.versions",
                       prepare_measure_rename=AsyncMock(return_value=types.SimpleNamespace(
                           before=types.SimpleNamespace(queries=["dependent"]))),
                       probe_measure_rename=replay_with_drift)
        if drift_during_replay else nullcontext()
    )
    with patch("src.api.versions.get_tenant_db", bound_model_session(db)), replay:
        response = await client.post(
            f"/api/v1/projects/{TEST_PROJECT_ID}/models/{TEST_MODEL_ID}/deploy",
            json={"version_id": str(version.id)},
        )

    assert attribute["validated"] is True and attribute["validation_error"] is None
    if refusal is not None:
        assert response.status_code == 409, response.text
        assert f"attribute 'Adjusted amount' is invalid: {refusal}" in response.json()["detail"]
        assert model.deployed_version_id == model.last_published_version_id == previous.id
        assert model.deploy_epoch == 5
        db.add.assert_not_called()
        db.flush.assert_not_awaited()
        db.commit.assert_not_awaited()
    else:
        assert response.status_code == 200, response.text
        assert model.deployed_version_id == model.last_published_version_id == version.id
        assert model.deploy_epoch == 6


def test_deploy_refuses_a_version_written_by_a_newer_release():
    """Bug-14207."""
    from shared.model_snapshot.serialiser import SNAPSHOT_SCHEMA_VERSION

    with pytest.raises(HTTPException, match="upgrade Tessallite first") as refusal:
        _deploy(_base_snapshot(schema_version=SNAPSHOT_SCHEMA_VERSION + 1))
    assert refusal.value.status_code == 409


def test_deploy_refuses_a_stored_definition_with_a_value_live_import_refuses():
    """Bug-13741."""
    snapshot = _base_snapshot(data_sources=[{"id": str(uuid.uuid4()), "source_type": ["invalid"]}])
    with pytest.raises(HTTPException, match=r"data_sources\[0\]\.source_type") as refusal:
        _deploy(snapshot)
    assert refusal.value.status_code == 409
