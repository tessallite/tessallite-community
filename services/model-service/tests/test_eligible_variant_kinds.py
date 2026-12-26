"""Which time comparisons a base measure is offered (Bug-11016, Bug-11019).

One rule, ``admissible_variant_kinds`` in ``shared.schemas.measure_formats``:
the measure's aggregation allows the kind, and a kind that refers to a unit
(year to date refers to the year) has a level of that unit in a time
hierarchy built on the measure's Default date dimension. A hierarchy's
calendar type and a level's list of calculations decide nothing. The model
service feeds the rule the units it reads with ``period_units_on_date``.
"""
from __future__ import annotations

import types
import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from shared.tests.scoped_records import scoped_scalar

from shared.db.models import HierarchyDefinition, HierarchyLevel, Measure
from shared.schemas.measure_formats import admissible_variant_kinds
from src.api.measures import _eligible_variant_kinds

pytestmark = pytest.mark.unit

_ALL_UNITS = {"year", "quarter", "month", "week", "day"}


def test_a_kind_needs_a_level_of_the_unit_it_refers_to():
    kinds = admissible_variant_kinds(level_units={"year", "month"})
    assert {"ytd", "prior_year", "mtd", "prior_month", "yoy_growth"} <= set(kinds)
    assert not {"qtd", "prior_quarter", "wtd", "prior_week"} & set(kinds)


def test_the_neighbour_kinds_need_only_the_date():
    assert admissible_variant_kinds(level_units=set()) == ["lag", "trailing_n", "moving_avg_n"]


def test_calendar_type_and_level_calculation_lists_decide_nothing():
    """Arguments of the removed rule are accepted and ignored."""
    assert admissible_variant_kinds(
        level_units=_ALL_UNITS, level_calcs=[], has_calendar_rules=False,
    ) == admissible_variant_kinds(level_units=_ALL_UNITS)


@pytest.mark.parametrize("aggregation, refused", [
    ("sum", set()), ("count", set()),
    ("avg", {"trailing_n"}), ("min", {"trailing_n"}), ("max", {"trailing_n"}),
    ("count_distinct", {"trailing_n", "moving_avg_n"}),
    ("median", {"trailing_n", "ytd", "qtd", "mtd", "wtd", "ytd_prior_year"}),
])
def test_the_aggregation_decides_which_kinds_add_up(aggregation, refused):
    """A trailing sum adds the periods' values: only a sum or a count is then
    still the measure. A running total is rebuilt from per-period parts for
    sum, count, average, minimum, maximum and distinct count only."""
    everything = set(admissible_variant_kinds(level_units=_ALL_UNITS))
    kinds = set(admissible_variant_kinds(level_units=_ALL_UNITS, base_aggregation=aggregation))
    assert everything - kinds == refused


def test_a_balance_is_offered_only_single_period_comparisons():
    assert admissible_variant_kinds(
        level_units=_ALL_UNITS, base_aggregation="last_non_empty",
        semi_additive_behavior="last_non_empty",
    ) == ["lag", "prior_year", "prior_quarter", "prior_month", "prior_week",
          "yoy_growth", "yoy_growth_pct"]


def test_the_refusal_names_the_measure_its_aggregation_and_the_allowed_kinds():
    from shared.schemas.measure_formats import variant_aggregation_error

    message = variant_aggregation_error("nps_score", "trailing_n", "avg")
    assert "'nps_score'" in message and "average (avg)" in message
    assert "Moving Average N" in message and "Year to Date" in message
    assert "Trailing N," not in message.split("allowed for this measure:")[1]
    assert variant_aggregation_error("revenue", "trailing_n", "sum") is None


# ---------------------------------------------------------------------------
# _eligible_variant_kinds — what the model service feeds the rule
# ---------------------------------------------------------------------------


_DATE_COLUMN = uuid.uuid4()


def _fake_measure(*, variant_kind: str | None = None, hierarchy_id=None) -> types.SimpleNamespace:
    return types.SimpleNamespace(
        id=uuid.uuid4(),
        model_id=uuid.uuid4(),
        variant_kind=variant_kind,
        hierarchy_id=hierarchy_id,
        name="revenue",
        # A plain measure: it reads a source column.
        source_column_id=uuid.uuid4(),
        user_defined_attribute_id=None,
        # Time variants work from this default date dimension; the fixture
        # hierarchy below is built on it.
        date_dimension_column_id=_DATE_COLUMN,
        date_dimension_uda_id=None,
    )


def _db_for(
    *,
    levels: list,
    dimension_kind: str | None = "time",
    model_id=None, measure=None,
) -> AsyncMock:
    """Return the draft hierarchy and its stored time-unit values."""
    db = AsyncMock()
    hierarchy = types.SimpleNamespace(
        id=uuid.uuid4(), model_id=model_id, dimension_kind=dimension_kind,
        name="calendar", date_config={
            "source_attribute_id": str(_DATE_COLUMN),
            "source_attribute_source": "physical_column",
        },
    )

    async def _get(entity, _id):
        if entity is HierarchyDefinition:
            return hierarchy
        return None

    async def _execute(stmt):
        desc = getattr(stmt, "column_descriptions", None) or []
        entities = [d.get("entity") for d in desc]
        result = MagicMock()
        if Measure in entities:
            result.scalar_one_or_none.return_value = measure
        if HierarchyDefinition in entities:
            rows = [hierarchy]
        elif HierarchyLevel in entities:
            rows = list(levels)
        else:
            rows = []
        result.scalars.return_value.all.return_value = rows
        result.all.return_value = []
        result.first.return_value = None
        return result

    db.execute = AsyncMock(side_effect=_execute)
    db.get = AsyncMock(side_effect=_get)
    db.scalar = scoped_scalar(db)
    return db


@pytest.mark.parametrize("marks", [
    {"variant_kind": "ytd"}, {"variant_of_measure_id": uuid.uuid4()},
], ids=["kind", "base-reference"])
async def test_variant_row_gets_none(marks):
    m = _fake_measure()
    vars(m).update(marks)
    db = _db_for(levels=[])
    assert await _eligible_variant_kinds(db, m) is None


async def test_a_base_without_a_default_date_gets_none():
    m = _fake_measure()
    m.date_dimension_column_id = None
    assert await _eligible_variant_kinds(_db_for(levels=[]), m) is None


@pytest.mark.parametrize("aggregation", ["sum", "count", "min", "max", "avg", "count_distinct"])
async def test_catalogue_and_create_apply_the_same_rule(aggregation):
    """The kinds offered and the save check agree, kind by kind."""
    from src.api import measures as measures_api

    m = _fake_measure()
    m.default_agg, m.measure_type, m.semi_additive_behavior = aggregation, "standard", None
    db = _db_for(levels=["year", "month"], model_id=m.model_id)
    table_id = uuid.uuid4()
    structure = types.SimpleNamespace(
        columns={m.source_column_id: types.SimpleNamespace(model_table_id=table_id)},
        tables={table_id: types.SimpleNamespace(table_type="fact")},
        attributes={}, reachable_from_anchor={table_id},
    )

    async def _get(entity, key):
        return m if entity is Measure and key == m.id else None

    db.get = AsyncMock(side_effect=_get)
    with patch.object(measures_api, "_load_model_structure", AsyncMock(return_value=structure)):
        kinds = await _eligible_variant_kinds(db, m)
        for kind in ("ytd", "prior_year", "qtd", "trailing_n", "moving_avg_n", "lag"):
            reason = await measures_api._check_variant_eligibility(db, m.model_id, kind, m.id)
            assert (reason is None) == (kind in kinds), (kind, reason)
    assert "ytd" in kinds and "qtd" not in kinds
    assert ("trailing_n" in kinds) == (aggregation in ("sum", "count"))


async def test_available_variants_scopes_the_hierarchy_override_to_the_model():
    """The hierarchy_id query parameter goes through the model-scoped
    reference check before its levels are read."""
    from unittest.mock import patch

    from fastapi import HTTPException

    from src.api import measures as measures_api

    model_id, project_id, override = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    measure = types.SimpleNamespace(
        id=uuid.uuid4(), model_id=model_id, variant_kind=None, hierarchy_id=None,
    )
    db = _db_for(levels=["year"], model_id=uuid.uuid4(), measure=measure)

    async def _tenant_db(_tenant):
        yield db

    refuse = AsyncMock(side_effect=HTTPException(status_code=422, detail="REF_NOT_IN_MODEL"))
    user = types.SimpleNamespace(tenant_id="t")
    with patch.object(measures_api, "get_tenant_db", _tenant_db), \
            patch.object(measures_api, "enforce_model_scope", lambda *a, **k: None), \
            patch.object(measures_api, "ensure_model_in_project", AsyncMock()), \
            patch.object(measures_api, "catalogue_surface", AsyncMock(return_value=None)), \
            patch.object(measures_api, "_validate_hierarchy_in_model", refuse):
        try:
            await measures_api.list_available_variants(
                project_id=project_id, model_id=model_id, measure_id=measure.id,
                persona_id=None, hierarchy_id=override, current_user=user,
            )
        except HTTPException as exc:
            assert exc.status_code == 422
        else:
            raise AssertionError("another model's hierarchy was accepted")
    refuse.assert_awaited_once_with(db, model_id, override, project_id=project_id)
    assert not any(
        HierarchyLevel in [d.get("entity") for d in (getattr(c.args[0], "column_descriptions", None) or [])]
        for c in db.execute.await_args_list
    )
