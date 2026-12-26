from __future__ import annotations

from copy import deepcopy
from uuid import uuid4

import pytest

from shared.model_snapshot.importer import _collect_pks, prepare_snapshot_for_import
from shared.model_snapshot.project_rehydrator import (
    ProjectImportError,
    _convert_legacy_composite_pins,
    _prepare_cross_model_recipes_for_import,
    _validate_semantic_program_sections,
)
from shared.model_snapshot.rehydrator import version_snapshot_problem
from shared.model_snapshot.serialiser import SNAPSHOT_SCHEMA_VERSION


def _semantic_bundle():
    model_a = str(uuid4())
    model_b = str(uuid4())
    group_a = str(uuid4())
    group_b = str(uuid4())
    measure_a = str(uuid4())
    measure_b = str(uuid4())
    conformed = str(uuid4())
    binding_a = str(uuid4())
    binding_b = str(uuid4())
    table_a = str(uuid4())
    table_b = str(uuid4())
    column_a = str(uuid4())
    column_b = str(uuid4())
    key_a = str(uuid4())
    key_b = str(uuid4())
    dimension_a = str(uuid4())
    dimension_b = str(uuid4())
    operand_a = str(uuid4())
    operand_b = str(uuid4())
    recipe_id = str(uuid4())
    models = [
        {
            "model": {"id": model_a, "slug": "sales"},
            "tables": [{
                "id": table_a,
                "model_id": model_a,
                "source_id": str(uuid4()),
                "physical_name": "sales",
                "table_type": "fact",
            }],
            "columns": [
                {"id": column_a, "model_table_id": table_a},
                {"id": key_a, "model_table_id": table_a, "column_name": "region_id", "data_type": "integer"},
            ],
            "dimensions": [{"id": dimension_a, "name": "Region", "source_column_id": key_a}],
            "fact_groups": [{
                "id": group_a,
                "table_bindings": [{"id": str(uuid4()), "model_table_id": table_a}],
            }],
            "measures": [{
                "id": measure_a,
                "name": "Revenue",
                "source_column_id": column_a,
            }],
            "conformed_dimensions": [{
                "id": conformed,
                "name": "Region",
                "bindings": [{
                    "id": binding_a,
                    "dimension_id": dimension_a,
                    "model_id": model_a,
                    "fact_group_id": group_a,
                    "conformed_dimension_id": conformed,
                }],
            }],
        },
        {
            "model": {"id": model_b, "slug": "units"},
            "tables": [{
                "id": table_b,
                "model_id": model_b,
                "source_id": str(uuid4()),
                "physical_name": "units",
                "table_type": "fact",
            }],
            "columns": [
                {"id": column_b, "model_table_id": table_b},
                {"id": key_b, "model_table_id": table_b, "column_name": "region_id", "data_type": "integer"},
            ],
            "dimensions": [{"id": dimension_b, "name": "Region", "source_column_id": key_b}],
            "fact_groups": [{
                "id": group_b,
                "table_bindings": [{"id": str(uuid4()), "model_table_id": table_b}],
            }],
            "measures": [{
                "id": measure_b,
                "name": "Units",
                "source_column_id": column_b,
            }],
            "conformed_dimensions": [{
                "id": conformed,
                "name": "Region",
                "bindings": [{
                    "id": binding_b,
                    "dimension_id": dimension_b,
                    "model_id": model_b,
                    "fact_group_id": group_b,
                    "conformed_dimension_id": conformed,
                }],
            }],
        },
    ]
    program = {
        "kind": "table_program",
        "operands": [
            {
                "id": operand_a,
                "name": "sales",
                "model_id": model_a,
                "fact_group_id": group_a,
                "measure_ids": [measure_a],
                "dimension_bindings": [{
                    "conformed_dimension_id": conformed,
                    "binding_id": binding_a,
                    "grain_rank": 0,
                }],
            },
            {
                "id": operand_b,
                "name": "units",
                "model_id": model_b,
                "fact_group_id": group_b,
                "measure_ids": [measure_b],
                "dimension_bindings": [{
                    "conformed_dimension_id": conformed,
                    "binding_id": binding_b,
                    "grain_rank": 0,
                }],
            },
        ],
        "combine": {
            "op": "add",
            "args": [
                {"ref": {"operand_id": operand_a, "measure_id": measure_a}},
                {"ref": {"operand_id": operand_b, "measure_id": measure_b}},
            ],
        },
        "output": {
            "shape": "row_aligned",
            "columns": [{"name": "value", "data_type": "numeric", "source": None}],
            "alignment": [{"conformed_dimension_id": conformed, "grain_rank": 0}],
        },
    }
    return {
        "models": models,
        "cross_model_recipes": [{
            "id": recipe_id,
            "name": "Revenue plus units",
            "steps": [],
            "combine": None,
            "semantic_program": program,
        }],
    }, (model_a, model_b, group_a, group_b, measure_a, measure_b, conformed, binding_a, binding_b, recipe_id)


def test_project_import_rekeys_every_shared_calculation_reference():
    bundle, source_ids = _semantic_bundle()
    original = deepcopy(bundle)
    model_ids = {
        source_ids[0]: str(uuid4()),
        source_ids[1]: str(uuid4()),
    }
    shared_map = {}
    for model_snapshot in bundle["models"]:
        _collect_pks(model_snapshot, shared_map)
    shared_map.update(model_ids)
    shared_map[source_ids[-1]] = str(uuid4())

    rewritten = _prepare_cross_model_recipes_for_import(
        bundle,
        model_ids,
        shared_map,
    )
    program = rewritten[0]["semantic_program"]
    assert rewritten[0]["id"] != source_ids[-1]
    assert {operand["model_id"] for operand in program["operands"]} == {
        model_ids[source_ids[0]],
        model_ids[source_ids[1]],
    }
    assert bundle == original


def test_project_import_rejects_pinned_declaration_without_recipe_section():
    bundle, source_ids = _semantic_bundle()
    bundle["models"][0]["semantic_programs"] = [{"id": source_ids[-1]}]

    with pytest.raises(ProjectImportError, match="does not include the cross_model_recipes section"):
        _validate_semantic_program_sections(bundle, set())


def test_project_import_rejects_pinned_declaration_missing_editable_recipe():
    bundle, source_ids = _semantic_bundle()
    bundle["models"][0]["semantic_programs"] = [{"id": source_ids[-1]}]
    bundle["cross_model_recipes"][0].pop("semantic_program")

    with pytest.raises(ProjectImportError, match="missing from cross_model_recipes"):
        _validate_semantic_program_sections(bundle, {"cross_model_recipes"})


def test_standalone_model_import_refuses_remote_semantic_operand():
    bundle, source_ids = _semantic_bundle()
    snapshot = {
        "model": {"id": source_ids[0]},
        "semantic_programs": [{
            "id": source_ids[-1],
            "name": "Revenue plus units",
            "semantic_program": bundle["cross_model_recipes"][0]["semantic_program"],
        }],
    }

    with pytest.raises(ValueError, match="project bundle"):
        prepare_snapshot_for_import(snapshot, new_model_id=uuid4())


def test_old_project_export_conversion_keeps_only_proven_home_pin():
    bundle, ids = _semantic_bundle()
    recipe_id = ids[-1]
    home_measure_id = str(uuid4())
    bundle["models"].append({
        "model": {"id": str(uuid4()), "slug": "home"},
        "measures": [{
            "id": home_measure_id, "name": "Payback", "measure_type": "composite",
            "semantic_program_id": recipe_id,
        }],
        "semantic_programs": [{
            "id": recipe_id,
            "semantic_program": bundle["cross_model_recipes"][0]["semantic_program"],
        }],
    })
    bundle["models"][0]["semantic_programs"] = deepcopy(
        bundle["models"][2]["semantic_programs"]
    )
    bundle["models"][1]["semantic_programs"] = deepcopy(
        bundle["models"][2]["semantic_programs"]
    )
    for model in bundle["models"]:
        # An exported version carries its schema version and the sources its
        # tables read; only such history is admitted, and so converted.
        history = {key: deepcopy(value) for key, value in model.items()}
        history["schema_version"] = SNAPSHOT_SCHEMA_VERSION
        history["data_sources"] = [
            {"id": table["source_id"], "model_id": table["model_id"],
             "source_type": "postgresql", "display_name": "Source",
             "project_connection_id": str(uuid4())}
            for table in history.get("tables") or []
        ]
        history["data_targets"] = []
        assert version_snapshot_problem(history) is None
        model["model_versions"] = [{"version_number": 1, "snapshot_json": history}]
    original = deepcopy(bundle)

    converted = _convert_legacy_composite_pins(bundle)

    assert converted["models"][0]["semantic_programs"] == []
    assert converted["models"][1]["semantic_programs"] == []
    assert converted["models"][2]["semantic_programs"][0]["id"] == recipe_id
    assert converted["models"][2]["semantic_programs"][0]["home_measure_id"] == home_measure_id
    for model in converted["models"]:
        historical = model["model_versions"][0]["snapshot_json"]["semantic_programs"]
        assert historical == model["semantic_programs"]
    assert bundle == original


def test_old_project_export_conversion_refuses_unproven_home_link():
    bundle, ids = _semantic_bundle()
    bundle["models"][0]["measures"].append({
        "id": str(uuid4()), "name": "Payback", "measure_type": "composite",
        "semantic_program_id": ids[-1],
    })
    with pytest.raises(ProjectImportError, match="no pinned definition"):
        _convert_legacy_composite_pins(bundle)


def test_project_recipe_preflight_refuses_an_unexecutable_operator():
    bundle, _ = _semantic_bundle()
    program = bundle["cross_model_recipes"][0]["semantic_program"]
    program["combine"] = {"op": "pow", "args": [{"const": 2}, {"const": 3}]}
    remap = {model["model"]["id"]: str(uuid4()) for model in bundle["models"]}
    with pytest.raises(ProjectImportError, match="operator 'pow' is unsupported"):
        _prepare_cross_model_recipes_for_import(bundle, remap)


def test_import_and_publish_require_local_operand_binding_scope():
    from shared.model_snapshot.preflight import snapshot_measure_problems

    bundle, _ = _semantic_bundle()
    snapshot = bundle["models"][0]
    snapshot["semantic_programs"] = bundle["cross_model_recipes"]
    identity = snapshot["conformed_dimensions"][0]
    identity["id"] = identity["id"].upper()
    binding = identity["bindings"][0]
    binding["id"] = binding["id"].upper()
    binding["conformed_dimension_id"] = identity["id"]
    assert snapshot_measure_problems(snapshot) == []

    binding["model_id"] = bundle["models"][1]["model"]["id"]
    remap = {model["model"]["id"]: str(uuid4()) for model in bundle["models"]}
    with pytest.raises(ProjectImportError, match="dimension_bindings"):
        _prepare_cross_model_recipes_for_import(bundle, remap)
    assert any("operand 'sales': dimension_bindings" in problem for problem in snapshot_measure_problems(snapshot))


def test_import_and_publish_refuse_a_binding_serving_cannot_resolve():
    """Guards Bug-17014."""
    from shared.model_snapshot.preflight import snapshot_measure_problems

    bundle, _ = _semantic_bundle()
    remap = {model["model"]["id"]: str(uuid4()) for model in bundle["models"]}
    program = bundle["cross_model_recipes"][0]["semantic_program"]
    for binding in [operand["dimension_bindings"][0] for operand in program["operands"]]:
        binding["grain_rank"] = 1
    program["output"]["alignment"][0]["grain_rank"] = 1
    coarse_levels = []
    for snapshot in bundle["models"]:
        table_id = snapshot["tables"][0]["id"]
        key = snapshot["dimensions"][0]["source_column_id"]
        segment = str(uuid4())
        snapshot["columns"].append({
            "id": segment, "model_table_id": table_id, "column_name": "segment_id", "data_type": "integer",
        })
        snapshot["dimensions"].append({"id": str(uuid4()), "name": "Segment", "source_column_id": segment})
        coarse = {"key_attribute_source": "physical_column", "key_attribute_id": segment, "ordinal": 0}
        snapshot["hierarchies"] = [{"id": str(uuid4()), "levels": [
            coarse, {"key_attribute_source": "physical_column", "key_attribute_id": key, "ordinal": 1},
        ]}]
        coarse_levels.append((snapshot["hierarchies"][0]["levels"], coarse))
    home = bundle["models"][0]
    home["semantic_programs"] = bundle["cross_model_recipes"]

    def refusals():
        try:
            _prepare_cross_model_recipes_for_import(bundle, remap)
            imported = None
        except ProjectImportError as exc:
            imported = str(exc)
        published = [problem for problem in snapshot_measure_problems(home) if "dimension_bindings" in problem]
        return imported, published

    assert refusals() == (None, [])

    levels, coarse = coarse_levels[0]
    levels.remove(coarse)
    imported, published = refusals()
    assert "no unique hierarchy roll-up proof" in imported
    assert published and "no unique hierarchy roll-up proof" in published[0]

    levels.append(coarse)
    for binding in [operand["dimension_bindings"][0] for operand in program["operands"]]:
        binding["grain_rank"] = 0
    program["output"]["alignment"][0]["grain_rank"] = 0
    home["dimensions"][0]["source_column_id"] = None
    imported, published = refusals()
    assert "dimension source column id must be a valid stable UUID" in imported
    assert published and "shared dimension binding cannot be used" in published[0]


def _alias_operand_verdicts(bundle):
    """Import, home publication and peer publication verdicts for the sales operand."""
    from shared.model_snapshot.preflight import snapshot_measure_problems
    from shared.semantic.model_validator import snapshot_measure_structure, snapshot_operand_problem

    remap = {model["model"]["id"]: str(uuid4()) for model in bundle["models"]}
    try:
        _prepare_cross_model_recipes_for_import(bundle, remap)
        imported = None
    except ProjectImportError as exc:
        imported = str(exc)
    snapshot = bundle["models"][0]
    published = snapshot_measure_problems(snapshot)
    operand = bundle["cross_model_recipes"][0]["semantic_program"]["operands"][0]
    peer = snapshot_operand_problem(snapshot_measure_structure(snapshot), operand)
    return imported, published, peer


def _as_unlinked_v16(bundle):
    older = deepcopy(bundle)
    snapshot = older["models"][0]
    snapshot["schema_version"] = 16
    for column in snapshot["columns"]:
        column.pop("alias_of_column_id", None)
    return older


def test_imported_operand_needs_a_declared_column_on_an_alias_occurrence():
    """Guards Bug-17086."""
    from shared.model_snapshot.serialiser import SNAPSHOT_SCHEMA_VERSION

    bundle, _ = _semantic_bundle()
    snapshot = bundle["models"][0]
    snapshot["schema_version"] = SNAPSHOT_SCHEMA_VERSION
    snapshot["semantic_programs"] = bundle["cross_model_recipes"]
    fact = snapshot["tables"][0]
    alias_id = str(uuid4())
    snapshot["tables"].append({**fact, "id": alias_id, "alias_of_table_id": fact["id"]})
    snapshot["fact_groups"][0]["table_bindings"][0]["model_table_id"] = alias_id
    canonical_column = snapshot["columns"][0]
    canonical_column.update(column_name="revenue", data_type="numeric")
    alias_column = {**canonical_column, "id": str(uuid4()), "model_table_id": alias_id}
    key_column = snapshot["columns"][1]
    alias_key = {**key_column, "id": str(uuid4()), "model_table_id": alias_id, "alias_of_column_id": key_column["id"]}
    snapshot["columns"].extend([alias_column, alias_key])
    snapshot["dimensions"][0]["source_column_id"] = alias_key["id"]
    missing = "missing from its model/FactGroup"
    imported, published, peer = _alias_operand_verdicts(bundle)
    assert missing in imported and any(missing in problem for problem in published) and missing in peer

    # An older format that never stored column identities is read through its
    # qualified parent table, on every path, without changing the snapshot.
    older = _as_unlinked_v16(bundle)
    unchanged = deepcopy(older)
    assert _alias_operand_verdicts(older) == (None, [], None)
    assert older == unchanged

    duplicate = _as_unlinked_v16(bundle)
    duplicate["models"][0]["columns"].append({**canonical_column, "id": str(uuid4())})
    imported, published, peer = _alias_operand_verdicts(duplicate)
    assert missing in imported and any(missing in problem for problem in published) and missing in peer

    alias_column["alias_of_column_id"] = canonical_column["id"]
    bindings = snapshot["fact_groups"][0]["table_bindings"]
    lookup = {**fact, "id": str(uuid4()), "table_type": "dim_detail", "physical_name": "dates"}
    snapshot["tables"].append(lookup)
    for _ in range(2):
        lookup_alias = {**lookup, "id": str(uuid4()), "alias_of_table_id": lookup["id"]}
        snapshot["tables"].append(lookup_alias)
        bindings.append({"model_table_id": lookup_alias["id"]})
    assert _alias_operand_verdicts(bundle) == (None, [], None)

    second_alias = {**fact, "id": str(uuid4()), "alias_of_table_id": fact["id"]}
    snapshot["tables"].append(second_alias)
    snapshot["columns"].append({
        **alias_column, "id": str(uuid4()), "model_table_id": second_alias["id"],
    })
    bindings.append({"model_table_id": second_alias["id"]})
    for competing in (bundle, _as_unlinked_v16(bundle)):
        imported, published, peer = _alias_operand_verdicts(competing)
        assert missing in imported and any(missing in problem for problem in published) and missing in peer


def test_layered_operand_requires_complete_lineage_in_its_group():
    from shared.semantic.model_validator import snapshot_measure_structure, snapshot_operand_problem

    bundle, _ = _semantic_bundle()
    snapshot = bundle["models"][0]
    amount = snapshot["measures"][0]
    amount["name"] = "Layer"
    source = {**amount, "name": "Amount", "id": str(uuid4())}
    amount.pop("source_column_id")
    amount.update(measure_type="calculated", calc_agg_mode="expression_as_written",
                  expression='measure("Double") + 1')
    child = {**amount, "id": str(uuid4()), "name": "Double", "expression": 'measure("Amount") * 2'}
    snapshot["measures"].extend([child, source])
    operand = bundle["cross_model_recipes"][0]["semantic_program"]["operands"][0]

    def verdict():
        return snapshot_operand_problem(snapshot_measure_structure(snapshot), operand)

    assert verdict() is None
    for dependency in ("Missing", "Layer"):
        child["expression"] = f'measure("Amount") + measure("{dependency}")'
        assert "FactGroup" in verdict()
    child["expression"] = 'measure("Amount") * 2'
    snapshot["fact_groups"][0]["table_bindings"] = []
    assert "FactGroup" in verdict()
