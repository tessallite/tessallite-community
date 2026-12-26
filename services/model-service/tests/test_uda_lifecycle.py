"""Hierarchy/UDA lifecycle tests (H10 — F-016-06, F-016-07).

F-016-06 / Bug-10638: a generated UDA's system-authored expression
(EXTRACT/CASE/FLOOR/CAST) passes the same function catalogue as a modeller's
expression, so it round-trips on a rename/description edit and a modeller can
write the same expressions.

F-016-07: deleting a hierarchy (or one of its levels) must not hard-delete a
level-key UDA that another hierarchy level still references.
"""
from __future__ import annotations

import types
import uuid

import pytest
from fastapi import HTTPException
from sqlglot import exp

from shared.semantic.expression_functions import parse_scalar_expression
from shared.semantic.uda_validation import validate_uda_ast
from src.api.hierarchies import _delete_unreferenced_generated_udas
from src.api._uda_refs import assert_uda_deletable

pytestmark = pytest.mark.unit


# ---------------------------------------------------------------------------
# F-016-06 — generated expressions round-trip the validator
# ---------------------------------------------------------------------------

def _table() -> types.SimpleNamespace:
    return types.SimpleNamespace(
        alias="payments",
        display_name="Payments",
        physical_name="public.payments",
    )


def _col(name: str) -> types.SimpleNamespace:
    return types.SimpleNamespace(id=uuid.uuid4(), column_name=name)


_COMPONENTS = ("year", "quarter", "month", "week", "half_year", "day")
_CALENDARS = (
    ("standard", None), ("fiscal", 4), ("iso_week", None), ("thai_buddhist", None),
)


@pytest.mark.parametrize("calendar,fys", _CALENDARS)
@pytest.mark.parametrize("component", _COMPONENTS)
def test_every_generated_date_expression_passes_the_editor_rule(calendar, fys, component):
    """Bug-10638: what the date-hierarchy generator writes is valid under the
    same rule a modeller's expression meets (one catalogue, no bypass)."""
    from src.api.hierarchies import _calendar_component_expression

    table = _table()
    cols = {"payment_date": _col("payment_date")}
    try:
        text = _calendar_component_expression(
            '"payment_date"', component, calendar_type=calendar,
            fiscal_year_start_month=fys,
        )
    except HTTPException:
        pytest.skip("component not generated for this calendar")
    result = validate_uda_ast(parse_scalar_expression(text), table=table, columns_by_name=cols)
    assert result.referenced_columns == ["payment_date"]


def test_modeller_can_write_extract():
    table = _table()
    cols = {"payment_date": _col("payment_date")}
    result = validate_uda_ast(
        parse_scalar_expression("EXTRACT(YEAR FROM payment_date) * 100 + EXTRACT(MONTH FROM payment_date)"),
        table=table, columns_by_name=cols,
    )
    assert result.referenced_columns == ["payment_date"]


def test_functions_outside_the_catalogue_are_still_refused():
    table = _table()
    cols = {"payment_date": _col("payment_date")}
    with pytest.raises(ValueError) as exc:
        validate_uda_ast(
            parse_scalar_expression("TO_CHAR(payment_date, 'YYYY-MM')"),
            table=table, columns_by_name=cols,
        )
    assert "Unsupported function" in str(exc.value)


def test_unknown_column_still_fails():
    """Column resolution still runs: an attribute cannot reference a column
    the table does not have."""
    table = _table()
    cols = {"payment_date": _col("payment_date")}
    ast = parse_scalar_expression("EXTRACT(YEAR FROM (nonexistent_col))")
    with pytest.raises(ValueError) as exc:
        validate_uda_ast(ast, table=table, columns_by_name=cols)
    assert "not found" in str(exc.value)


def test_subqueries_still_blocked():
    table = _table()
    cols = {"payment_date": _col("payment_date")}
    ast = parse_scalar_expression("(SELECT 1)")
    with pytest.raises(ValueError, match="Subqueries are not allowed"):
        validate_uda_ast(ast, table=table, columns_by_name=cols)


# ---------------------------------------------------------------------------
# F-016-07 — shared-UDA-aware deletion
# ---------------------------------------------------------------------------

class _Rows:
    def __init__(self, rows):
        self._rows = rows

    def fetchall(self):
        return list(self._rows)

    def scalars(self):
        return _Rows(self._rows)

    def all(self):
        return list(self._rows)


class _FakeDB:
    """Minimal async DB stub that answers the reference-scan SELECTs and records
    DELETEs. Reference state is supplied as id sets per producer; the helper's
    SELECTs are routed by the selected column's parent table/name."""

    def __init__(self, *, level_keys, level_attrs, measure_refs):
        self._level_keys = set(level_keys)
        self._level_attrs = set(level_attrs)
        self._measure_refs = set(measure_refs)
        self.deleted_dimensions: list[uuid.UUID] = []
        self.deleted_uda_refs: list[uuid.UUID] = []
        self.deleted_udas: list[uuid.UUID] = []

    async def scalar(self, _statement):
        # No candidate is used by another calculated field in these cases.
        return None

    async def execute(self, stmt):
        compiled = str(stmt)
        if stmt.is_select:
            # Identify which producer is being scanned by the FROM table name.
            if "hierarchy_levels" in compiled and "key_attribute_id" in compiled:
                return _Rows([(i,) for i in self._level_keys])
            if "hierarchy_level_attributes" in compiled:
                return _Rows([(i,) for i in self._level_attrs])
            if "measures" in compiled:
                return _Rows([(i,) for i in self._measure_refs])
            if "FROM user_defined_attributes" in compiled:
                # Every candidate belongs to the model in these cases.
                return _Rows(next(v for v in stmt.compile().params.values() if isinstance(v, list)))
            return _Rows([])
        # DELETE statements — record the target table.
        table_name = stmt.table.name
        if table_name == "dimensions":
            self.deleted_dimensions.append("dimensions")
        elif table_name == "user_defined_attribute_column_refs":
            self.deleted_uda_refs.append("refs")
        elif table_name == "user_defined_attributes":
            self.deleted_udas.append("udas")
        return _Rows([])


@pytest.mark.asyncio
async def test_shared_uda_is_kept_when_referenced_by_sibling_level():
    """A level-key UDA still keyed by another hierarchy's surviving level is not
    deleted (F-016-07 core repro)."""
    model_id = uuid.uuid4()
    shared = uuid.uuid4()
    orphan = uuid.uuid4()
    # After deleting hierarchy A, sibling hierarchy B still keys `shared`.
    db = _FakeDB(level_keys={shared}, level_attrs=set(), measure_refs=set())
    deleted = await _delete_unreferenced_generated_udas(
        db, model_id=model_id, candidate_uda_ids=[shared, orphan]
    )
    assert deleted == [orphan]
    assert db.deleted_udas == ["udas"]  # only the orphan batch
    assert db.deleted_dimensions == ["dimensions"]


@pytest.mark.asyncio
async def test_all_udas_deleted_when_unreferenced():
    model_id = uuid.uuid4()
    a = uuid.uuid4()
    b = uuid.uuid4()
    db = _FakeDB(level_keys=set(), level_attrs=set(), measure_refs=set())
    deleted = await _delete_unreferenced_generated_udas(
        db, model_id=model_id, candidate_uda_ids=[a, b]
    )
    assert set(deleted) == {a, b}
    assert db.deleted_udas == ["udas"]


@pytest.mark.asyncio
async def test_measure_reference_pins_uda():
    model_id = uuid.uuid4()
    pinned = uuid.uuid4()
    db = _FakeDB(level_keys=set(), level_attrs=set(), measure_refs={pinned})
    deleted = await _delete_unreferenced_generated_udas(
        db, model_id=model_id, candidate_uda_ids=[pinned]
    )
    assert deleted == []
    assert db.deleted_udas == []
    assert db.deleted_dimensions == []


@pytest.mark.asyncio
async def test_level_attribute_reference_pins_uda():
    model_id = uuid.uuid4()
    pinned = uuid.uuid4()
    db = _FakeDB(level_keys=set(), level_attrs={pinned}, measure_refs=set())
    deleted = await _delete_unreferenced_generated_udas(
        db, model_id=model_id, candidate_uda_ids=[pinned]
    )
    assert deleted == []


@pytest.mark.asyncio
async def test_empty_candidate_list_is_noop():
    db = _FakeDB(level_keys=set(), level_attrs=set(), measure_refs=set())
    deleted = await _delete_unreferenced_generated_udas(
        db, model_id=uuid.uuid4(), candidate_uda_ids=[]
    )
    assert deleted == []
    assert db.deleted_udas == []


# ---------------------------------------------------------------------------
# Bug-1505 / F-016-08 — single-UDA delete guard (table_attributes +
# user_defined_attributes both route through assert_uda_deletable)
# ---------------------------------------------------------------------------

class _RefScanDB:
    """Async DB stub for the assert_uda_deletable reference scan.

    Routes the four reference SELECTs by their compiled FROM/columns and
    returns name pairs so the helper can build its rejection message.
    """

    def __init__(self, *, dims=(), measures=(), level_keys=(), level_attrs=(),
                 udas=(), column_names=()):
        self._dims = list(dims)
        self._measures = list(measures)
        self._level_keys = list(level_keys)  # list of (hierarchy, level)
        self._level_attrs = list(level_attrs)  # list of (hierarchy, level)
        self._udas = list(udas)  # UDAs of one table (Bug-10639)
        self._column_names = list(column_names)

    async def get(self, _entity, entity_id):
        return next((u for u in self._udas if u.id == entity_id), None)

    async def execute(self, stmt):
        compiled = str(stmt)
        if "FROM user_defined_attributes" in compiled:
            return _Rows(self._udas)
        if "model_columns.column_name" in compiled:
            return _Rows(self._column_names)
        if "hierarchy_level_attributes" in compiled:
            return _Rows(self._level_attrs)
        if "hierarchy_levels" in compiled and "key_attribute_id" in compiled:
            return _Rows(self._level_keys)
        if "FROM measures" in compiled or "measures.name" in compiled:
            return _Rows([(m,) for m in self._measures])
        if "FROM dimensions" in compiled or "dimensions.name" in compiled:
            return _Rows([(d,) for d in self._dims])
        return _Rows([])


@pytest.mark.asyncio
async def test_delete_guard_rejects_hierarchy_level_keyed_uda():
    """A generated UDA that keys a hierarchy level cannot be deleted via the
    shared guard — the path the table-attributes Delete button reaches."""
    db = _RefScanDB(level_keys=[("Order Date", "Year")])
    with pytest.raises(HTTPException) as exc:
        await assert_uda_deletable(
            db, model_id=uuid.uuid4(), attribute_id=uuid.uuid4()
        )
    assert exc.value.status_code == 409
    assert "hierarchy levels (key)" in str(exc.value.detail)
    assert "Order Date.Year" in str(exc.value.detail)


@pytest.mark.asyncio
async def test_delete_guard_rejects_hierarchy_level_attribute_uda():
    """A UDA attached as a hierarchy-level display/filter attribute is pinned."""
    db = _RefScanDB(level_attrs=[("Order Date", "Month")])
    with pytest.raises(HTTPException) as exc:
        await assert_uda_deletable(
            db, model_id=uuid.uuid4(), attribute_id=uuid.uuid4()
        )
    assert exc.value.status_code == 409
    assert "hierarchy levels (attribute)" in str(exc.value.detail)


@pytest.mark.asyncio
async def test_delete_guard_rejects_dimension_or_measure_ref():
    """The pre-existing dimension/measure guard still rejects."""
    db = _RefScanDB(dims=["Customer"], measures=["Revenue"])
    with pytest.raises(HTTPException) as exc:
        await assert_uda_deletable(
            db, model_id=uuid.uuid4(), attribute_id=uuid.uuid4()
        )
    assert exc.value.status_code == 409
    assert "dimensions: Customer" in str(exc.value.detail)
    assert "measures: Revenue" in str(exc.value.detail)


@pytest.mark.asyncio
async def test_delete_guard_rejects_uda_used_by_another_uda():
    """Bug-10639: a UDA another UDA of the table uses by name is pinned; a
    physical column of the same name is not a reference."""
    table_id = uuid.uuid4()
    year = types.SimpleNamespace(
        id=uuid.uuid4(), table_id=table_id, name="d_year",
        expression="EXTRACT(YEAR FROM d)",
    )
    month = types.SimpleNamespace(
        id=uuid.uuid4(), table_id=table_id, name="d_month",
        expression="EXTRACT(MONTH FROM d)",
    )
    key = types.SimpleNamespace(
        id=uuid.uuid4(), table_id=table_id, name="d_year_month",
        expression="d_year * 100 + d_month",
    )
    db = _RefScanDB(udas=[year, month, key], column_names=["d"])
    with pytest.raises(HTTPException) as exc:
        await assert_uda_deletable(db, model_id=uuid.uuid4(), attribute_id=year.id)
    assert exc.value.status_code == 409
    assert "calculated attributes: d_year_month" in str(exc.value.detail)
    # Nothing uses the top-level attribute.
    await assert_uda_deletable(db, model_id=uuid.uuid4(), attribute_id=key.id)


@pytest.mark.asyncio
async def test_delete_guard_allows_unreferenced_uda():
    """An unreferenced UDA passes the guard with no exception."""
    db = _RefScanDB()
    # No raise == deletable.
    await assert_uda_deletable(db, model_id=uuid.uuid4(), attribute_id=uuid.uuid4())


@pytest.mark.asyncio
async def test_only_generated_attributes_are_cleanup_candidates():
    """Bug-10894: deleting a hierarchy cleans up the attributes the product
    generated for it, never a modeller's own calculated field that a level
    used as its key."""
    from types import SimpleNamespace

    from src.api.hierarchies import _collect_level_uda_ids

    generated, authored = uuid.uuid4(), uuid.uuid4()

    class _DB:
        async def execute(self, stmt):
            compiled = str(stmt)
            if "hierarchy_level_attributes" in compiled:
                return _Rows([])
            if "is_generated" in compiled:
                return _Rows([(generated,)])
            raise AssertionError(compiled)

    levels = [
        SimpleNamespace(id=uuid.uuid4(), key_attribute_id=generated, key_attribute_source="user_defined_attribute"),
        SimpleNamespace(id=uuid.uuid4(), key_attribute_id=authored, key_attribute_source="user_defined_attribute"),
    ]
    assert await _collect_level_uda_ids(_DB(), levels, model_id=uuid.uuid4()) == [generated]
