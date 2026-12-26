"""T20-DEEP-AUDIT F10: the agent's field semantics (definitions, aggregation, types,
hierarchies) are the deployed version's, never the unsaved draft's."""
from __future__ import annotations

import copy
import types
import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.prompt import assembler as A
from src.prompt.deployed_catalogue import CatalogueSnapshotInvalidError
from shared.semantic.period_key_encoding import ENCODINGS
from src.planning.contracts import ShapeLimits
from src.planning.enums import AxisRole
from src.planning.matcher import contract_for_presentation, load_shape_registry
from src.planning.presentation import plan_presentation
from src.planning.roles import infer_field_roles
from src.planning.shape import normalize_result_shape


def _id(label: str) -> str:
    """A snapshot id: the label's deterministic UUID (ids are typed by their UUID column)."""
    return str(uuid.uuid5(uuid.NAMESPACE_OID, label))


SNAPSHOT = {
    "columns": [{"id": _id("c1"), "column_name": "region_code", "data_type": "text"}],
    "user_defined_attributes": [],
    "dimensions": [
        {"name": "region", "is_time_dim": False, "time_grain": None, "description": "Deployed region",
         "source_column_id": _id("c1"), "user_defined_attribute_id": None, "calc_expression": None},
        {"name": "broken", "is_invalid": True},
    ],
    "hierarchies": [{"name": "Geo", "dimension_kind": "standard", "levels": [
        {"ordinal": 2, "name": "City", "time_unit": None, "key_attribute_source": "physical_column", "key_attribute_id": _id("c2")},
        {"ordinal": 1, "name": "Region", "time_unit": None, "key_attribute_source": "physical_column", "key_attribute_id": _id("c1")},
    ]}],
    "measures": [{"id": _id("m1"), "name": "price", "measure_type": "standard", "default_agg": "avg",
                  "expression": None, "data_type": "numeric", "description": "Deployed price"}],
}


@pytest.mark.asyncio
async def test_semantics_are_read_from_the_deployed_snapshot():
    model = types.SimpleNamespace(id=uuid.uuid4(), deployed_version_id=uuid.uuid4())
    with patch("shared.deploy_resolver_core.load_deployed_snapshot", AsyncMock(return_value=SNAPSHOT)):
        # Lane 14.3 also returns the exact snapshot for operational context.
        dims, levels, measures, served = await A._deployed_semantics(AsyncMock(), model)
    assert served is SNAPSHOT
    assert [d[0] for d in dims] == ["region"] and dims[0][3] == "Deployed region" and dims[0][7] == "region_code"
    assert [lvl[3] for lvl in levels] == ["Region", "City"]
    assert [(m.name, m.default_agg, m.description) for m in measures] == [("price", "avg", "Deployed price")]


@pytest.mark.asyncio
async def test_an_unreadable_snapshot_leaves_the_model_out():
    model = types.SimpleNamespace(id=uuid.uuid4(), deployed_version_id=uuid.uuid4())
    with patch("shared.deploy_resolver_core.load_deployed_snapshot",
               AsyncMock(side_effect=CatalogueSnapshotInvalidError("bad"))):
        assert await A._deployed_semantics(AsyncMock(), model) is None


def _period_snapshot(encoding="year_month_integer", data_type="integer"):
    # The published standalone dimension and its hierarchy key are independent
    # declarations, as on modely's deployed business_year_month (Bug-11121).
    return {
        "columns": [{"id": _id("c1"), "column_name": "group_code", "data_type": "text"}],
        "user_defined_attributes": [
            {"id": _id("u1"), "output_data_type": "integer"},
            {"id": _id("u2"), "output_data_type": data_type},
        ],
        "dimensions": [
            {"name": "annual", "user_defined_attribute_id": _id("u1"), "is_time_dim": True, "time_grain": "year"},
            {"name": "bucket", "user_defined_attribute_id": _id("u2"), "is_time_dim": False},
            {"name": "alias", "user_defined_attribute_id": _id("u2"), "is_time_dim": False},
            {"name": "group", "source_column_id": _id("c1"), "is_time_dim": False},
        ],
        "hierarchies": [{"name": "Calendar", "dimension_kind": "time", "levels": [
            {"ordinal": 0, "name": "Year", "time_unit": "year", "key_encoding": "year_integer",
             "key_attribute_source": "user_defined_attribute", "key_attribute_id": _id("u1")},
            {"ordinal": 1, "name": "Period", "time_unit": ENCODINGS.get(encoding, ENCODINGS["month_integer"]).unit,
             "key_encoding": encoding, "key_attribute_source": "user_defined_attribute", "key_attribute_id": _id("u2")},
        ]}],
        "measures": [{"id": _id("m1"), "name": "amount", "measure_type": "standard", "default_agg": "sum"}],
    }


async def _load_profile(snapshot):
    model_id, project_id = uuid.uuid4(), uuid.uuid4()
    model = types.SimpleNamespace(
        id=model_id, deployed_version_id=uuid.uuid4(), slug="sales", display_name="Sales", glossary_max_distinct=20,
    )
    model_result, context_result, empty = MagicMock(), MagicMock(), MagicMock()
    model_result.scalars.return_value.all.return_value = [model]
    context_result.scalars.return_value.all.return_value = [types.SimpleNamespace(model_id=model_id, derived_at="ready")]
    empty.all.return_value = []
    db = AsyncMock()
    db.execute.side_effect = [model_result, context_result, empty, empty]
    with patch("shared.deploy_resolver_core.load_deployed_snapshot", AsyncMock(return_value=snapshot)), \
         patch.object(A, "_load_dimension_value_hints", AsyncMock(return_value={})), \
         patch.object(A, "pin_catalogue_to_deployed", AsyncMock(return_value=[])):
        profile, = await A._load_model_profiles(db, project_id, [model_id])
    return profile


def _roles(profile, dimensions, rows):
    return infer_field_roles(
        selected_measures=["amount"], selected_dimensions=dimensions, dimension_refs=[],
        result_columns=dimensions + ["amount"], result_rows=rows, model_profiles=profile,
        measure_metadata=profile.measure_metadata,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("encoding,spec", list(ENCODINGS.items()))
async def test_profile_transports_declared_period_semantics_to_all_published_aliases(encoding, spec):
    snapshot = _period_snapshot(encoding, spec.value_type)
    original = copy.deepcopy(snapshot)
    profile = await _load_profile(snapshot)
    for name in ["bucket", "alias"]:
        assert profile.dimensions[name] == {
            "kind": "time", "is_time_dim": True, "time_grain": spec.unit,
            "data_type": spec.value_type, "key_encoding": encoding,
        }
        role = next(role for role in _roles(profile, [name], [{name: "arbitrary", "amount": 17}]) if role.name == name)
        assert role.role == AxisRole.TEMPORAL
        assert ("month_part" in role.notes) == spec.cyclic
        assert ("declared_full_period_key" in role.notes) == (not spec.cyclic and spec.unit != "year")
    assert set(profile.dimension_names) == {"annual", "bucket", "alias", "group"}
    assert snapshot == original


@pytest.mark.asyncio
@pytest.mark.parametrize("by_category", [False, True])
@pytest.mark.parametrize("partial_year_declaration", [False, True])
async def test_deployed_profile_offers_faithful_monthly_charts_and_preserves_canonical_rows(by_category, partial_year_declaration):
    snapshot = _period_snapshot()
    if partial_year_declaration:
        # The deployed quarter hierarchy also declares this Year key, with
        # no encoding; business_date Year Month declares year_integer. Both
        # describe the same unit and attribute (Bug-11121 live follow-up).
        year_level = copy.deepcopy(snapshot["hierarchies"][0]["levels"][0])
        year_level["key_encoding"] = None
        snapshot["hierarchies"].append({
            "name": "Quarter calendar", "dimension_kind": "time", "levels": [year_level],
        })
    original_snapshot = copy.deepcopy(snapshot)
    profile = await _load_profile(snapshot)
    assert profile.dimensions["annual"]["is_time_dim"] is True
    assert profile.dimensions["annual"]["time_grain"] == "year"
    assert profile.dimensions["annual"]["key_encoding"] == "year_integer"
    assert not profile.dimensions["annual"].get("time_metadata_conflict")
    assert snapshot == original_snapshot
    dimensions = ["annual", "bucket"] + (["group"] if by_category else [])
    profile = A._narrow_profile(profile, {"amount"}, set(dimensions))
    # Thirteen returned months, or the same periods for five account types.
    periods = [(2025, 202500 + month) for month in range(9, 13)] + [(2026, 202600 + month) for month in range(1, 10)]
    rows = [
        {"annual": year, "bucket": key, "amount": value, **({"group": group} if by_category else {})}
        for value, (year, key) in enumerate(periods, start=11)
        for group in (["A", "B", "C", "D", "E"] if by_category else [None])
    ]
    original = copy.deepcopy(rows)
    roles = _roles(profile, dimensions, rows)
    columns = dimensions + ["amount"]
    registry, limits = load_shape_registry(), ShapeLimits()
    plan = plan_presentation(rows=rows, columns=columns, roles=roles, registry=registry,
                             limits=limits, chart_setting="auto")
    chart = "multi_line" if by_category else "line"
    offered = next(item for item in plan.offered if chart in item.presentations)
    entry = next(entry for entry in registry if entry.id == offered.shape_id)
    result = normalize_result_shape(columns, rows, roles,
        contract_for_presentation(entry, roles, chart, limits), limits, locked_presentation=chart)
    assert result.chart_type == chart
    assert result.contract.renderer_binding["x"] == "bucket"
    if by_category:
        assert result.contract.renderer_binding["series"] == "group"
        assert {row[columns.index("group")] for row in result.rows} == {"A", "B", "C", "D", "E"}
    assert result.columns == columns
    assert result.rows == [[row[column] for column in columns] for row in original]
    assert rows == original
    assert profile.dimension_names == sorted(dimensions)
    assert "alias" not in profile.dimensions


@pytest.mark.asyncio
@pytest.mark.parametrize("control", ["category", "unknown_encoding", "wrong_unit", "wrong_type", "conflicting_encodings", "conflicting_units", "conflicting_grains"])
async def test_profile_keeps_categories_and_conflicting_period_declarations_conservative(control):
    snapshot = _period_snapshot()
    hierarchy = snapshot["hierarchies"][0]
    level = hierarchy["levels"][1]
    if control == "category":
        hierarchy["dimension_kind"] = "entity"
        # A suggestive name and formula never substitute for a time declaration.
        snapshot["user_defined_attributes"][1]["expression"] = "EXTRACT(YEAR FROM d) * 100 + EXTRACT(MONTH FROM d)"
    elif control == "unknown_encoding":
        level["key_encoding"] = "unknown"
    elif control == "wrong_unit":
        level["time_unit"] = "year"
    elif control == "wrong_type":
        snapshot["user_defined_attributes"][1]["output_data_type"] = "text"
    elif control == "conflicting_encodings":
        other = copy.deepcopy(hierarchy)
        other["name"] = "Other calendar"
        other["levels"][1]["key_encoding"] = "month_integer"
        snapshot["hierarchies"].append(other)
    elif control == "conflicting_units":
        other = copy.deepcopy(hierarchy)
        other["name"] = "Other calendar"
        other["levels"][1].update(time_unit="year", key_encoding=None)
        snapshot["hierarchies"].append(other)
    else:
        snapshot["dimensions"][1].update(is_time_dim=True, time_grain="year")
    profile = await _load_profile(snapshot)
    for name in ["bucket", "alias"]:
        role = next(role for role in _roles(profile, [name], [{name: 202601, "amount": 19}]) if role.name == name)
        assert role.role == AxisRole.CATEGORY
        assert "declared_full_period_key" not in role.notes


@pytest.mark.asyncio
async def test_a_hierarchy_month_without_encoding_remains_a_cyclic_part():
    snapshot = _period_snapshot()
    snapshot["hierarchies"][0]["levels"][1].pop("key_encoding")
    profile = await _load_profile(snapshot)
    role = next(role for role in _roles(profile, ["bucket"], [{"bucket": 1, "amount": 19}]) if role.name == "bucket")
    assert role.role == AxisRole.TEMPORAL
    assert "month_part" in role.notes
    assert "declared_full_period_key" not in role.notes


@pytest.mark.asyncio
async def test_chat_aliases_follow_the_published_profile():
    snapshot = _period_snapshot()
    snapshot["model_alias_map"] = {"alias_map": {"sales": "amount", "draft": "other"}}
    profile = await _load_profile(snapshot)
    blocks = await A.retrieve_alias_maps({profile.id: profile.alias_pairs})
    assert [b.pairs for b in A._visible_alias_maps(blocks, [profile])] == [{"sales": "amount"}]
    snapshot.pop("model_alias_map")
    assert not (await _load_profile(snapshot)).alias_pairs
