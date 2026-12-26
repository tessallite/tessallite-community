"""Bug-6242: calendar endpoints must FAIL LOUD (rollback + 500) when the
metadata auto-generation raises, instead of swallowing it and returning a
success response over a committed-but-half-built calendar.

These guard the endpoint boundary that originally failed — the swallow lived in
``calendar.py``, not in ``reconcile_generated_calendar_captions``. A revert to
``try/except: logger.warning`` around the hierarchy call would make these fail.
"""
from __future__ import annotations

from contextlib import nullcontext
from datetime import date
import types
import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException

from src.api.calendar import (
    _CALENDAR_DEFINITION_FIELDS,
    _generated_calendar_column_names,
    CalendarBindRequest,
    CalendarUndoRequest,
    auto_create_calendar,
    bind_calendar,
    undo_auto_created_calendar,
)
from shared.source_table_probe import SourceTableNotFoundError
from shared.semantic.calendar_dialects import emit_calendar_ddl
from shared.db.models import (
    CalendarHistoryProvenance,
    CalendarTable,
    Dimension,
    HierarchyDefinition,
    HierarchyLevel,
    Join,
    ModelColumn,
    ModelTable,
)
from shared.tests.scoped_records import scoped_scalar

from .conftest import async_gen_from, make_mock_db
from .result_fakes import FakeResult

pytestmark = pytest.mark.unit


def _body():
    return types.SimpleNamespace(
        dialect="postgresql",
        calendar_type="standard",
        date_column="date_key",
        year_column=None,
        half_column=None,
        quarter_column=None,
        month_column=None,
        week_column=None,
        day_column=None,
        table_name="dim_date",
        alias=None,
        display_name=None,
        fiscal_year_start_month=1,
        year_caption_column=None,
    )


def _discovered(calendar_type):
    """Schema discovery of the built table, with SQL Server's type names."""
    return AsyncMock(return_value={
        name: {"data_type": "varchar" if name == "year_label" else "int", "is_nullable": False}
        for name in _generated_calendar_column_names(calendar_type)
    })


def _history_calendar(calendar_id, source_id):
    return types.SimpleNamespace(**{
        **vars(_body()), "id": calendar_id, "data_source_id": source_id,
        "table_name": "public.dim_date", "autocreated": True, "retail_week_pattern": None,
    })


def _history_table(alias_id, model_id, calendar_id):
    return types.SimpleNamespace(
        id=alias_id, model_id=model_id, calendar_table_id=calendar_id,
        table_type="calendar", alias="calendar", display_name="Calendar",
    )


def _table_after_image(table):
    return {
        "id": str(table.id), "calendar_table_id": str(table.calendar_table_id),
        "table_type": table.table_type, "alias": table.alias, "display_name": table.display_name,
    }


@pytest.mark.asyncio
async def test_bind_calendar_fails_loud_and_rolls_back_on_hierarchy_error():
    db = make_mock_db()
    db.rollback = AsyncMock()
    db.refresh = AsyncMock()

    source = types.SimpleNamespace(id=uuid.uuid4())
    connection = types.SimpleNamespace(connection_type="postgresql", config={})
    alias_mt = types.SimpleNamespace(id=uuid.uuid4())

    with (
        patch("src.api.calendar._extract_bearer", return_value="tok"),
        patch("src.api.calendar.get_tenant_db", async_gen_from(db)),
        patch("src.api.calendar.ensure_model_in_project", new=AsyncMock()),
        patch(
            "src.api.calendar._load_source_with_connection",
            new=AsyncMock(return_value=(source, connection)),
        ),
        patch("src.api.calendar._verify_table_exists", new=AsyncMock()),
        patch("src.api.calendar._verify_calendar_columns", new=AsyncMock()),
        patch(
            "src.api.calendar.qualify_physical_name",
            return_value="public.dim_date",
        ),
        patch(
            "src.api.calendar._create_calendar_alias",
            new=AsyncMock(return_value=alias_mt),
        ),
        patch(
            "src.api.calendar.reconcile_generated_calendar_captions",
            new=AsyncMock(side_effect=RuntimeError("hierarchy boom")),
        ),
    ):
        with pytest.raises(HTTPException) as exc:
            await bind_calendar(
                request=MagicMock(),
                project_id=uuid.uuid4(),
                model_id=uuid.uuid4(),
                source_id=source.id,
                body=_body(),
                current_user=types.SimpleNamespace(tenant_id="t1"),
            )

    # Fail-loud: the failure surfaces as a 500 (not a 200 success).
    assert exc.value.status_code == 500
    assert "metadata" in str(exc.value.detail).lower()
    # Atomic: the calendar changes are rolled back, never committed.
    db.rollback.assert_awaited_once()
    db.commit.assert_not_awaited()


@pytest.mark.asyncio
async def test_auto_create_calendar_fails_loud_and_rolls_back_on_hierarchy_error():
    """The sibling auto-create/Generate endpoint has its own independent
    fail-loud block; a revert of only that block to a swallow must be caught
    here just as the bind path is."""
    from src.api.calendar import auto_create_calendar

    db = make_mock_db()
    db.rollback = AsyncMock()
    db.refresh = AsyncMock()

    # An empty model has no existing calendar or calendar dependencies.
    # Invalidation truth is covered by the real-Postgres lifecycle suite.
    db.execute = AsyncMock(return_value=FakeResult([]))

    source = types.SimpleNamespace(id=uuid.uuid4())
    connection = types.SimpleNamespace(
        connection_type="postgresql",
        config={"host": "source", "port": 5432, "database": "calendar", "write_access": True},
    )

    auto_body = types.SimpleNamespace(
        confirm_rebuild=False,
        table_name="dim_date",
        start_date=date(2020, 1, 1),
        end_date=date(2020, 12, 31),
        fiscal_year_start_month=1,
        calendar_type="standard",
        alias=None,
        display_name=None,
    )

    with (
        patch("src.api.calendar.get_tenant_db", async_gen_from(db)),
        patch("src.api.calendar.ensure_model_in_project", new=AsyncMock()),
        patch(
            "src.api.calendar._load_source_with_connection",
            new=AsyncMock(return_value=(source, connection)),
        ),
        patch("src.api.calendar._normalise_dialect", return_value="postgresql"),
        patch("src.api.calendar.physical_table_storage_key", new=AsyncMock(return_value=("source", "public.dim_date"))),
        patch("src.api.calendar.DDL_CAPABLE_CONNECTORS", {"postgresql"}),
        patch("src.api.calendar.verify_source_table_exists", new=AsyncMock(side_effect=SourceTableNotFoundError("public.dim_date"))),
        patch(
            "src.api.calendar.qualify_physical_name",
            return_value="public.dim_date",
        ),
        patch(
            "src.api.calendar.emit_calendar_ddl",
            return_value="CREATE TABLE public.dim_date AS SELECT 1",
        ),
        patch("src.api.calendar._execute_ddl", new=AsyncMock()) as exec_ddl,
        patch(
            "src.api.calendar._create_calendar_alias",
            new=AsyncMock(return_value=types.SimpleNamespace(id=uuid.uuid4())),
        ),
        patch(
            "src.api.calendar.reconcile_generated_calendar_captions",
            new=AsyncMock(side_effect=RuntimeError("hierarchy boom")),
        ),
    ):
        with pytest.raises(HTTPException) as exc:
            await auto_create_calendar(
                project_id=uuid.uuid4(),
                model_id=uuid.uuid4(),
                source_id=source.id,
                body=auto_body,
                current_user=types.SimpleNamespace(tenant_id="t1"),
            )

    assert exc.value.status_code == 500
    assert "metadata" in str(exc.value.detail).lower()
    db.rollback.assert_awaited_once()
    db.commit.assert_not_awaited()
    # F-016-01 / Bug-13236: the check phase runs the metadata work first, so a
    # hierarchy failure stops Generate before any source change.
    exec_ddl.assert_not_awaited()
    assert "no changes were made to the source or model" in str(exc.value.detail)


@pytest.mark.asyncio
@pytest.mark.parametrize("dialect", ["postgresql", "sqlserver"])
async def test_auto_create_calendar_missing_probe_builds_without_drop_or_model_lock(dialect):
    """Bug-13236 (owner design 2026-11-07): the metadata change is checked under
    the model lock and rolled back, the table is built (DDL, then the fill) without the
    model lock, and only then is the change applied under the lock and
    committed. A missing probe result must create without DROP and fail if the
    table appeared meanwhile. F-016-01 still holds: any refusal comes first."""
    from src.api.calendar import auto_create_calendar

    call_order: list[str] = []

    db = make_mock_db()
    db.rollback = AsyncMock(side_effect=lambda: call_order.append("end"))
    db.refresh = AsyncMock()

    async def _commit():
        call_order.append("commit")
    db.commit = AsyncMock(side_effect=_commit)

    db.execute = AsyncMock(return_value=FakeResult([]))

    async def get(entity, row_id):
        return next((
            row for (row,), _ in db.add.call_args_list
            if isinstance(row, entity) and row.id == row_id
        ), None)

    db.get = AsyncMock(side_effect=get)

    source = types.SimpleNamespace(id=uuid.uuid4())
    connection = types.SimpleNamespace(
        connection_type=dialect,
        config={"host": "source", "port": 5432, "database": "calendar", "write_access": True},
    )
    auto_body = types.SimpleNamespace(
        confirm_rebuild=False,
        table_name="dim_date", start_date=date(2020, 1, 1), end_date=date(2020, 12, 31),
        fiscal_year_start_month=1, calendar_type="standard",
        alias=None, display_name=None,
    )

    async def _ddl(_connection, script, _db, **_kwargs):
        scripts.append(script)
        if script.lstrip().startswith("CREATE") and "ON CONFLICT" in script:
            call_order.append("build")
        else:
            call_order.append("fill" if "MERGE INTO" in script else "create")

    async def _lock(*a, **k):
        call_order.append("lock")

    async def _hier(*a, **k):
        call_order.append("hierarchy")
        return (0, [], [])

    scripts: list[str] = []
    emitted_scripts: list[str] = []

    def _emit(*args, **kwargs):
        ddl = emit_calendar_ddl(*args, **kwargs)
        emitted_scripts.append(ddl)
        return ddl

    with (
        patch("src.api.calendar.get_tenant_db", async_gen_from(db)),
        patch("src.api.calendar.calendar_storage_guard_db", return_value=nullcontext(make_mock_db())),
        patch("src.api.calendar.ensure_model_in_project", new=AsyncMock()),
        patch(
            "src.api.calendar._load_source_with_connection",
            new=AsyncMock(return_value=(source, connection)),
        ),
        patch("src.api.calendar._normalise_dialect", return_value=dialect),
        patch("src.api.calendar.physical_table_storage_key", new=AsyncMock(return_value=("source", "public.dim_date"))),
        patch("src.api.calendar.DDL_CAPABLE_CONNECTORS", {dialect}),
        patch("src.api.calendar.verify_source_table_exists", new=AsyncMock(side_effect=SourceTableNotFoundError("public.dim_date"))),
        patch("src.api.calendar.qualify_physical_name", return_value="public.dim_date"),
        patch("src.api.calendar.emit_calendar_ddl", side_effect=_emit) as emitted_ddl,
        patch("src.api.calendar._execute_ddl", new=AsyncMock(side_effect=_ddl)),
        patch("src.api.calendar.forward_user_token", return_value="tok"),
        patch("src.api.calendar._discover_calendar_columns", new=_discovered("standard")),
        patch("src.api.calendar.acquire_model_definition_lock", new=AsyncMock(side_effect=_lock)),
        patch(
            "src.api.calendar._create_calendar_alias",
            new=AsyncMock(return_value=types.SimpleNamespace(id=uuid.uuid4())),
        ),
        patch(
            "src.api.calendar.reconcile_generated_calendar_captions",
            new=AsyncMock(side_effect=_hier),
        ),
        patch(
            "src.api.calendar.CalendarTableResponse.model_validate",
            return_value=types.SimpleNamespace(auto_created_aliases=[]),
        ),
    ):
        await auto_create_calendar(
            project_id=uuid.uuid4(),
            model_id=uuid.uuid4(),
            source_id=source.id,
            body=auto_body,
            current_user=types.SimpleNamespace(tenant_id="t1"),
        )

    # The check phase runs the metadata work (and every refusal), ends its
    # transaction before the source build.
    # The attach phase repeats the metadata work under the model lock and commits.
    source_calls = ["build"] if dialect == "postgresql" else ["create", "fill"]
    assert call_order == ["lock", "hierarchy", "end", *source_calls, "lock", "hierarchy", "commit"]
    assert emitted_ddl.call_count == 2
    assert all(call.kwargs["replace_existing"] is False for call in emitted_ddl.call_args_list)
    assert all("DROP TABLE" not in ddl.upper() for ddl in emitted_scripts)
    assert all("DROP TABLE" not in script.upper() for script in scripts)
    assert all("IF NOT EXISTS" not in ddl.upper() for ddl in emitted_scripts)
    assert all("IF NOT EXISTS" not in script.upper() for script in scripts)
    if dialect == "sqlserver":
        assert "INTO [PUBLIC].[DIM_DATE]" in emitted_scripts[0].upper()
        assert "INTO [PUBLIC].[DIM_DATE]" in scripts[0].upper()
    else:
        assert scripts[0].lstrip().upper().startswith("CREATE TABLE")


@pytest.mark.asyncio
async def test_legacy_history_without_ownership_refuses_without_source_ddl():
    """Incomplete pre-ownership history cannot authorize a destructive fallback."""
    db = make_mock_db()
    model_id, source_id, calendar_id, token = (uuid.uuid4() for _ in range(4))
    cal = _history_calendar(calendar_id, source_id)
    provenance = CalendarHistoryProvenance(
        token=token, model_id=model_id, data_source_id=source_id,
        calendar_id=calendar_id, physical_table="public.dim_date",
        generated_metadata={
            "auto_created_aliases": ["calendar"],
            "calendar_after": {name: getattr(cal, name) for name in _CALENDAR_DEFINITION_FIELDS},
        },
    )
    db.get = AsyncMock(side_effect=lambda cls, value: cal if cls is CalendarTable else None)
    db.execute = AsyncMock(side_effect=[
        types.SimpleNamespace(scalar_one_or_none=lambda: provenance),
        types.SimpleNamespace(scalar_one_or_none=lambda: token),
    ])
    with (
        patch("src.api.calendar.get_tenant_db", async_gen_from(db)),
        patch("src.api.calendar.ensure_model_in_project", new=AsyncMock()),
        patch("src.api.calendar.acquire_model_definition_lock", new=AsyncMock()),
        patch("src.api.calendar._load_source_with_connection", new=AsyncMock(return_value=(
            types.SimpleNamespace(id=source_id, config={}, default_schema="public"),
            types.SimpleNamespace(connection_type="postgresql", config={}),
        ))),
        patch("src.api.calendar._execute_ddl", new=AsyncMock()) as execute_ddl,
    ):
        with pytest.raises(HTTPException) as refused:
            await undo_auto_created_calendar(
                project_id=uuid.uuid4(), model_id=model_id, source_id=source_id,
                calendar_id=calendar_id,
                body=CalendarUndoRequest(history_provenance=str(token)),
                current_user=types.SimpleNamespace(tenant_id="t1"),
            )
    assert refused.value.status_code == 409
    assert "ownership provenance is incomplete" in refused.value.detail
    db.delete.assert_not_awaited()
    db.commit.assert_not_awaited()
    execute_ddl.assert_not_awaited()


@pytest.mark.asyncio
async def test_l13_r1_f4_exact_history_refuses_a_user_join_without_deleting_it():
    """Owned-ID history must not turn a later user join into an undo casualty."""
    model_id, source_id, calendar_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    token = uuid.uuid4()
    alias_id, owned_join_id, user_join_id = (uuid.uuid4() for _ in range(3))
    cal = _history_calendar(calendar_id, source_id)
    alias = _history_table(alias_id, model_id, calendar_id)
    provenance = CalendarHistoryProvenance(
        token=token,
        model_id=model_id,
        data_source_id=source_id,
        calendar_id=calendar_id,
        physical_table="public.dim_date",
        generated_metadata={
            "calendar_created": True,
            "calendar_after": {name: getattr(cal, name) for name in _CALENDAR_DEFINITION_FIELDS},
            "model_tables_after": [_table_after_image(alias)],
            "generated_model_table_ids": [str(alias_id)],
            "generated_hierarchy_ids": [],
            "generated_join_ids": [str(owned_join_id)],
            "generated_uda_ids": [],
            "generated_dimension_ids": [],
            "reused_model_tables": [],
        },
    )
    user_join = types.SimpleNamespace(
        id=user_join_id,
        left_table_id=alias_id,
        right_table_id=uuid.uuid4(),
    )
    db = make_mock_db()
    db.get = AsyncMock(side_effect=lambda cls, value: cal if cls is CalendarTable else None)
    db.execute = AsyncMock(side_effect=[
        types.SimpleNamespace(scalar_one_or_none=lambda: provenance),
        types.SimpleNamespace(scalar_one_or_none=lambda: token),
        types.SimpleNamespace(scalars=lambda: types.SimpleNamespace(all=lambda: [alias])),
        types.SimpleNamespace(scalars=lambda: types.SimpleNamespace(all=lambda: [alias])),
        types.SimpleNamespace(scalars=lambda: types.SimpleNamespace(all=lambda: [user_join])),
    ])
    db.delete = AsyncMock()
    db.commit = AsyncMock()
    with (
        patch("src.api.calendar.get_tenant_db", async_gen_from(db)),
        patch("src.api.calendar.ensure_model_in_project", new=AsyncMock()),
        patch("src.api.calendar.acquire_model_definition_lock", new=AsyncMock()),
        patch(
            "src.api.calendar._load_source_with_connection",
            new=AsyncMock(return_value=(types.SimpleNamespace(id=source_id, config={}, default_schema="public"), types.SimpleNamespace(connection_type="postgresql", config={}))),
        ),
    ):
        with pytest.raises(HTTPException) as exc:
            await undo_auto_created_calendar(
                project_id=uuid.uuid4(),
                model_id=model_id,
                source_id=source_id,
                calendar_id=calendar_id,
                body=CalendarUndoRequest(history_provenance=str(token)),
                current_user=types.SimpleNamespace(tenant_id="t1"),
            )

    assert exc.value.status_code == 409
    db.delete.assert_not_awaited()
    db.commit.assert_not_awaited()


class _CalendarStateResult:
    def __init__(self, rows: list[object], scalar: object | None = None) -> None:
        self._rows = rows
        self._scalar = scalar

    def scalars(self):
        return _CalendarStateScalars(self._rows)

    def all(self):
        return list(self._rows)

    def scalar_one_or_none(self):
        return self._rows[0] if self._rows else None

    def scalar(self):
        return self._scalar if self._scalar is not None else len(self._rows)

    def first(self):
        return self._rows[0] if self._rows else None


class _CalendarStateScalars:
    """Separate SQLAlchemy ``ScalarResult`` view for calendar-state rows."""

    def __init__(self, rows: list[object]) -> None:
        self._rows = rows

    def all(self):
        return list(self._rows)

    def __iter__(self):
        return iter(self._rows)


class _CalendarStateDb:
    """Small behavior-faithful tenant DB for TP-9487-02's real mutators."""

    def __init__(self, *, calendar, tables, columns, hierarchy, levels, dimension, join):
        self.info = {"tenant_id": "tenant-a"}
        self.calendar = calendar
        self.tables = list(tables)
        self.columns = list(columns)
        self.hierarchies = [hierarchy]
        self.levels = list(levels)
        self.dimensions = [dimension]
        self.joins = [join]
        self.provenance = None
        self.commit_count = 0
        self.scalar = scoped_scalar(self)

    async def execute(self, statement):
        entity = next(
            (item.get("entity") for item in statement.column_descriptions if item.get("entity")),
            None,
        )
        sql = str(statement).lower()
        params = statement.compile().params
        projection = statement.column_descriptions[0].get("name")
        if entity is HierarchyDefinition and " is null" in sql:
            return _CalendarStateResult([])
        if "count(" in sql:
            if "model_tables" in sql:
                return _CalendarStateResult([], scalar=len(self.tables))
            return _CalendarStateResult([], scalar=0)
        if entity is CalendarTable:
            return _CalendarStateResult([self.calendar])
        if entity is CalendarHistoryProvenance:
            rows = [self.provenance] if self.provenance else []
            return _CalendarStateResult([row.token for row in rows] if projection == "token" else rows)
        if entity is ModelTable:
            rows = self.tables
            if "calendar_table_id_1" in params:
                rows = [row for row in rows if row.calendar_table_id == params["calendar_table_id_1"]]
            if isinstance(params.get("id_1"), list):
                rows = sorted((row for row in rows if row.id in params["id_1"]), key=lambda row: row.id)
            return _CalendarStateResult([row.id for row in rows] if projection == "id" else rows)
        if entity is ModelColumn:
            rows = self.columns
            if "calendar_table_id_1" in params:
                # Columns joined to the model's aliases of one calendar.
                table_ids = {
                    table.id for table in self.tables
                    if table.calendar_table_id == params["calendar_table_id_1"]
                    and table.model_id == params.get("model_id_1", table.model_id)
                }
                rows = [row for row in rows if row.model_table_id in table_ids]
            if "model_table_id_1" in params:
                rows = [row for row in rows if row.model_table_id == params["model_table_id_1"]]
            if "column_name_1" in params:
                wanted = params["column_name_1"]
                if isinstance(wanted, str):
                    rows = [row for row in rows if row.column_name == wanted]
                elif "column_name not in" in sql:
                    rows = [row for row in rows if row.column_name not in wanted]
                else:
                    rows = [row for row in rows if row.column_name in wanted]
            if "drift_removed is false" in sql:
                rows = [row for row in rows if not getattr(row, "drift_removed", False)]
            return _CalendarStateResult([row.column_name for row in rows] if projection == "column_name" else rows)
        if entity is HierarchyDefinition:
            return _CalendarStateResult(self.hierarchies)
        if entity is HierarchyLevel:
            return _CalendarStateResult(self.levels)
        if entity is Dimension:
            if " is null" in sql:
                return _CalendarStateResult([])
            return _CalendarStateResult(self.dimensions)
        if entity is Join:
            return _CalendarStateResult(self.joins)
        return _CalendarStateResult([])

    async def scalars(self, statement):
        return (await self.execute(statement)).scalars()

    async def get(self, entity, object_id):
        values = {
            CalendarTable: [self.calendar],
            ModelTable: self.tables,
            ModelColumn: self.columns,
            HierarchyDefinition: self.hierarchies,
            HierarchyLevel: self.levels,
            Dimension: self.dimensions,
            CalendarHistoryProvenance: [self.provenance] if self.provenance else [],
        }.get(entity, [])
        return next((item for item in values if item is not None and item.id == object_id), None)

    def add(self, value):
        if getattr(value, "id", None) is None:
            value.id = uuid.uuid4()
        name = value.__class__.__name__
        if name == "CalendarHistoryProvenance":
            self.provenance = value
        elif name == "ModelColumn":
            self.columns.append(value)

    async def delete(self, value):
        for collection in (self.tables, self.columns, self.hierarchies, self.levels, self.dimensions, self.joins):
            if value in collection:
                collection.remove(value)

    async def flush(self):
        return None

    async def commit(self):
        self.commit_count += 1

    async def rollback(self):
        return None

    async def refresh(self, _value):
        return None


@pytest.mark.asyncio
async def test_existing_calendar_undo_refuses_without_prior_physical_image():
    """A bound calendar without a prior source image cannot be metadata-undone."""
    model_id, source_id, calendar_id = (uuid.uuid4() for _ in range(3))
    fact_table_id, fact_date_id = uuid.uuid4(), uuid.uuid4()
    spine_id, companion_id = uuid.uuid4(), uuid.uuid4()
    spine_date_id, spine_year_id, spine_month_id = (uuid.uuid4() for _ in range(3))
    companion_date_id, companion_year_id, companion_month_id = (uuid.uuid4() for _ in range(3))
    hierarchy_id, year_level_id, month_level_id = (uuid.uuid4() for _ in range(3))
    dimension_id, join_id = uuid.uuid4(), uuid.uuid4()
    legacy_year_id, legacy_month_id = uuid.uuid4(), uuid.uuid4()
    source = types.SimpleNamespace(id=source_id, config={}, default_schema="public")
    connection = types.SimpleNamespace(
        connection_type="postgresql",
        config={"host": "source", "port": 5432, "database": "calendar", "write_access": True},
    )
    calendar = types.SimpleNamespace(
        id=calendar_id, data_source_id=source_id, table_name="public.dim_date",
        dialect="postgresql", calendar_type="fiscal", date_column="date_key",
        year_column="year_no", half_column=None, quarter_column=None,
        month_column="month_no", week_column=None, day_column=None,
        autocreated=False, fiscal_year_start_month=4, year_caption_column=None,
        retail_week_pattern=None,
    )

    def table(table_id, table_type, alias):
        return types.SimpleNamespace(
            id=table_id, model_id=model_id, source_id=source_id, alias_of_table_id=None,
            calendar_table_id=calendar_id, table_type=table_type,
            physical_name="public.dim_date", alias=alias, display_name=alias,
        )

    spine = table(spine_id, "calendar", "calendar")
    companion = table(companion_id, "dim_detail", "order_date_calendar")
    fact = types.SimpleNamespace(
        id=fact_table_id, model_id=model_id, source_id=source_id,
        calendar_table_id=None, table_type="fact", physical_name="public.orders",
        alias="orders", display_name="Orders",
    )

    def column(column_id, table_id, name, data_type):
        return types.SimpleNamespace(
            id=column_id, model_table_id=table_id, column_name=name,
            display_name=name.replace("_", " ").title(), description=None,
            is_hidden=False, hidden_reason=None, is_primary_key=False,
            data_type=data_type, is_nullable=False,
        )

    fact_date = column(fact_date_id, fact_table_id, "order_date", "date")
    spine_columns = [
        column(spine_date_id, spine_id, "date_key", "date"),
        column(spine_year_id, spine_id, "year_no", "integer"),
        column(spine_month_id, spine_id, "month_no", "integer"),
    ]
    companion_columns = [
        column(companion_date_id, companion_id, "date_key", "date"),
        column(companion_year_id, companion_id, "year_no", "integer"),
        column(companion_month_id, companion_id, "month_no", "integer"),
    ]
    hierarchy = types.SimpleNamespace(
        id=hierarchy_id, model_id=model_id, name="Order Date", type="date_embedded",
        calendar_type="fiscal", fiscal_year_start_month=4, date_config={
            "calendar_table_id": str(calendar_id),
            "source_attribute_id": str(fact_date_id),
        },
    )
    levels = [
        types.SimpleNamespace(
            id=year_level_id, hierarchy_id=hierarchy_id, name="Year", ordinal=0,
            key_attribute_id=companion_year_id, key_attribute_source="physical_column",
            time_unit="year",
        ),
        types.SimpleNamespace(
            id=month_level_id, hierarchy_id=hierarchy_id, name="Month", ordinal=1,
            key_attribute_id=companion_month_id, key_attribute_source="physical_column",
            time_unit="month",
        ),
    ]
    from src.api.hierarchies import _calendar_level_key
    hierarchy.date_config["generated_level_keys"] = [_calendar_level_key(level) for level in levels]
    dimension = types.SimpleNamespace(
        id=dimension_id, model_id=model_id, name="order_date_year", is_time_dim=True,
        source_column_id=companion_year_id,
        user_defined_attribute_id=None,
    )
    existing_join = types.SimpleNamespace(
        id=join_id, model_id=model_id, left_table_id=fact_table_id,
        right_table_id=companion_id, left_column_id=fact_date_id,
        right_column_id=companion_date_id,
    )
    db = _CalendarStateDb(
        calendar=calendar, tables=[fact, spine, companion],
        columns=[fact_date, *spine_columns, *companion_columns], hierarchy=hierarchy,
        levels=levels, dimension=dimension, join=existing_join,
    )

    def snapshot_generated_state():
        return {
            "calendar": tuple(
                getattr(calendar, field)
                for field in (
                    "dialect", "calendar_type", "date_column", "year_column",
                    "half_column", "quarter_column", "month_column", "week_column",
                    "day_column", "year_caption_column", "autocreated", "fiscal_year_start_month",
                )
            ),
            "year_label_columns": tuple(sorted(
                (str(item.model_table_id), item.column_name,
                 item.display_name, item.description, item.is_hidden, item.hidden_reason,
                 item.is_primary_key, item.data_type, item.is_nullable)
                for item in db.columns
                if item.column_name == "year_label"
            )),
            "dimension": (
                str(dimension.id), dimension.source_column_id and str(dimension.source_column_id),
                dimension.user_defined_attribute_id and str(dimension.user_defined_attribute_id),
            ),
            "hierarchy_levels": tuple(sorted(
                (str(item.id), str(item.key_attribute_id), item.key_attribute_source, item.time_unit)
                for item in db.levels
            )),
        }

    before = snapshot_generated_state()
    body = types.SimpleNamespace(
        confirm_rebuild=True,
        table_name="dim_date", start_date=date(2020, 1, 1), end_date=date(2020, 12, 31),
        fiscal_year_start_month=4, calendar_type="fiscal", alias=None, display_name=None,
    )
    with (
        patch("src.api.calendar.get_tenant_db", async_gen_from(db)),
        patch("src.api.calendar.calendar_storage_guard_db", return_value=nullcontext(make_mock_db())),
        patch("src.api.calendar.ensure_model_in_project", new=AsyncMock()),
        patch("src.api.calendar.acquire_model_definition_lock", new=AsyncMock()),
        patch("src.api.calendar._load_source_with_connection", new=AsyncMock(return_value=(source, connection))),
        patch("src.api.calendar._normalise_dialect", return_value="postgresql"),
        patch("src.api.calendar.physical_table_storage_key", new=AsyncMock(return_value=("source", "public.dim_date"))),
        patch("src.api.calendar.DDL_CAPABLE_CONNECTORS", {"postgresql"}),
        patch("src.api.calendar.verify_source_table_exists", new=AsyncMock(side_effect=SourceTableNotFoundError("public.dim_date"))),
        patch("src.api.calendar.qualify_physical_name", return_value="public.dim_date"),
        patch("src.api.calendar.emit_calendar_ddl", return_value="CREATE TABLE public.dim_date AS SELECT 1"),
        patch("src.api.calendar._execute_ddl", new_callable=AsyncMock) as execute_ddl,
        patch("src.api.calendar.forward_user_token", return_value="tok"),
        patch("src.api.calendar._discover_calendar_columns", new=_discovered(body.calendar_type)),
        patch("src.api.calendar._effective_year_label_format", new=AsyncMock(return_value="span_short")),
        patch("src.api.calendar._invalidate_time_grained_aggregates", new=AsyncMock()),
        # The fake session cannot answer the alias/period-column remap or the
        # dropped-column check; both are covered against real Postgres.
        patch("src.api.calendar._reconcile_calendar_remap", new=AsyncMock()),
        patch("src.api.calendar._refuse_dropped_column_references", new=AsyncMock()),
        patch("src.api.calendar.CalendarTableResponse.model_validate", return_value=types.SimpleNamespace()),
    ):
        await auto_create_calendar(
            project_id=uuid.uuid4(), model_id=model_id, source_id=source_id,
            body=body, current_user=types.SimpleNamespace(tenant_id="tenant-a"),
        )

    assert db.provenance is not None
    token = db.provenance.token
    generated = snapshot_generated_state()
    assert generated != before
    assert any(item.column_name == "year_label" for item in db.columns)
    # Bug-13053, Bug-17256: the model records each generated column as the source
    # spells it, so the next schema check cannot report a type change.
    assert next(item.data_type for item in db.columns if item.column_name == "year_label") == "varchar"
    # This unit fixture deliberately stubs hierarchy remapping; it must not
    # claim that the source/metadata inverse is complete for its bound table.
    assert generated["hierarchy_levels"] == before["hierarchy_levels"]
    assert generated["dimension"] == before["dimension"]
    assert db.provenance.generated_metadata["calendar_created"] is False
    assert db.provenance.generated_metadata["source_period_provenance"]["previous_period"] is None
    # The source receives the whole replacement in one transaction.
    execute_ddl.assert_awaited_once()
    script = execute_ddl.await_args.args[1]
    assert script.index("DROP TABLE") < script.index("CREATE TABLE") < script.index("INSERT INTO")

    with (
        patch("src.api.calendar.get_tenant_db", async_gen_from(db)),
        patch("src.api.calendar.ensure_model_in_project", new=AsyncMock()),
        patch("src.api.calendar.acquire_model_definition_lock", new=AsyncMock()),
        patch("src.api.calendar._load_source_with_connection", new=AsyncMock(return_value=(source, connection))),
    ):
        with pytest.raises(HTTPException) as refused:
            await undo_auto_created_calendar(
                project_id=uuid.uuid4(), model_id=model_id, source_id=source_id,
                calendar_id=calendar_id,
                body=CalendarUndoRequest(history_provenance=str(token)),
                current_user=types.SimpleNamespace(tenant_id="tenant-a"),
            )
    assert refused.value.status_code == 409
    assert "incompatible physical period rebuild" in refused.value.detail
    assert snapshot_generated_state() == generated
    assert db.provenance.calendar_id == calendar_id


@pytest.mark.asyncio
async def test_l13_r1_f4_exact_history_undo_deletes_owned_metadata_and_invalidates():
    """F4: undo removes generated aliases/joins/hierarchies and preserves source data."""
    model_id, source_id, calendar_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    token = uuid.uuid4()
    alias_id, hierarchy_id, join_id, dimension_id, uda_id = (
        uuid.uuid4() for _ in range(5)
    )
    cal = _history_calendar(calendar_id, source_id)
    alias = _history_table(alias_id, model_id, calendar_id)
    provenance = CalendarHistoryProvenance(
        token=token,
        model_id=model_id,
        data_source_id=source_id,
        calendar_id=calendar_id,
        physical_table="public.dim_date",
        generated_metadata={
            "calendar_created": True,
            "calendar_after": {name: getattr(cal, name) for name in _CALENDAR_DEFINITION_FIELDS},
            "model_tables_after": [_table_after_image(alias)],
            "generated_model_table_ids": [str(alias_id)],
            "generated_hierarchy_ids": [str(hierarchy_id)],
            "generated_join_ids": [str(join_id)],
            "generated_uda_ids": [str(uda_id)],
            "generated_dimension_ids": [str(dimension_id)],
            "reused_model_tables": [],
        },
    )
    owned_join = types.SimpleNamespace(
        id=join_id,
        left_table_id=alias_id,
        right_table_id=uuid.uuid4(),
    )
    hierarchy = types.SimpleNamespace(id=hierarchy_id, model_id=model_id)
    dimension = Dimension(id=dimension_id, model_id=model_id, name="order_year")
    db = make_mock_db()
    db.get = AsyncMock(side_effect=lambda cls, value: cal if cls is CalendarTable else None)
    db.execute = AsyncMock(side_effect=[
        types.SimpleNamespace(scalar_one_or_none=lambda: provenance),
        types.SimpleNamespace(scalar_one_or_none=lambda: token),
        types.SimpleNamespace(scalars=lambda: types.SimpleNamespace(all=lambda: [alias])),
        types.SimpleNamespace(scalars=lambda: types.SimpleNamespace(all=lambda: [alias])),
        types.SimpleNamespace(scalars=lambda: types.SimpleNamespace(all=lambda: [owned_join])),
        types.SimpleNamespace(scalars=lambda: types.SimpleNamespace(all=lambda: [])),
        types.SimpleNamespace(scalars=lambda: types.SimpleNamespace(all=lambda: [dimension])),
        FakeResult([(dimension_id, "order_year")]),  # The dimensions a persona filter could name.
        FakeResult(),  # No dependent personas.
        FakeResult(),  # No dependent aggregate grains.
        types.SimpleNamespace(scalars=lambda: types.SimpleNamespace(all=lambda: [hierarchy])),
        types.SimpleNamespace(scalar_one_or_none=lambda: token),
        types.SimpleNamespace(scalar_one_or_none=lambda: None),
        # Undo removed its generated alias; no linked table remains for Redo.
        types.SimpleNamespace(scalars=lambda: types.SimpleNamespace(all=lambda: [])),
        # No active history entry owns a surviving table after this Undo.
        types.SimpleNamespace(scalars=lambda: types.SimpleNamespace(all=lambda: [])),
    ])
    db.delete = AsyncMock()
    db.flush = AsyncMock()
    db.commit = AsyncMock()
    deleted: list[object] = []
    db.delete.side_effect = lambda obj: deleted.append(obj)
    invalidate = AsyncMock(return_value=1)
    delete_udas = AsyncMock(return_value=[uda_id])
    with (
        patch("src.api.calendar.get_tenant_db", async_gen_from(db)),
        patch("src.api.calendar.ensure_model_in_project", new=AsyncMock()),
        patch("src.api.calendar.acquire_model_definition_lock", new=AsyncMock()),
        patch(
            "src.api.calendar._load_source_with_connection",
            new=AsyncMock(return_value=(types.SimpleNamespace(id=source_id, config={}, default_schema="public"), types.SimpleNamespace(connection_type="postgresql", config={}))),
        ),
        patch("src.api.calendar._invalidate_time_grained_aggregates", new=invalidate),
        patch("src.api.calendar._delete_unreferenced_generated_udas", new=delete_udas),
        patch("src.api.calendar._execute_ddl", new=AsyncMock()) as execute_ddl,
    ):
        await undo_auto_created_calendar(
            project_id=uuid.uuid4(),
            model_id=model_id,
            source_id=source_id,
            calendar_id=calendar_id,
            body=CalendarUndoRequest(history_provenance=str(token)),
            current_user=types.SimpleNamespace(tenant_id="t1"),
        )

    assert {getattr(obj, "id", None) for obj in deleted} == {
        alias_id, hierarchy_id, join_id, dimension_id, calendar_id,
    }
    delete_udas.assert_awaited_once()
    assert delete_udas.await_args.kwargs["candidate_uda_ids"] == [uda_id]
    invalidate.assert_awaited_once_with(db, model_id=model_id, calendar_table_id=calendar_id)
    assert provenance.calendar_id is None
    assert provenance.generated_metadata["redo_state"]["model_tables"] == []
    db.commit.assert_awaited_once()
    execute_ddl.assert_not_awaited()


@pytest.mark.asyncio
async def test_history_undo_rejects_manual_calendar_without_mutation():
    """A client flow flag cannot authorize undo of a manually bound calendar."""
    db = make_mock_db()
    model_id, source_id, calendar_id, token = (uuid.uuid4() for _ in range(4))
    cal = types.SimpleNamespace(
        id=calendar_id, data_source_id=source_id,
        table_name="public.dim_date", autocreated=False,
    )
    provenance = CalendarHistoryProvenance(
        token=token, model_id=model_id, data_source_id=source_id,
        calendar_id=calendar_id, physical_table="public.dim_date",
        generated_metadata={},
    )
    result = types.SimpleNamespace(scalar_one_or_none=lambda: provenance)
    db.get = AsyncMock(side_effect=lambda cls, value: cal if cls is CalendarTable else None)
    db.execute = AsyncMock(return_value=result)
    with (
        patch("src.api.calendar.get_tenant_db", async_gen_from(db)),
        patch("src.api.calendar.ensure_model_in_project", new=AsyncMock()),
        patch("src.api.calendar.acquire_model_definition_lock", new=AsyncMock()),
        patch("src.api.calendar._load_source_with_connection", new=AsyncMock(return_value=(types.SimpleNamespace(id=source_id, config={}, default_schema="public"), types.SimpleNamespace(connection_type="postgresql", config={})))),
    ):
        with pytest.raises(HTTPException) as exc:
            await undo_auto_created_calendar(
                project_id=uuid.uuid4(), model_id=model_id, source_id=source_id,
                calendar_id=calendar_id,
                body=CalendarUndoRequest(history_provenance=str(token)),
                current_user=types.SimpleNamespace(tenant_id="t1"),
            )
    assert exc.value.status_code == 409
    db.delete.assert_not_awaited()
    db.commit.assert_not_awaited()


@pytest.mark.asyncio
async def test_history_redo_refuses_legacy_tokens_without_a_complete_definition():
    """Bug-12460: incomplete history cannot authorize replay of source semantics."""
    model_id, source_id = uuid.uuid4(), uuid.uuid4()
    token = uuid.uuid4()
    provenance = CalendarHistoryProvenance(
        token=token, model_id=model_id, data_source_id=source_id,
        calendar_id=None, physical_table="public.dim_date",
        generated_metadata={
            "dialect": "postgresql", "calendar_type": "standard",
            "date_column": "date_key", "year_column": None,
        },
    )
    db = make_mock_db()
    source = types.SimpleNamespace(id=source_id, config={}, default_schema="public")
    connection = types.SimpleNamespace(connection_type="postgresql", config={})
    existing_none = types.SimpleNamespace(scalar_one_or_none=lambda: None)
    alias_count_zero = types.SimpleNamespace(scalar=lambda: 0)
    db.execute = AsyncMock(side_effect=[
        types.SimpleNamespace(scalar_one_or_none=lambda: provenance),
        existing_none,
        alias_count_zero,
    ])
    db.get = AsyncMock(return_value=None)
    def _add(obj):
        if isinstance(obj, CalendarTable) and obj.id is None:
            obj.id = uuid.uuid4()
    db.add.side_effect = _add
    alias = types.SimpleNamespace(id=uuid.uuid4())
    with (
        patch("src.api.calendar._extract_bearer", return_value="tok"),
        patch("src.api.calendar.get_tenant_db", async_gen_from(db)),
        patch("src.api.calendar.ensure_model_in_project", new=AsyncMock()),
        patch("src.api.calendar.acquire_model_definition_lock", new=AsyncMock()),
        patch("src.api.calendar._load_source_with_connection", new=AsyncMock(return_value=(source, connection))),
        patch("src.api.calendar._verify_table_exists", new=AsyncMock()),
        patch("src.api.calendar._verify_calendar_columns", new=AsyncMock()),
        patch("src.api.calendar.qualify_physical_name", return_value="public.dim_date"),
        patch("src.api.calendar._create_calendar_alias", new=AsyncMock(return_value=alias)),
        patch("src.api.calendar.reconcile_generated_calendar_captions", new=AsyncMock(return_value=(0, [], ["calendar"]))),
        patch("src.api.calendar.CalendarTableResponse.model_validate", return_value=types.SimpleNamespace(auto_created_aliases=[])),
    ):
        from src.api.calendar import bind_calendar
        with pytest.raises(HTTPException) as refused:
            await bind_calendar(
                request=MagicMock(), project_id=uuid.uuid4(), model_id=model_id,
                source_id=source_id,
                body=CalendarBindRequest(
                    table_name="dim_date", dialect="postgresql", date_column="date_key",
                    calendar_type="standard", history_provenance=str(token),
                ),
                current_user=types.SimpleNamespace(tenant_id="t1"),
            )
    assert refused.value.status_code == 409
    assert "metadata mismatch" in refused.value.detail
    assert provenance.calendar_id is None
    db.add.assert_not_called()
    db.delete.assert_not_awaited()
    db.commit.assert_not_awaited()
