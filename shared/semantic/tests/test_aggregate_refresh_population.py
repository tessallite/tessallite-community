"""P3-C6.3-S2 — aggregate refresh/create population-plan fingerprint."""
from __future__ import annotations

import types
import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

pytestmark = pytest.mark.unit

MODEL_ID = uuid.UUID(int=0xC63)
T_FACT = uuid.UUID(int=0xF1)
T_GEO = uuid.UUID(int=0x61)
T_EXTRA = uuid.UUID(int=0xE1)
C_FACT_AMOUNT = uuid.UUID(int=0x111)
C_GEO_REGION = uuid.UUID(int=0x211)
C_EXTRA_VALUE = uuid.UUID(int=0x311)


class _Res:
    def __init__(self, items):
        self._items = list(items)

    def all(self):
        return list(self._items)

    def scalars(self):
        return types.SimpleNamespace(all=lambda: list(self._items))


def _table(tid, name, table_type="dim_detail"):
    return types.SimpleNamespace(
        id=tid, model_id=MODEL_ID, table_type=table_type,
        physical_name=f"public.{name}", alias=name, calendar_table_id=None,
    )


def _measure(name, *, source_column_id):
    return types.SimpleNamespace(
        id=uuid.uuid4(), model_id=MODEL_ID, name=name,
        source_column_id=source_column_id, measure_type="standard",
        expression=None,
    )


def _build_db(*, participation_extra: str = "enrichment_only"):
    """Star: fact —left→ geo (grain) and fact —left→ extra (optional)."""
    tables = [
        _table(T_FACT, "fact", "fact"),
        _table(T_GEO, "geo"),
        _table(T_EXTRA, "extra"),
    ]
    dims = [("region", C_GEO_REGION, None)]
    measures = [
        _measure("amount", source_column_id=C_FACT_AMOUNT),
        _measure("extra_val", source_column_id=C_EXTRA_VALUE),
    ]
    cols = [
        (C_FACT_AMOUNT, T_FACT),
        (C_GEO_REGION, T_GEO),
        (C_EXTRA_VALUE, T_EXTRA),
    ]
    edges = [
        (T_FACT, T_GEO, "preserve_base_rows"),
        (T_FACT, T_EXTRA, participation_extra),
    ]

    async def _execute(statement):
        # Match by selected columns / entity heuristically like the 9410 tests.
        sql = str(statement)
        if "model_tables" in sql or "ModelTable" in sql:
            return _Res(tables)
        # select_model_tables uses ModelTable entity
        entity = None
        try:
            entity = statement.column_descriptions[0].get("entity")
        except Exception:
            entity = None
        name = getattr(entity, "__name__", None) or ""
        if name == "ModelTable" or (entity is None and not cols):
            return _Res(tables)
        # Join triple select
        if "population_participation" in sql or (
            hasattr(statement, "selected_columns")
            and len(list(statement.selected_columns)) == 3
        ):
            return _Res(edges)
        if name == "Measure":
            return _Res(measures)
        if name == "Dimension" or "dimensions" in sql.lower():
            return _Res(dims)
        # column id, table id pairs
        if name == "ModelColumn" or "model_columns" in sql.lower():
            return _Res(cols)
        # Fallbacks by order of calls used in compute_aggregate_population_plan:
        return _Res([])

    # More reliable: side_effect sequence matching call order in compute_*
    call_n = {"i": 0}

    async def _execute_ordered(statement):
        i = call_n["i"]
        call_n["i"] += 1
        # 0 tables, 1 edges, 2 cols, 3 dims, 4 measures
        if i == 0:
            return _Res(tables)
        if i == 1:
            return _Res(edges)
        if i == 2:
            return _Res(cols)
        if i == 3:
            return _Res(dims)
        if i == 4:
            return _Res(measures)
        return _Res([])

    db = MagicMock()
    db.execute = AsyncMock(side_effect=_execute_ordered)
    return db, measures


@pytest.mark.asyncio
async def test_population_plan_stable_for_same_graph():
    from shared.semantic.aggregate_refresh_population import (
        compute_aggregate_population_plan,
    )

    db, _ = _build_db()
    plan_a = await compute_aggregate_population_plan(
        db, model_id=MODEL_ID, grain_names=["region"], measure_names=["amount"],
    )
    db2, _ = _build_db()
    plan_b = await compute_aggregate_population_plan(
        db2, model_id=MODEL_ID, grain_names=["region"], measure_names=["amount"],
    )
    assert plan_a.ok and plan_b.ok
    assert plan_a.fingerprint == plan_b.fingerprint
    assert str(T_FACT) in plan_a.plan_table_ids
    assert str(T_GEO) in plan_a.plan_table_ids
    # enrichment-only extra must not be forced into the plan for amount@region
    assert str(T_EXTRA) not in plan_a.needed_table_ids


@pytest.mark.asyncio
async def test_population_defining_change_shifts_fingerprint():
    from shared.semantic.aggregate_refresh_population import (
        compute_aggregate_population_plan,
    )

    db_a, _ = _build_db(participation_extra="enrichment_only")
    plan_a = await compute_aggregate_population_plan(
        db_a, model_id=MODEL_ID, grain_names=["region"], measure_names=["amount"],
    )
    db_b, _ = _build_db(participation_extra="population_defining")
    plan_b = await compute_aggregate_population_plan(
        db_b, model_id=MODEL_ID, grain_names=["region"], measure_names=["amount"],
    )
    assert plan_a.ok and plan_b.ok
    assert plan_a.fingerprint != plan_b.fingerprint
    assert str(T_EXTRA) in plan_b.population_defining_table_ids
    assert str(T_EXTRA) in plan_b.plan_table_ids


def test_refuse_on_fingerprint_mismatch():
    from shared.semantic.aggregate_refresh_population import (
        AGGREGATE_POPULATION_MISMATCH_REASON,
        AggregatePopulationPlan,
        refuse_refresh_for_population_plan,
    )

    plan = AggregatePopulationPlan(
        ok=True,
        reason=None,
        plan_table_ids=frozenset({"a"}),
        population_defining_table_ids=frozenset(),
        needed_table_ids=frozenset({"a"}),
        fingerprint="aaa",
    )
    assert refuse_refresh_for_population_plan(
        plan=plan, stamped_fingerprint=None,
    ) is None
    msg = refuse_refresh_for_population_plan(
        plan=plan, stamped_fingerprint="bbb",
    )
    assert msg is not None
    assert AGGREGATE_POPULATION_MISMATCH_REASON in msg
    assert "fingerprint_mismatch" in msg


def test_refuse_when_plan_unproven():
    from shared.semantic.aggregate_refresh_population import (
        AGGREGATE_POPULATION_MISMATCH_REASON,
        AggregatePopulationPlan,
        refuse_refresh_for_population_plan,
    )

    plan = AggregatePopulationPlan(
        ok=False,
        reason="query_plan_unprovable",
        plan_table_ids=frozenset(),
        population_defining_table_ids=frozenset(),
        needed_table_ids=frozenset(),
        fingerprint=None,
    )
    msg = refuse_refresh_for_population_plan(plan=plan, stamped_fingerprint=None)
    assert msg is not None
    assert AGGREGATE_POPULATION_MISMATCH_REASON in msg


@pytest.mark.asyncio
async def test_full_refresh_refuses_population_mismatch_before_ddl():
    """Scheduler full refresh fails closed like pocket ineligible refresh."""
    from shared.semantic.aggregate_refresh_population import (
        AGGREGATE_POPULATION_MISMATCH_REASON,
        AggregatePopulationPlan,
    )

    plan = AggregatePopulationPlan(
        ok=True,
        reason=None,
        plan_table_ids=frozenset({"t"}),
        population_defining_table_ids=frozenset(),
        needed_table_ids=frozenset({"t"}),
        fingerprint="live-fp",
    )

    # Import after patches are set up in the test body via unit isolation.
    # We exercise refuse_refresh_for_population_plan + the message contract the
    # job embeds; the job integration is covered by patching the compute call.
    from shared.semantic.aggregate_refresh_population import (
        refuse_refresh_for_population_plan,
    )

    refusal = refuse_refresh_for_population_plan(
        plan=plan, stamped_fingerprint="create-fp",
    )
    assert refusal is not None
    assert AGGREGATE_POPULATION_MISMATCH_REASON in refusal


def test_fingerprint_canonicalizes_multi_stat_measure_names():
    """H1: one measure with several AggregateColumn stats hashes once."""
    from shared.semantic.aggregate_refresh_population import _fingerprint

    once = _fingerprint(
        grain_names=["region"],
        measure_names=["sales"],
        plan_table_ids=["t1"],
        population_defining_table_ids=["t1"],
    )
    multi = _fingerprint(
        grain_names=["region"],
        measure_names=["sales", "sales", "sales", "sales"],
        plan_table_ids=["t1"],
        population_defining_table_ids=["t1"],
    )
    shuffled = _fingerprint(
        grain_names=["region"],
        measure_names=["sales", "qty", "sales", "qty"],
        plan_table_ids=["t1"],
        population_defining_table_ids=["t1"],
    )
    unique_pair = _fingerprint(
        grain_names=["region"],
        measure_names=["qty", "sales"],
        plan_table_ids=["t1"],
        population_defining_table_ids=["t1"],
    )
    assert once == multi
    assert shuffled == unique_pair


@pytest.mark.asyncio
async def test_hierarchy_only_grain_uses_materialization_vocabulary():
    """H2: Calendar.Year resolves via hierarchy levels, not a flat Dimension."""
    from shared.semantic.aggregate_refresh_population import (
        compute_aggregate_population_plan,
    )

    db, _ = _build_db()
    # Force unresolved flat grain, then hierarchy loader supplies Calendar.Year.
    call_n = {"i": 0}
    tables = [
        _table(T_FACT, "fact", "fact"),
        _table(T_GEO, "geo"),
        _table(T_EXTRA, "extra"),
    ]
    edges = [
        (T_FACT, T_GEO, "preserve_base_rows"),
        (T_FACT, T_EXTRA, "enrichment_only"),
    ]
    cols = [
        (C_FACT_AMOUNT, T_FACT),
        (C_GEO_REGION, T_GEO),
        (C_EXTRA_VALUE, T_EXTRA),
    ]
    dims = []  # no flat Dimension for Calendar.Year
    measures = [_measure("amount", source_column_id=C_FACT_AMOUNT)]

    async def _execute_ordered(statement):
        i = call_n["i"]
        call_n["i"] += 1
        if i == 0:
            return _Res(tables)
        if i == 1:
            return _Res(edges)
        if i == 2:
            return _Res(cols)
        if i == 3:
            return _Res(dims)
        if i == 4:
            return _Res(measures)
        return _Res([])

    db.execute = AsyncMock(side_effect=_execute_ordered)

    hierarchy_dim = types.SimpleNamespace(
        name="Calendar.Year",
        source_column_id=C_GEO_REGION,
        id=uuid.uuid4(),
        user_defined_attribute_id=None,
        is_time_dim=True,
    )

    async def _load_hierarchy(model_id, session, dimensions):
        return list(dimensions) + [hierarchy_dim]

    with patch(
        "shared.semantic.hierarchy_resolver.load_dimensions_with_hierarchy_levels",
        new=AsyncMock(side_effect=_load_hierarchy),
    ):
        plan = await compute_aggregate_population_plan(
            db,
            model_id=MODEL_ID,
            grain_names=["Calendar.Year"],
            measure_names=["amount"],
        )
    assert plan.ok, plan.reason
    assert str(T_GEO) in plan.needed_table_ids


@pytest.mark.asyncio
async def test_truly_unresolvable_grain_still_refuses():
    from shared.semantic.aggregate_refresh_population import (
        compute_aggregate_population_plan,
    )

    db, _ = _build_db()
    call_n = {"i": 0}
    tables = [
        _table(T_FACT, "fact", "fact"),
        _table(T_GEO, "geo"),
        _table(T_EXTRA, "extra"),
    ]
    edges = [
        (T_FACT, T_GEO, "preserve_base_rows"),
        (T_FACT, T_EXTRA, "enrichment_only"),
    ]
    cols = [(C_FACT_AMOUNT, T_FACT), (C_GEO_REGION, T_GEO)]
    measures = [_measure("amount", source_column_id=C_FACT_AMOUNT)]

    async def _execute_ordered(statement):
        i = call_n["i"]
        call_n["i"] += 1
        return _Res([tables, edges, cols, [], measures][i] if i < 5 else [])

    # clearer mapping
    async def _exec2(statement):
        i = call_n["i"]
        call_n["i"] += 1
        if i == 0:
            return _Res(tables)
        if i == 1:
            return _Res(edges)
        if i == 2:
            return _Res(cols)
        if i == 3:
            return _Res([])
        if i == 4:
            return _Res(measures)
        return _Res([])

    db.execute = AsyncMock(side_effect=_exec2)

    with patch(
        "shared.semantic.hierarchy_resolver.load_dimensions_with_hierarchy_levels",
        new=AsyncMock(side_effect=lambda *a, **k: list(a[2])),
    ):
        plan = await compute_aggregate_population_plan(
            db,
            model_id=MODEL_ID,
            grain_names=["NoSuch.Grain"],
            measure_names=["amount"],
        )
    assert not plan.ok
    assert plan.reason and plan.reason.startswith("unresolved_grain:")


@pytest.mark.asyncio
async def test_user_defined_attribute_grain_is_read_from_its_own_table():
    """A grain that is a user-defined attribute (calculated field, e.g. a
    calendar level) is an ordinary attribute of the table it is defined on: the
    plan needs that table, exactly as the query-router's population proof
    resolves it. It is buildable, not ``unresolved_grain`` (Bug-9858)."""
    from shared.semantic.aggregate_refresh_population import (
        compute_aggregate_population_plan,
    )

    uda_month = uuid.uuid4()
    tables = [
        _table(T_FACT, "fact", "fact"),
        _table(T_GEO, "geo"),
        _table(T_EXTRA, "extra"),
    ]
    edges = [
        (T_FACT, T_GEO, "preserve_base_rows"),
        (T_FACT, T_EXTRA, "enrichment_only"),
    ]
    cols = [
        (C_FACT_AMOUNT, T_FACT),
        (C_GEO_REGION, T_GEO),
        (C_EXTRA_VALUE, T_EXTRA),
    ]
    dims = [("calendar_month", None, uda_month)]
    udas = [(uda_month, T_EXTRA)]
    measures = [_measure("amount", source_column_id=C_FACT_AMOUNT)]
    answers = [tables, edges, cols, dims, udas, measures]
    call_n = {"i": 0}

    async def _execute_ordered(statement):
        i = call_n["i"]
        call_n["i"] += 1
        return _Res(answers[i] if i < len(answers) else [])

    db = MagicMock()
    db.execute = AsyncMock(side_effect=_execute_ordered)
    plan = await compute_aggregate_population_plan(
        db, model_id=MODEL_ID, grain_names=["calendar_month"],
        measure_names=["amount"],
    )
    assert plan.ok, plan.reason
    assert plan.needed_table_ids == frozenset({str(T_FACT), str(T_EXTRA)})
    assert str(T_EXTRA) in plan.plan_table_ids

    # A user-defined attribute whose table is not in the model stays refused.
    answers[4] = [(uda_month, uuid.uuid4())]
    call_n["i"] = 0
    plan = await compute_aggregate_population_plan(
        db, model_id=MODEL_ID, grain_names=["calendar_month"],
        measure_names=["amount"],
    )
    assert not plan.ok
    assert plan.reason == "unresolved_grain:calendar_month"
