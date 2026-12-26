"""Unit tests for the model validator's decision logic.

Covers ``validate_aggregate``, ``validate_dimension``, and
``validate_measure`` using lightweight stand-ins for the ORM rows so
the tests do not need a real database. The aggregate tests still go
through ``validate_aggregate`` with an AsyncMock session; the
dim/measure tests use the pure synchronous functions with a
hand-built ``_ModelStructure``.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import Optional
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID, uuid4

import pytest

from shared.semantic.model_validator import (
    _ModelStructure,
    _assemble_structure,
    detect_chasm_trap,
    validate_aggregate,
    validate_dimension,
    validate_measure,
)


@dataclass
class _FakeAgg:
    id: UUID
    model_id: UUID
    grain: list
    status: str = "active"
    invalid_reason: Optional[str] = None
    is_stale: bool = False


@dataclass
class _FakeDim:
    id: UUID
    name: str
    source_column_id: Optional[UUID] = None
    user_defined_attribute_id: Optional[UUID] = None
    is_invalid: bool = False
    invalid_reason: Optional[str] = None


@dataclass
class _FakeMeasure:
    id: UUID
    name: str
    source_column_id: Optional[UUID] = None
    user_defined_attribute_id: Optional[UUID] = None
    expression: Optional[str] = None
    measure_type: str = "standard"
    is_invalid: bool = False
    invalid_reason: Optional[str] = None
    semantic_program_id: Optional[UUID] = None
    default_agg: Optional[str] = "sum"


@dataclass
class _FakeTable:
    id: UUID
    physical_name: str
    table_type: str = "dim_aggregate"
    display_name: Optional[str] = None
    alias: Optional[str] = None
    alias_of_table_id: Optional[UUID] = None


@dataclass
class _FakeColumn:
    id: UUID
    model_table_id: UUID
    column_name: str


@dataclass
class _FakeJoin:
    id: UUID
    left_table_id: UUID
    right_table_id: UUID
    join_type: str = "inner"


@dataclass
class _FakeAggColumn:
    id: UUID
    measure_id: Optional[UUID]
    measure: object = None
    physical_col_name: str = "value__sum"
    stat_type: str = "sum"


def _mock_db(dims, tables, columns, joins, measures, agg_cols):
    """Return an AsyncMock session whose ``execute`` yields the ORM rows
    in the exact order the validator asks for them."""
    call_count = [0]
    fetches = [dims, tables, columns, joins, measures, agg_cols]

    async def _execute(stmt):
        result = MagicMock()
        rows = fetches[call_count[0]] if call_count[0] < len(fetches) else []
        call_count[0] += 1
        result.scalars.return_value.all.return_value = rows
        return result

    db = AsyncMock()
    db.execute = _execute
    return db


def _run(coro):
    return asyncio.run(coro)


def test_valid_aggregate_returns_none():
    model_id = uuid4()
    fact = _FakeTable(uuid4(), "demo.fact", "fact")
    dim = _FakeTable(uuid4(), "demo.dim_country", "dim_aggregate")
    fact_col = _FakeColumn(uuid4(), fact.id, "country_code")
    dim_col = _FakeColumn(uuid4(), dim.id, "code")
    d = _FakeDim(uuid4(), "country_code", source_column_id=fact_col.id)
    j = _FakeJoin(uuid4(), fact.id, dim.id)
    agg = _FakeAgg(id=uuid4(), model_id=model_id, grain=["country_code"])

    db = _mock_db([d], [fact, dim], [fact_col, dim_col], [j], [], [])
    reason = _run(validate_aggregate(agg, db))
    assert reason is None


def test_missing_dimension_returns_reason():
    model_id = uuid4()
    fact = _FakeTable(uuid4(), "demo.fact", "fact")
    agg = _FakeAgg(id=uuid4(), model_id=model_id, grain=["deleted_dim"])

    db = _mock_db([], [fact], [], [], [], [])
    reason = _run(validate_aggregate(agg, db))
    assert reason is not None
    assert "deleted_dim" in reason


def test_unreachable_grain_table_returns_reason():
    """A dim table whose join to the fact was deleted is no longer
    reachable and the aggregate is marked invalid."""
    model_id = uuid4()
    fact = _FakeTable(uuid4(), "demo.fact", "fact")
    dim = _FakeTable(uuid4(), "demo.dim_orphan", "dim_aggregate")
    dim_col = _FakeColumn(uuid4(), dim.id, "orphan_name")
    d = _FakeDim(uuid4(), "orphan_name", source_column_id=dim_col.id)
    agg = _FakeAgg(id=uuid4(), model_id=model_id, grain=["orphan_name"])
    # no joins → dim table is not reachable from the fact anchor
    db = _mock_db([d], [fact, dim], [dim_col], [], [], [])
    reason = _run(validate_aggregate(agg, db))
    assert reason is not None
    assert "reachable" in reason.lower()


def test_dimension_on_alias_requires_its_own_join():
    """Bug-13708: connectivity belongs to each occurrence of the dimension table."""
    fact = _FakeTable(uuid4(), "sales", "fact")
    original = _FakeTable(uuid4(), "calendar")
    alias = _FakeTable(uuid4(), "calendar", alias="ship_calendar", alias_of_table_id=original.id)
    order_key = _FakeColumn(uuid4(), original.id, "day")
    ship_key = _FakeColumn(uuid4(), alias.id, "day")
    order_date = _FakeDim(uuid4(), "Order date", source_column_id=order_key.id)
    ship_date = _FakeDim(uuid4(), "Ship date", source_column_id=ship_key.id)
    order_join = _FakeJoin(uuid4(), fact.id, original.id)
    ship_join = _FakeJoin(uuid4(), fact.id, alias.id)
    args = ([order_date, ship_date], [fact, original, alias], {key.id: key for key in (order_key, ship_key)})

    joined = _assemble_structure(*args, [order_join, ship_join], [], [], [], {})
    assert validate_dimension(ship_date, joined) is None
    unjoined = _assemble_structure(*args, [order_join], [], [], [], {})
    assert validate_dimension(order_date, unjoined) is None
    assert "reachable" in validate_dimension(ship_date, unjoined)


def test_empty_model_returns_reason():
    model_id = uuid4()
    agg = _FakeAgg(id=uuid4(), model_id=model_id, grain=[])
    db = _mock_db([], [], [], [], [], [])
    reason = _run(validate_aggregate(agg, db))
    assert reason is not None


# ---------------------------------------------------------------------------
# validate_dimension / validate_measure — pure function tests
# ---------------------------------------------------------------------------

def _structure(fact, dims, columns, reachable_ids):
    tables = {fact.id: fact}
    for d in dims:
        tables[d.id] = d
    return _ModelStructure(
        dim_by_name={},
        tables=tables,
        columns={c.id: c for c in columns},
        joins=[],
        measure_ids=set(),
        measures_by_name={},
        anchor_id=fact.id,
        reachable_from_anchor=frozenset(reachable_ids),
    )


def _multi_fact_structure():
    sales_group = uuid4()
    budget_group = uuid4()
    sales = _FakeTable(uuid4(), "demo.sales", "fact")
    budget = _FakeTable(uuid4(), "demo.budget", "fact")
    sales_period_col = _FakeColumn(uuid4(), sales.id, "sales_period")
    budget_period_col = _FakeColumn(uuid4(), budget.id, "budget_period")
    sales_value_col = _FakeColumn(uuid4(), sales.id, "sales_value")
    budget_value_col = _FakeColumn(uuid4(), budget.id, "budget_value")
    sales_period = _FakeDim(
        uuid4(), "sales_period", source_column_id=sales_period_col.id
    )
    budget_period = _FakeDim(
        uuid4(), "budget_period", source_column_id=budget_period_col.id
    )
    sales_measure = _FakeMeasure(
        uuid4(), "sales", source_column_id=sales_value_col.id
    )
    budget_measure = _FakeMeasure(
        uuid4(), "budget", source_column_id=budget_value_col.id
    )
    structure = _ModelStructure(
        dim_by_name={
            sales_period.name: sales_period,
            budget_period.name: budget_period,
        },
        tables={sales.id: sales, budget.id: budget},
        columns={
            column.id: column
            for column in (
                sales_period_col,
                budget_period_col,
                sales_value_col,
                budget_value_col,
            )
        },
        joins=[],
        measure_ids={sales_measure.id, budget_measure.id},
        measures_by_name={
            sales_measure.name: sales_measure,
            budget_measure.name: budget_measure,
        },
        measures_by_id={sales_measure.id: sales_measure, budget_measure.id: budget_measure},
        anchor_id=sales.id,
        reachable_from_anchor=frozenset({sales.id, budget.id}),
        fact_group_reachable_tables={
            sales_group: frozenset({sales.id}),
            budget_group: frozenset({budget.id}),
        },
        has_complete_fact_groups=True,
    )
    return structure, sales_measure, budget_measure, sales_period, budget_period


def test_multi_fact_measure_uses_its_reachable_source_table():
    structure, _sales, budget, _sales_period, _budget_period = (
        _multi_fact_structure()
    )

    assert validate_measure(budget, structure) is None


def test_multi_fact_measure_does_not_carry_group_ownership():
    structure, _sales, budget, _sales_period, _budget_period = (
        _multi_fact_structure()
    )
    assert not hasattr(budget, "fact_group_id")
    assert validate_measure(budget, structure) is None


def test_multi_fact_dimension_uses_its_reachable_source_table():
    structure, _sales, _budget, _sales_period, budget_period = (
        _multi_fact_structure()
    )
    assert validate_dimension(budget_period, structure) is None


def test_complete_fact_groups_are_not_reported_as_a_chasm_trap():
    structure, _sales, _budget, _sales_period, _budget_period = (
        _multi_fact_structure()
    )

    assert detect_chasm_trap(structure) is None


def test_multi_fact_aggregate_accepts_members_from_one_reachable_shape():
    structure, _sales, budget, _sales_period, budget_period = (
        _multi_fact_structure()
    )
    aggregate = _FakeAgg(uuid4(), uuid4(), [budget_period.name])
    aggregate_column = _FakeAggColumn(
        uuid4(), budget.id, measure=budget
    )
    db = _mock_db([aggregate_column], [], [], [], [], [])

    reason = _run(validate_aggregate(aggregate, db, structure=structure))

    assert reason is None


def test_multi_fact_aggregate_does_not_use_measure_group_metadata():
    structure, sales, budget, _sales_period, _budget_period = (
        _multi_fact_structure()
    )
    aggregate = _FakeAgg(uuid4(), uuid4(), [])
    aggregate_columns = [
        _FakeAggColumn(uuid4(), sales.id, measure=sales),
        _FakeAggColumn(uuid4(), budget.id, measure=budget),
    ]
    db = _mock_db(aggregate_columns, [], [], [], [], [])

    reason = _run(validate_aggregate(aggregate, db, structure=structure))

    assert reason is None


@pytest.mark.parametrize("default_agg, expected_valid", [
    ("count_distinct", True), ("sum", False), (None, False),
])
def test_distinct_count_column_needs_a_distinct_count_measure(default_agg, expected_valid):
    """Bug-10654: a distinct-count column stored for a measure calculated
    another way is a legacy layout whose refresh always fails; an import does
    not bring it back."""
    structure, sales, _budget, sales_period, _budget_period = _multi_fact_structure()
    sales.default_agg = default_agg
    aggregate = _FakeAgg(uuid4(), uuid4(), [sales_period.name])
    column = _FakeAggColumn(
        uuid4(), sales.id, measure=sales,
        physical_col_name="amount__count_distinct", stat_type="count_distinct",
    )
    # With a pre-loaded structure the only query reads the aggregate columns.
    db = _mock_db([column], [], [], [], [], [])

    reason = _run(validate_aggregate(aggregate, db, structure=structure))

    assert (reason is None) is expected_valid


def test_validate_dimension_valid_on_reachable_fact_column():
    fact = _FakeTable(uuid4(), "demo.fact", "fact")
    col = _FakeColumn(uuid4(), fact.id, "country")
    structure = _structure(fact, [], [col], [fact.id])
    dim = _FakeDim(uuid4(), "country", source_column_id=col.id)
    assert validate_dimension(dim, structure) is None


def test_validate_dimension_missing_source_column():
    fact = _FakeTable(uuid4(), "demo.fact", "fact")
    structure = _structure(fact, [], [], [fact.id])
    dim = _FakeDim(uuid4(), "ghost", source_column_id=uuid4())
    reason = validate_dimension(dim, structure)
    assert reason is not None
    assert "no longer exists" in reason


def test_validate_dimension_unreachable_source_table():
    fact = _FakeTable(uuid4(), "demo.fact", "fact")
    orphan = _FakeTable(uuid4(), "demo.dim_orphan", "dim_aggregate")
    col = _FakeColumn(uuid4(), orphan.id, "name")
    # orphan is in the model but not in reachable set
    structure = _structure(fact, [orphan], [col], [fact.id])
    dim = _FakeDim(uuid4(), "orphan_name", source_column_id=col.id)
    reason = validate_dimension(dim, structure)
    assert reason is not None
    assert "reachable" in reason.lower()


def _attribute(validated=True, error=None):
    from types import SimpleNamespace
    return SimpleNamespace(
        id=uuid4(), name="received_date_year", validated=validated,
        output_data_type="numeric", validation_error=error,
    )


def test_validate_dimension_uda_no_source_column_is_valid():
    fact = _FakeTable(uuid4(), "demo.fact", "fact")
    structure = _structure(fact, [], [], [fact.id])
    attribute = _attribute()
    structure.attributes = {attribute.id: attribute}
    dim = _FakeDim(
        uuid4(),
        "computed",
        source_column_id=None,
        user_defined_attribute_id=attribute.id,
    )
    assert validate_dimension(dim, structure) is None


def test_fields_on_an_invalid_or_missing_attribute_are_invalid():
    """Bug-10623: a dimension or measure built on an attribute the router
    refuses (``validated`` false) or that no longer exists is reported invalid
    with the attribute's reason (formerly reported valid)."""
    fact = _FakeTable(uuid4(), "demo.fact", "fact")
    structure = _structure(fact, [], [], [fact.id])
    broken = _attribute(
        validated=False,
        error="Source column 'date_key' no longer exists in table 'dim_date'.",
    )
    broken.table_id = fact.id
    structure.attributes = {broken.id: broken}

    dim = _FakeDim(uuid4(), "year", user_defined_attribute_id=broken.id)
    reason = validate_dimension(dim, structure)
    assert reason is not None and "date_key" in reason

    measure = _FakeMeasure(uuid4(), "m", user_defined_attribute_id=broken.id)
    structure.measures_by_name[measure.name] = measure
    calculated = _FakeMeasure(
        uuid4(), "derived", measure_type="calculated", expression='measure("m") * 2',
    )
    assert "date_key" in (validate_measure(measure, structure) or "")
    assert "date_key" in (validate_measure(calculated, structure) or "")

    gone = _FakeDim(uuid4(), "gone", user_defined_attribute_id=uuid4())
    assert "no longer exists" in (validate_dimension(gone, structure) or "")

    broken.validated = True
    broken.validation_error = None
    assert validate_dimension(dim, structure) is None
    assert validate_measure(measure, structure) is None
    assert validate_measure(calculated, structure) is None

    broken.table_id = uuid4()
    assert "table has been removed" in (validate_measure(measure, structure) or "")
    assert "table has been removed" in (validate_measure(calculated, structure) or "")


def test_validate_dimension_no_binding_is_valid_placeholder():
    """A dimension with neither source_column_id nor UDA is a pure
    semantic label — valid but unqueryable. Don't mark it invalid."""
    fact = _FakeTable(uuid4(), "demo.fact", "fact")
    structure = _structure(fact, [], [], [fact.id])
    dim = _FakeDim(uuid4(), "placeholder")
    assert validate_dimension(dim, structure) is None


def test_validate_measure_valid_on_fact_column():
    fact = _FakeTable(uuid4(), "demo.fact", "fact")
    col = _FakeColumn(uuid4(), fact.id, "amount")
    structure = _structure(fact, [], [col], [fact.id])
    m = _FakeMeasure(uuid4(), "amount", source_column_id=col.id)
    assert validate_measure(m, structure) is None


def test_validate_measure_missing_source_column():
    fact = _FakeTable(uuid4(), "demo.fact", "fact")
    structure = _structure(fact, [], [], [fact.id])
    m = _FakeMeasure(uuid4(), "ghost", source_column_id=uuid4())
    reason = validate_measure(m, structure)
    assert reason is not None


def test_validate_measure_composite_with_definition_is_valid():
    """A composite has no local source column; revalidation after any measure
    edit or delete must not mark it invalid and block deploy (live 2026-09-27)."""
    fact = _FakeTable(uuid4(), "demo.fact", "fact")
    structure = _structure(fact, [], [], [fact.id])
    m = _FakeMeasure(uuid4(), "variance", measure_type="composite",
                     semantic_program_id=uuid4())
    assert validate_measure(m, structure) is None


def test_validate_measure_composite_without_definition_is_invalid():
    fact = _FakeTable(uuid4(), "demo.fact", "fact")
    structure = _structure(fact, [], [], [fact.id])
    m = _FakeMeasure(uuid4(), "variance", measure_type="composite")
    assert validate_measure(m, structure) == "Composite measure has no definition"


def test_validate_measure_unreachable_table():
    fact = _FakeTable(uuid4(), "demo.fact", "fact")
    orphan = _FakeTable(uuid4(), "demo.dim_orphan", "dim_aggregate")
    col = _FakeColumn(uuid4(), orphan.id, "amount")
    structure = _structure(fact, [orphan], [col], [fact.id])
    m = _FakeMeasure(uuid4(), "orphan_amount", source_column_id=col.id)
    reason = validate_measure(m, structure)
    assert reason is not None
    assert "reachable" in reason.lower()


def test_validate_measure_expression_only_is_valid():
    fact = _FakeTable(uuid4(), "demo.fact", "fact")
    source_a = _FakeColumn(uuid4(), fact.id, "a")
    source_b = _FakeColumn(uuid4(), fact.id, "b")
    base_a = _FakeMeasure(uuid4(), "a", source_column_id=source_a.id)
    base_b = _FakeMeasure(uuid4(), "b", source_column_id=source_b.id)
    structure = _structure(fact, [], [source_a, source_b], [fact.id])
    # Populate measures_by_name so the expression references resolve
    structure.measures_by_name["a"] = base_a
    structure.measures_by_name["b"] = base_b
    m = _FakeMeasure(uuid4(), "computed",
                     expression='measure("a") - measure("b")',
                     measure_type="calculated")
    assert validate_measure(m, structure) is None


# ---------------------------------------------------------------------------
# Bug-7903 (Fable R2 #2): structural revalidation must NOT resurrect a
# REFRESH-owned invalid aggregate to active.
# ---------------------------------------------------------------------------

def test_revalidate_does_not_resurrect_refresh_owned_invalid():
    """A structurally-VALID aggregate whose invalid state is REFRESH-owned (its
    durable refresh_prior_status is set by the refresh pending-guard) must stay
    invalid — flipping it to active would serve incomplete/understated data over a
    physical table the failed refresh left in doubt. Only a purely STRUCTURAL
    invalid self-heals to active."""
    from unittest.mock import patch
    from shared.semantic import model_validator as mv

    mid = uuid4()

    # Two invalid aggregates that both pass the structural check now:
    #  - refresh-owned (durable prior set) -> must STAY invalid
    #  - purely structural (no durable prior) -> self-heals to active
    refresh_owned = _FakeAgg(uuid4(), mid, grain=[], status="invalid")
    refresh_owned.refresh_prior_status = "fresh"
    structural = _FakeAgg(uuid4(), mid, grain=[], status="invalid")
    structural.refresh_prior_status = None

    async def _body():
        db = AsyncMock()
        result = MagicMock()
        result.scalars.return_value.all.return_value = [refresh_owned, structural]
        db.execute = AsyncMock(return_value=result)
        # validate_aggregate passes (structurally valid) for both.
        with patch.object(mv, "validate_aggregate", new=AsyncMock(return_value=None)):
            currently_invalid, newly_valid = await mv._revalidate_aggregates_with_structure(
                mid, db, structure=None,
            )
        return currently_invalid, newly_valid

    currently_invalid, newly_valid = asyncio.run(_body())

    # Refresh-owned invalid was NOT resurrected.
    assert refresh_owned.status == "invalid"
    assert refresh_owned.id not in newly_valid
    # Purely-structural invalid self-healed to active.
    assert structural.status == "fresh"
    assert structural.id in newly_valid


def test_revalidate_reactivates_disabled_refresh_owned_only_via_refresh():
    """A refresh-owned invalid whose durable prior is "disabled" must also stay
    invalid here (the refresh engine restores it to disabled, not the validator)."""
    from unittest.mock import patch
    from shared.semantic import model_validator as mv

    mid = uuid4()
    agg = _FakeAgg(uuid4(), mid, grain=[], status="invalid")
    agg.refresh_prior_status = "disabled"

    async def _body():
        db = AsyncMock()
        result = MagicMock()
        result.scalars.return_value.all.return_value = [agg]
        db.execute = AsyncMock(return_value=result)
        with patch.object(mv, "validate_aggregate", new=AsyncMock(return_value=None)):
            return await mv._revalidate_aggregates_with_structure(mid, db, structure=None)

    _ci, newly_valid = asyncio.run(_body())
    assert agg.status == "invalid"
    assert agg.id not in newly_valid


def test_revalidation_report_treats_fact_group_errors_as_invalid():
    from shared.semantic.model_validator import ModelRevalidationReport

    report = ModelRevalidationReport(
        invalid_dimensions=[],
        invalid_measures=[],
        invalid_aggregates=[],
        newly_valid_dimensions=[],
        newly_valid_measures=[],
        newly_valid_aggregates=[],
        fact_group_error="canonical fact sales must have exactly one FactGroup owner; found 0.",
    )
    assert report.has_any_invalid is True


# ---------------------------------------------------------------------------
# An aggregate only accelerates: one that does not fit the model is disabled
# with its reason, never a model fault, and is retired when the model version
# changes.
# ---------------------------------------------------------------------------

def _revalidate(aggs, verdicts):
    """Run the aggregate pass with a fixed verdict per aggregate id."""
    from unittest.mock import patch
    from shared.semantic import model_validator as mv

    async def _verdict(agg, db, structure=None):
        return verdicts.get(agg.id)

    async def _body():
        db = AsyncMock()
        result = MagicMock()
        result.scalars.return_value.all.return_value = aggs
        db.execute = AsyncMock(return_value=result)
        with patch.object(mv, "validate_aggregate", new=_verdict):
            return await mv._revalidate_aggregates_with_structure(
                uuid4(), db, structure=None,
            )

    return asyncio.run(_body())


def test_an_aggregate_that_does_not_fit_the_model_is_disabled_with_its_reason():
    mid = uuid4()
    serving = _FakeAgg(uuid4(), mid, grain=[], status="fresh")
    legacy = _FakeAgg(uuid4(), mid, grain=[], status="invalid", invalid_reason="old")
    switched_off = _FakeAgg(uuid4(), mid, grain=[], status="disabled")
    reason = "A referenced measure was deleted"

    currently_invalid, newly_valid = _revalidate(
        [serving, legacy, switched_off],
        {serving.id: reason, legacy.id: reason, switched_off.id: reason},
    )

    assert (serving.status, serving.invalid_reason) == ("disabled", reason)
    assert (legacy.status, legacy.invalid_reason) == ("disabled", reason)
    # The modeller's own switch is left exactly as the modeller set it.
    assert (switched_off.status, switched_off.invalid_reason) == ("disabled", None)
    assert sorted(i for i, _ in currently_invalid) == sorted([serving.id, legacy.id])
    assert newly_valid == []


def test_a_disabled_aggregate_serves_again_once_the_model_is_corrected():
    mid = uuid4()
    intact = _FakeAgg(uuid4(), mid, grain=[], status="disabled", invalid_reason="gone")
    in_doubt = _FakeAgg(uuid4(), mid, grain=[], status="disabled", invalid_reason="gone")
    in_doubt.refresh_prior_status = "fresh"
    in_doubt.is_stale = False
    switched_off = _FakeAgg(uuid4(), mid, grain=[], status="disabled")

    _ci, newly_valid = _revalidate([intact, in_doubt, switched_off], {})

    assert (intact.status, intact.invalid_reason) == ("fresh", None)
    # A table a refresh left in doubt is rebuilt before it serves.
    assert (in_doubt.status, in_doubt.is_stale, in_doubt.invalid_reason) == (
        "pending", True, None,
    )
    # Correcting the model never switches on what the modeller switched off.
    assert switched_off.status == "disabled"
    assert sorted(newly_valid) == sorted([intact.id, in_doubt.id])


def test_a_population_refusal_survives_structural_revalidation():
    """Bug-14594: only a proven population build can clear this withdrawal."""
    from shared.semantic.aggregate_refresh_population import AGGREGATE_POPULATION_MISMATCH_REASON

    refused = _FakeAgg(
        uuid4(), uuid4(), grain=[], status="invalid",
        invalid_reason=AGGREGATE_POPULATION_MISMATCH_REASON,
    )
    refused.is_stale = True

    _invalid, newly_valid = _revalidate([refused], {})

    assert newly_valid == []
    assert (refused.status, refused.invalid_reason) == ("invalid", AGGREGATE_POPULATION_MISMATCH_REASON)


def test_a_disabled_aggregate_does_not_make_the_model_invalid():
    from shared.semantic.model_validator import ModelRevalidationReport

    report = ModelRevalidationReport(
        invalid_dimensions=[],
        invalid_measures=[],
        invalid_aggregates=[(uuid4(), "A referenced measure was deleted")],
        newly_valid_dimensions=[],
        newly_valid_measures=[],
        newly_valid_aggregates=[],
    )
    assert report.has_any_invalid is False


def test_a_change_of_model_version_retires_only_the_aggregates_that_do_not_fit():
    from unittest.mock import patch
    from shared.semantic import model_validator as mv

    mid = uuid4()

    def _agg(status, creation_reason, protected=False):
        agg = _FakeAgg(uuid4(), mid, grain=[], status=status)
        agg.creation_reason = creation_reason
        agg.protected = protected
        agg.retired_at = None
        return agg

    fits = _agg("fresh", "predictive")
    broken = _agg("fresh", "predictive")
    broken_disabled = _agg("disabled", "demand")
    broken_manual = _agg("fresh", "manual")
    broken_protected = _agg("fresh", "demand", protected=True)
    reason = "Grain dimension 'region' no longer exists"
    verdicts = {
        a.id: reason
        for a in (broken, broken_disabled, broken_manual, broken_protected)
    }

    async def _verdict(agg, db, structure=None):
        return verdicts.get(agg.id)

    async def _body():
        db = AsyncMock()
        result = MagicMock()
        result.scalars.return_value.all.return_value = [
            fits, broken, broken_disabled, broken_manual, broken_protected,
        ]
        db.execute = AsyncMock(return_value=result)
        with patch.object(mv, "validate_aggregate", new=_verdict), patch.object(
            mv, "_load_model_structure", new=AsyncMock(return_value=None)
        ), patch("shared.semantic.model_alerts.resolve_alert", new=closed_alerts):
            return await mv.retire_invalid_aggregates(mid, db)

    closed_alerts = AsyncMock()
    retired = asyncio.run(_body())

    assert [a.id for a in retired] == [broken.id, broken_disabled.id]
    assert (fits.status, fits.invalid_reason) == ("fresh", None)
    for agg in (broken, broken_disabled):
        assert agg.status == "retired"
        assert agg.retired_at is not None
        assert agg.invalid_reason == reason
    # The modeller's own work is kept, switched off, with the reason shown.
    for agg in (broken_manual, broken_protected):
        assert (agg.status, agg.invalid_reason) == ("disabled", reason)
    # The alert that said each one was disabled is closed with the retirement.
    assert sorted(
        str(call.kwargs["related_object_id"]) for call in closed_alerts.await_args_list
    ) == sorted([str(broken.id), str(broken_disabled.id)])


# ---------------------------------------------------------------------------
# A composite measure is valid while its program still resolves against the
# model; the reason says how to repair it.
# ---------------------------------------------------------------------------

def _composite_reason(error):
    from types import SimpleNamespace
    from unittest.mock import patch
    from shared.semantic import model_validator as mv

    measure = SimpleNamespace(
        id=uuid4(), measure_type="composite", semantic_program_id=uuid4(), model_id=uuid4(),
    )
    model = SimpleNamespace(project_id=uuid4())
    table = _FakeTable(uuid4(), "sales", "fact")
    column = _FakeColumn(uuid4(), table.id, "amount")
    operand = SimpleNamespace(
        id=uuid4(), name="Revenue", model_id=measure.model_id, source_column_id=column.id,
    )
    structure = _structure(table, [], [column], [table.id])
    structure.measures_by_id = {measure.id: measure, operand.id: operand}
    operand_id, measure_id = str(uuid4()), str(operand.id)
    recipe = SimpleNamespace(project_id=model.project_id, semantic_program={
        "kind": "composite_measure",
        "operands": [{
            "id": operand_id, "name": "input", "model_id": str(measure.model_id),
            "fact_group_id": str(uuid4()), "measure_ids": [measure_id],
            "dimension_bindings": [],
        }],
        "combine": {"ref": {"operand_id": operand_id, "measure_id": measure_id}},
        "output": {
            "shape": "measure",
            "columns": [{"name": "value", "data_type": "numeric", "source": None}],
            "alignment": [],
        },
    })

    async def _body():
        db = AsyncMock()
        rows = {measure.model_id: model, measure.semantic_program_id: recipe}
        db.get = AsyncMock(side_effect=lambda _row_type, row_id: rows.get(row_id))
        resolver = AsyncMock(return_value=[operand], side_effect=error)
        with (
            patch.object(mv, "_load_model_structure", new=AsyncMock(return_value=structure)),
            patch("shared.recipes.schema.resolve_semantic_program_references", new=resolver),
        ):
            return await mv.composite_measure_reason(db, measure)

    return asyncio.run(_body())


def test_a_composite_measure_whose_program_resolves_is_valid():
    assert _composite_reason(None) is None


def test_a_composite_measure_built_on_a_table_outside_its_fact_group_says_how_to_repair_it():
    from shared.recipes.schema import SemanticProgramReferenceError

    reason = _composite_reason(
        SemanticProgramReferenceError("outside", code="measure_outside_fact_group")
    )
    assert "Add the table back to the fact group" in reason
    assert "change the composite measure" in reason


def test_a_composite_measure_with_any_other_broken_reference_is_invalid_too():
    from shared.recipes.schema import SemanticProgramReferenceError

    reason = _composite_reason(
        SemanticProgramReferenceError("measure references are missing", code="measure_scope")
    )
    assert "Edit the composite measure" in reason
    assert "measure references are missing" in reason
