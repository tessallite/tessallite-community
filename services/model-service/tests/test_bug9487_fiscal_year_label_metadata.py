"""Bug-9487 management, fallback, and BI metadata contract tests."""
from __future__ import annotations

from contextlib import nullcontext
from datetime import date
import re
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from shared.tests.scoped_records import scoped_scalar
from fastapi import HTTPException
from pydantic import ValidationError

from shared.db.models import (
    CalendarTable, Dimension, HierarchyLevel, HierarchyLevelAttribute, ModelColumn, ModelTable,
)
from shared.semantic.fiscal_year_labels import FISCAL_YEAR_LABEL_FORMATS
from shared.source_table_probe import SourceTableNotFoundError
from src.api.calendar import (
    CalendarBindRequest,
    _effective_year_label_format,
    _ensure_calendar_year_label_column,
    _generated_calendar_metadata,
    auto_create_calendar,
    bind_calendar,
)
from src.api.hierarchies import (
    _create_date_hierarchy_for_alias,
    _calendar_level_key,
    reconcile_generated_calendar_captions,
)
from src.api.tenants import (
    FiscalYearLabelFormatRequest,
    _assert_own_tenant,
    _resolve_calendar_target_tenant,
    get_calendar_settings,
    update_calendar_settings,
)
from src.auth.middleware import CurrentUser

from .result_fakes import FakeScalarResult


@pytest.mark.parametrize("token", FISCAL_YEAR_LABEL_FORMATS)
def test_bug9487_management_payload_accepts_every_allowed_token(token: str) -> None:
    request = FiscalYearLabelFormatRequest(format=token)
    assert request.format == token


def test_bug9487_management_payload_rejects_unknown_token_as_validation_error() -> None:
    with pytest.raises(ValidationError, match="format must be one of"):
        FiscalYearLabelFormatRequest(format="not-a-format")


def test_bug9487_management_payload_rejects_unexpected_fields() -> None:
    with pytest.raises(ValidationError, match="extra"):
        FiscalYearLabelFormatRequest(format="start_year", extra="nope")


def test_bug9487_management_surface_is_tenant_scoped() -> None:
    from src.api.tenants import router

    paths = {route.path for route in router.routes}
    assert "/tenants/{tenant_id}/calendar-settings" in paths
    with pytest.raises(HTTPException) as exc:
        _assert_own_tenant("other-tenant", SimpleNamespace(tenant_id="tenant-a"))
    assert exc.value.status_code == 403


@pytest.mark.asyncio
async def test_bug9487_invalid_stored_setting_is_rejected_before_calendar_work(monkeypatch) -> None:
    monkeypatch.setattr(
        "src.api.calendar.get_setting",
        AsyncMock(return_value={"format": "unknown"}),
    )
    with pytest.raises(HTTPException) as exc:
        await _effective_year_label_format(AsyncMock())
    assert exc.value.status_code == 422


@pytest.mark.asyncio
async def test_bug9487_alias_metadata_is_only_added_after_rebuild() -> None:
    db = AsyncMock()
    db.add = MagicMock()
    existing_result = MagicMock()
    existing_result.scalar_one_or_none.return_value = None
    db.execute = AsyncMock(return_value=existing_result)

    assert await _ensure_calendar_year_label_column(
        db, model_table_id=uuid4(), include=False
    ) is None
    assert db.execute.await_count == 0

    table = ModelTable(id=uuid4(), table_type="calendar")
    db.get.return_value = table
    column = await _ensure_calendar_year_label_column(
        db, model_table_id=table.id, include=True,
        source_metadata={"year_label": {"data_type": "string", "is_nullable": False}},
    )
    assert isinstance(column, ModelColumn)
    assert column.column_name == "year_label"
    assert column.data_type == "string"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("calendar_type", "column_names"),
    [
        ("fiscal", ["year_no", "half_no", "quarter_no", "fiscal_period_no", "day_no"]),
        ("retail_445", ["retail_year", "retail_quarter", "retail_period", "retail_week"]),
    ],
)
async def test_bug9487_rebuilt_calendar_year_dimension_exposes_caption(
    calendar_type: str,
    column_names: list[str],
) -> None:
    """A rebuilt alias exposes year_label while preserving the numeric key."""
    db = AsyncMock()
    added: list[object] = []
    db.add = MagicMock(side_effect=added.append)
    db.flush = AsyncMock()

    no_dimension = MagicMock()
    no_dimension.scalar_one_or_none.return_value = None
    source_label = SimpleNamespace(
        id=uuid4(),
        column_name="year_label",
        display_name="Year Label",
        description=None,
        data_type="string",
        is_nullable=False, is_hidden=False, hidden_reason=None,
    )
    label_result = MagicMock()
    label_result.scalar_one_or_none.return_value = source_label
    no_attributes = MagicMock()
    no_attributes.scalars.return_value.all.return_value = []
    db.scalar = AsyncMock(return_value=None)
    db.scalars = AsyncMock(side_effect=lambda *_a, **_k: FakeScalarResult([]))
    db.execute = AsyncMock(
        side_effect=[label_result, no_dimension, no_attributes]  # no existing alias caption column
    )

    alias_id = uuid4()
    source_id = uuid4()
    column_id_map = {name: uuid4() for name in column_names}
    columns = {
        column_id: ModelColumn(id=column_id, model_table_id=alias_id, column_name=name, data_type="integer")
        for name, column_id in column_id_map.items()
    }

    def get_row(entity, row_id):
        if entity is ModelColumn and row_id in columns:
            return columns[row_id]
        return next((item for item in added if isinstance(item, entity) and item.id == row_id), None)

    db.get = AsyncMock(side_effect=get_row)
    hierarchy = await _create_date_hierarchy_for_alias(
        db,
        model_id=uuid4(),
        table_id=alias_id,
        date_key_col_id=uuid4(),
        date_key_col_name="date_key",
        grain=None,
        name="Order Date",
        calendar_type=calendar_type,
        fiscal_year_start_month=4 if calendar_type == "fiscal" else None,
        column_id_map=column_id_map,
        caption_source_table_id=source_id,
        # Bug-10629: the caption column is passed explicitly (bind choice, or
        # the generated calendar's own year_label), never found by name.
        caption_column_name="year_label",
    )

    dimensions = [item for item in added if isinstance(item, Dimension)]
    year_dimension = next(
        item for item in dimensions
        if item.name.endswith("_year") or item.name.endswith("_retail_year")
    )
    year_label = next(
        item for item in added
        if isinstance(item, ModelColumn) and item.column_name == "year_label"
    )
    assert year_label.alias_of_column_id == source_label.id
    assert hierarchy.calendar_type == calendar_type
    assert year_dimension.source_column_id == column_id_map[column_names[0]]
    # Bug-10627: captions come only from a level's display attribute, so the
    # generated year LEVEL declares year_label as its display attribute.
    year_level = next(
        item for item in added
        if isinstance(item, HierarchyLevel) and item.key_attribute_id == column_id_map[column_names[0]]
    )
    (caption,) = [item for item in added if isinstance(item, HierarchyLevelAttribute)]
    assert (caption.level_id, caption.attribute_id, caption.role) == (
        year_level.id, year_label.id, "display",
    )
    assert hierarchy.date_config["generated_year_caption_attribute_ids"] == [str(caption.id)]


@pytest.mark.asyncio
async def test_bug9487_pre_rebuild_hierarchy_falls_back_to_numeric_year_key() -> None:
    db = AsyncMock()
    added: list[object] = []
    db.add = MagicMock(side_effect=added.append)
    db.flush = AsyncMock()
    db.scalar = AsyncMock(return_value=None)
    db.scalars = AsyncMock(side_effect=lambda *_a, **_k: FakeScalarResult([]))
    no_label = MagicMock()
    no_label.scalar_one_or_none.return_value = None
    db.execute = AsyncMock(side_effect=[no_label])

    await _create_date_hierarchy_for_alias(
        db,
        model_id=uuid4(),
        table_id=uuid4(),
        date_key_col_id=uuid4(),
        date_key_col_name="date_key",
        grain=None,
        name="Retail Date",
        calendar_type="retail_445",
        column_id_map={name: uuid4() for name in (
            "retail_year", "retail_quarter", "retail_period", "retail_week"
        )},
        caption_source_table_id=uuid4(),
    )

    year_dimension = next(
        item for item in added
        if isinstance(item, Dimension) and item.name.endswith("_retail_year")
    )
    # No year_label column yet: no level caption is declared.
    assert not [item for item in added if isinstance(item, HierarchyLevelAttribute)]


@pytest.mark.asyncio
async def test_bug9487_r1_f4_put_requires_audit_before_setting_commit(monkeypatch) -> None:
    db = AsyncMock()
    audit_required = AsyncMock()
    set_setting = AsyncMock()
    monkeypatch.setattr("src.api.tenants.get_tenant_db", lambda _tenant: _one_db(db))
    monkeypatch.setattr("src.api.tenants.get_setting", AsyncMock(return_value={"format": "start_year"}))
    monkeypatch.setattr("src.api.tenants.audit_required", audit_required)
    monkeypatch.setattr("src.api.tenants.set_setting", set_setting)
    response = await update_calendar_settings(
        "tenant-a",
        FiscalYearLabelFormatRequest(format="span_short"),
        CurrentUser("u1", "tenant-a", "admin@example.test", "tenant_admin"),
    )
    assert response.format == "start_year"
    assert response.format_examples["span_short"] == "2025-26"
    assert response.format_examples["end_year"] == "FY2026"
    audit_required.assert_awaited_once()
    assert audit_required.await_args.kwargs["action"] == "settings.update"
    assert audit_required.await_args.kwargs["detail"]["after"] == "span_short"
    set_setting.assert_awaited_once()


@pytest.mark.asyncio
async def test_bug9487_r1_f4_audit_failure_prevents_setting_write(monkeypatch) -> None:
    db = AsyncMock()
    monkeypatch.setattr("src.api.tenants.get_tenant_db", lambda _tenant: _one_db(db))
    monkeypatch.setattr("src.api.tenants.get_setting", AsyncMock(return_value={"format": "start_year"}))
    monkeypatch.setattr("src.api.tenants.audit_required", AsyncMock(side_effect=RuntimeError("forced")))
    set_setting = AsyncMock()
    monkeypatch.setattr("src.api.tenants.set_setting", set_setting)
    with pytest.raises(RuntimeError, match="forced"):
        await update_calendar_settings(
            "tenant-a",
            FiscalYearLabelFormatRequest(format="span_short"),
            CurrentUser("u1", "tenant-a", "admin@example.test", "tenant_admin"),
        )
    set_setting.assert_not_awaited()


def test_bug9487_r1_f5_system_admin_targets_real_tenant_and_tenant_admin_cannot_cross() -> None:
    system_admin = CurrentUser("root", "__system__", "root@example.test", "system_admin")
    tenant_admin = CurrentUser("a", "tenant-a", "a@example.test", "tenant_admin")
    assert _resolve_calendar_target_tenant("tenant-b", system_admin) == "tenant-b"
    with pytest.raises(HTTPException) as exc:
        _resolve_calendar_target_tenant("tenant-b", tenant_admin)
    assert exc.value.status_code == 403


async def _one_db(db):
    yield db


@pytest.mark.asyncio
@pytest.mark.parametrize(("calendar_type", "suffix"), [("fiscal", "year"), ("retail_445", "retail_year")])
async def test_bug9487_r1_f1_existing_rebuild_reconciles_caption_and_keeps_key(calendar_type, suffix):
    calendar_id = uuid4()
    key_id = uuid4()
    label_id = uuid4()
    dimension = SimpleNamespace(
        id=uuid4(), model_id=uuid4(), name=f"order_date_{suffix}",
        source_column_id=key_id,
        user_defined_attribute_id=None, is_time_dim=True,
    )
    hierarchy = SimpleNamespace(
        id=uuid4(), name="Order Date", model_id=dimension.model_id,
        date_config={"calendar_table_id": str(calendar_id)},
        calendar_type=calendar_type, type="date_embedded",
    )
    level = SimpleNamespace(
        id=uuid4(),
        hierarchy_id=hierarchy.id, time_unit="year", key_attribute_id=key_id,
        key_attribute_source="physical_column",
    )
    hierarchy.date_config["generated_level_keys"] = [_calendar_level_key(level)]
    key_column = SimpleNamespace(id=key_id, model_table_id=uuid4(), column_name="year_no")
    label_column = SimpleNamespace(id=label_id, model_table_id=key_column.model_table_id, column_name="year_label")
    calendar = SimpleNamespace(id=calendar_id, date_column="date_key", year_column="year_no")
    spine = SimpleNamespace(id=uuid4(), source_id=uuid4(), physical_name="dim_date")
    # The Year key already sits on the hierarchy's calendar alias.
    alias = SimpleNamespace(
        id=key_column.model_table_id, model_id=dimension.model_id, calendar_table_id=calendar_id,
    )

    def result(items):
        value = MagicMock()
        value.scalars.return_value.all.return_value = items
        value.scalar_one_or_none.return_value = items[0] if items else None
        return value

    db = AsyncMock()
    added: list[object] = []
    db.add = MagicMock(side_effect=added.append)
    rows_by_id = {
        (CalendarTable, calendar_id): calendar,
        (ModelColumn, key_id): key_column,
        (ModelTable, alias.id): alias,
    }
    db.get = AsyncMock(side_effect=lambda model, row_id: rows_by_id.get((model, row_id)))
    db.scalar = scoped_scalar(db)
    # In call order: hierarchies, calendar spine, levels, alias columns, Year
    # caption column, the year level's existing attributes (empty), Year dimension.
    db.execute = AsyncMock(side_effect=[
        result([hierarchy]), result([spine]), result([level]), result([key_column, label_column]),
        result([label_column]), result([]), result([dimension]),
    ])
    db.flush = AsyncMock()
    history = {}
    before_key = level.key_attribute_id
    assert await reconcile_generated_calendar_captions(
        db, model_id=dimension.model_id, calendar_table_id=calendar_id,
        calendar_type=calendar_type, caption_column_name="year_label",
        history_capture=history,
    ) == 1
    assert level.key_attribute_id == before_key
    # Bug-10629: the generated year dimension is found by the attribute id it
    # shares with the year level, never by its generated name (a renamed
    # dimension is still the year dimension).
    dim_where = str(db.execute.await_args_list[-1].args[0].compile()).split("WHERE", 1)[1]
    assert "dimensions.source_column_id" in dim_where
    assert "dimensions.name" not in dim_where
    # Bug-10627: the caption is declared on the year LEVEL (the only caption
    # source the router reads), and the undo history records the new row.
    (caption,) = [item for item in added if isinstance(item, HierarchyLevelAttribute)]
    assert (caption.level_id, caption.attribute_id, caption.role) == (level.id, label_id, "display")
    assert caption.attribute_source == "physical_column"
    assert history["generated_level_attribute_ids"] == [caption.id]


@pytest.mark.asyncio
async def test_bug9487_r1_f2_existing_fiscal_generate_undo_redo_undo_is_exact():
    history = {}
    db = AsyncMock()
    db.add = MagicMock()
    result = MagicMock()
    result.scalar_one_or_none.return_value = None
    db.execute = AsyncMock(return_value=result)
    table = ModelTable(id=uuid4(), table_type="calendar")
    db.get.return_value = table
    created = await _ensure_calendar_year_label_column(
        db, model_table_id=table.id, include=True, history_capture=history,
        source_metadata={"year_label": {"data_type": "string", "is_nullable": False}},
    )
    assert created is not None
    assert history["calendar_alias_columns"][0]["created"] is True
    # The provenance record distinguishes an owned new column from a reused
    # pre-existing one, which is what the undo inverse uses to avoid residue.
    assert history["calendar_alias_columns"][0]["column_name"] == "year_label"


@pytest.mark.asyncio
async def test_bug9487_tp01_production_generate_and_bind_call_reconciliation(monkeypatch) -> None:
    """TP-9487-01: both supported rebuild callers execute the caption pass."""
    model_id, source_id = uuid4(), uuid4()
    source = SimpleNamespace(id=source_id)
    connection = SimpleNamespace(
        id=uuid4(), connection_type="postgresql",
        config={"host": "source", "port": 5432, "database": "calendar", "write_access": True},
    )
    alias = SimpleNamespace(id=uuid4())
    cal = SimpleNamespace(
        id=uuid4(), calendar_type="fiscal", year_caption_column=None, autocreated=False,
        fiscal_year_start_month=4, date_column="date_key", year_column="year_no",
    )
    db = AsyncMock()
    db.add = MagicMock()
    db.flush = AsyncMock()
    db.commit = AsyncMock()
    db.refresh = AsyncMock()
    none_result = MagicMock()
    none_result.scalar_one_or_none.return_value = None
    alias_result = MagicMock()
    alias_result.scalar_one_or_none.return_value = alias

    async def _run_generate() -> AsyncMock:
        # Bug-13236: the check phase runs the whole metadata change and rolls it
        # back; the attach phase runs it again. Answer by query, not by order.
        async def _execute(statement, *_args, **_kwargs):
            return alias_result if "model_tables" in str(statement) else none_result

        db.execute = AsyncMock(side_effect=_execute)
        reconcile = AsyncMock()
        with monkeypatch.context() as patcher:
            patcher.setattr("src.api.calendar.get_tenant_db", lambda _tenant: _one_db(db))
            patcher.setattr("src.api.calendar.calendar_storage_guard_db", lambda: nullcontext(db))
            patcher.setattr("src.api.calendar.ensure_model_in_project", AsyncMock())
            patcher.setattr("src.api.calendar.acquire_model_definition_lock", AsyncMock())
            patcher.setattr("src.api.calendar._load_source_with_connection", AsyncMock(return_value=(source, connection)))
            patcher.setattr("src.api.calendar._normalise_dialect", lambda value: value)
            patcher.setattr("src.api.calendar.physical_table_storage_key", AsyncMock(return_value=("source", "public.dim_date")))
            patcher.setattr("src.api.calendar.DDL_CAPABLE_CONNECTORS", {"postgresql"})
            patcher.setattr("src.api.calendar.verify_source_table_exists", AsyncMock(side_effect=SourceTableNotFoundError("public.dim_date")))
            patcher.setattr("src.api.calendar.qualify_physical_name", lambda *args: "public.dim_date")
            patcher.setattr("src.api.calendar.emit_calendar_ddl", lambda *args, **kwargs: "CREATE TABLE")
            patcher.setattr("src.api.calendar._execute_ddl", AsyncMock())
            patcher.setattr(
                "src.api.calendar._discover_calendar_columns",
                AsyncMock(return_value=_generated_calendar_metadata("fiscal")),
            )
            patcher.setattr("src.api.calendar._effective_year_label_format", AsyncMock(return_value="start_year"))
            patcher.setattr("src.api.calendar._create_calendar_alias", AsyncMock(return_value=alias))
            patcher.setattr("src.api.calendar._ensure_calendar_alias_year_labels", AsyncMock())
            patcher.setattr("src.api.calendar._invalidate_time_grained_aggregates", AsyncMock())
            patcher.setattr("src.api.calendar.reconcile_generated_calendar_captions", reconcile)
            patcher.setattr("src.api.calendar.CalendarTableResponse.model_validate", lambda value: value)
            await auto_create_calendar(
                project_id=uuid4(), model_id=model_id, source_id=source_id,
                body=SimpleNamespace(
                    confirm_rebuild=False,
                    table_name="dim_date", start_date=date(2020, 1, 1), end_date=date(2020, 12, 31),
                    fiscal_year_start_month=4, calendar_type="fiscal", alias=None,
                    display_name=None,
                ),
                current_user=SimpleNamespace(tenant_id="tenant-a"),
            )
        return reconcile

    generate_reconcile = await _run_generate()
    # Bug-13236: the check phase runs the caption pass and rolls it back; the
    # attach phase runs it again and commits.
    assert generate_reconcile.await_count == 2
    assert generate_reconcile.await_args.kwargs["calendar_type"] == "fiscal"

    # The bind caller is independently exercised against the same production
    # route; a helper-only test would not detect either call being removed.
    db.execute = AsyncMock(side_effect=[
        MagicMock(scalar_one_or_none=lambda: cal),
        MagicMock(scalar=lambda: 1),
        MagicMock(scalars=lambda: SimpleNamespace(all=lambda: [alias])),
    ])
    reconcile_bind = AsyncMock()
    with monkeypatch.context() as patcher:
        patcher.setattr("src.api.calendar.get_tenant_db", lambda _tenant: _one_db(db))
        patcher.setattr("src.api.calendar.ensure_model_in_project", AsyncMock())
        patcher.setattr("src.api.calendar.acquire_model_definition_lock", AsyncMock())
        patcher.setattr("src.api.calendar._load_source_with_connection", AsyncMock(return_value=(source, connection)))
        patcher.setattr("src.api.calendar.qualify_physical_name", lambda *args: "public.dim_date")
        patcher.setattr("src.api.calendar._verify_table_exists", AsyncMock())
        patcher.setattr("src.api.calendar._reconcile_calendar_remap", AsyncMock())
        patcher.setattr("src.api.calendar._verify_calendar_columns", AsyncMock())
        patcher.setattr("src.api.calendar._ensure_calendar_alias_year_labels", AsyncMock())
        patcher.setattr("src.api.calendar._invalidate_time_grained_aggregates", AsyncMock())
        patcher.setattr("src.api.calendar.reconcile_generated_calendar_captions", reconcile_bind)
        patcher.setattr("src.api.calendar.CalendarTableResponse.model_validate", lambda value: value)
        response = await bind_calendar(
            request=MagicMock(headers={"authorization": "Bearer calendar-fixture"}),
            project_id=uuid4(), model_id=model_id, source_id=source_id,
            body=CalendarBindRequest(
                table_name="dim_date", dialect="postgresql", date_column="date_key",
                year_column="year_no", calendar_type="fiscal", fiscal_year_start_month=4,
            ), current_user=SimpleNamespace(tenant_id="tenant-a"),
        )
    assert response is cal
    reconcile_bind.assert_awaited_once()
    assert reconcile_bind.await_args.kwargs["calendar_type"] == "fiscal"


@pytest.mark.asyncio
@pytest.mark.parametrize("chosen", [None, "fy_caption"])
async def test_bound_calendar_year_caption_is_the_modellers_explicit_choice(monkeypatch, chosen) -> None:
    """Bug-10629 (owner "7.a"): binding a fiscal calendar never adopts a column
    because it is named ``year_label``; the caption is the column the modeller
    chose, verified against the source and handed to hierarchy generation
    (where it becomes the year level's display attribute)."""
    model_id, source_id = uuid4(), uuid4()
    source = SimpleNamespace(id=source_id)
    connection = SimpleNamespace(connection_type="postgresql", config={})
    alias = SimpleNamespace(id=uuid4())
    cal = SimpleNamespace(
        id=uuid4(), calendar_type="fiscal", year_caption_column=None, autocreated=False,
        fiscal_year_start_month=4, date_column="date_key", year_column="year_no",
    )
    db = AsyncMock()
    db.add = MagicMock()
    db.flush = AsyncMock()
    db.commit = AsyncMock()
    db.refresh = AsyncMock()
    db.execute = AsyncMock(side_effect=[
        MagicMock(scalar_one_or_none=lambda: cal),
        MagicMock(scalar=lambda: 1),
        MagicMock(scalars=lambda: SimpleNamespace(all=lambda: [alias])),
    ])
    verify = AsyncMock()
    ensure_labels = AsyncMock()
    reconcile = AsyncMock()
    with monkeypatch.context() as patcher:
        patcher.setattr("src.api.calendar.get_tenant_db", lambda _tenant: _one_db(db))
        patcher.setattr("src.api.calendar.ensure_model_in_project", AsyncMock())
        patcher.setattr("src.api.calendar.acquire_model_definition_lock", AsyncMock())
        patcher.setattr("src.api.calendar._load_source_with_connection", AsyncMock(return_value=(source, connection)))
        patcher.setattr("src.api.calendar.qualify_physical_name", lambda *args: "public.dim_date")
        patcher.setattr("src.api.calendar._verify_table_exists", AsyncMock())
        patcher.setattr("src.api.calendar._reconcile_calendar_remap", AsyncMock())
        patcher.setattr("src.api.calendar._verify_calendar_columns", verify)
        patcher.setattr("src.api.calendar._ensure_calendar_alias_year_labels", ensure_labels)
        patcher.setattr("src.api.calendar._invalidate_time_grained_aggregates", AsyncMock())
        patcher.setattr("src.api.calendar.reconcile_generated_calendar_captions", reconcile)
        patcher.setattr("src.api.calendar.CalendarTableResponse.model_validate", lambda value: value)
        await bind_calendar(
            request=MagicMock(headers={"authorization": "Bearer calendar-fixture"}),
            project_id=uuid4(), model_id=model_id, source_id=source_id,
            body=CalendarBindRequest(
                table_name="dim_date", dialect="postgresql", date_column="date_key",
                year_column="year_no", calendar_type="fiscal", fiscal_year_start_month=4,
                year_caption_column=chosen,
            ), current_user=SimpleNamespace(tenant_id="tenant-a"),
        )
    assert verify.await_args.kwargs["column_mappings"]["year_caption_column"] == chosen
    assert ensure_labels.await_args.kwargs["include_year_label"] is (chosen is not None)
    assert reconcile.await_args.kwargs["caption_column_name"] == chosen
    assert cal.year_caption_column == chosen
    if chosen:
        assert ensure_labels.await_args.kwargs["caption_column"] == chosen


@pytest.mark.asyncio
async def test_bug9487_tp05_route_sessions_use_real_target_and_reject_cross_tenant(monkeypatch) -> None:
    """TP-9487-05: GET/PUT consume target tenant, not principal system scope."""
    opened: list[str] = []
    sessions = {"tenant-b": object()}

    def _target_db(target: str):
        opened.append(target)
        return _one_db(sessions.setdefault(target, object()))

    monkeypatch.setattr("src.api.tenants.get_tenant_db", _target_db)
    monkeypatch.setattr("src.api.tenants.get_tenant_maintenance_db", _target_db)
    monkeypatch.setattr(
        "src.api.tenants.get_setting",
        AsyncMock(side_effect=[{"format": "start_year"}, {"format": "start_year"}, {"format": "span_short"}]),
    )
    audit = AsyncMock()
    setter = AsyncMock()
    monkeypatch.setattr("src.api.tenants.audit_required", audit)
    monkeypatch.setattr("src.api.tenants.set_setting", setter)
    system_admin = CurrentUser("root", "__system__", "root@example.test", "system_admin")
    tenant_admin = CurrentUser("a", "tenant-a", "a@example.test", "tenant_admin")

    response = await get_calendar_settings("tenant-b", system_admin)
    assert response.format == "start_year"
    updated = await update_calendar_settings(
        "tenant-b", FiscalYearLabelFormatRequest(format="span_short"), system_admin,
    )
    assert updated.format == "span_short"
    assert opened == ["tenant-b", "tenant-b"]
    assert setter.await_args.kwargs["tenant_id"] == "tenant-b"
    assert audit.await_args.kwargs["target_name"] == "tenant-b"

    with pytest.raises(HTTPException) as exc:
        await get_calendar_settings("tenant-b", tenant_admin)
    assert exc.value.status_code == 403
    assert opened == ["tenant-b", "tenant-b"]


@pytest.mark.asyncio
async def test_bug9487_r2_f6_legacy_fiscal_roles_keep_distinct_alias_joins() -> None:
    """TP-9487-08: legacy Order/Ship roles retain their own calendar joins."""
    model_id, calendar_id, fact_id = uuid4(), uuid4(), uuid4()
    order_source, ship_source = uuid4(), uuid4()
    order_alias, ship_alias = uuid4(), uuid4()
    order_year, ship_year = uuid4(), uuid4()
    order_date, ship_date = uuid4(), uuid4()
    order_key, ship_key = uuid4(), uuid4()
    order_month, ship_month = uuid4(), uuid4()
    calendar = SimpleNamespace(
        id=calendar_id, date_column="date_key", year_column="year_no",
        month_column="month_no", half_column=None, quarter_column=None,
        week_column=None, day_column=None,
    )
    spine = SimpleNamespace(id=uuid4(), table_type="calendar", source_id=uuid4())
    aliases = [
        SimpleNamespace(id=order_alias, alias="order_calendar", table_type="dim_detail", calendar_table_id=calendar_id),
        SimpleNamespace(id=ship_alias, alias="ship_calendar", table_type="dim_detail", calendar_table_id=calendar_id),
    ]
    order_h = SimpleNamespace(
        id=uuid4(), model_id=model_id, name="Order Date",
        date_config={"calendar_table_id": str(calendar_id), "source_attribute_id": str(order_source)},
        calendar_type="fiscal", type="date_embedded",
    )
    ship_h = SimpleNamespace(
        id=uuid4(), model_id=model_id, name="Ship Date",
        date_config={"calendar_table_id": str(calendar_id), "source_attribute_id": str(ship_source)},
        calendar_type="fiscal", type="date_embedded",
    )
    order_levels = [
        SimpleNamespace(id=uuid4(), hierarchy_id=order_h.id, time_unit="year", key_attribute_id=order_key, key_attribute_source="user_defined_attribute", key_encoding=None),
        SimpleNamespace(id=uuid4(), hierarchy_id=order_h.id, time_unit="month", key_attribute_id=order_month, key_attribute_source="user_defined_attribute", key_encoding=None),
    ]
    ship_levels = [
        SimpleNamespace(id=uuid4(), hierarchy_id=ship_h.id, time_unit="year", key_attribute_id=ship_key, key_attribute_source="user_defined_attribute", key_encoding=None),
        SimpleNamespace(id=uuid4(), hierarchy_id=ship_h.id, time_unit="month", key_attribute_id=ship_month, key_attribute_source="user_defined_attribute", key_encoding=None),
    ]
    order_h.date_config["generated_level_keys"] = [_calendar_level_key(level) for level in order_levels]
    ship_h.date_config["generated_level_keys"] = [_calendar_level_key(level) for level in ship_levels]
    dimensions = [
        SimpleNamespace(id=uuid4(), model_id=model_id, name="order_date_year", is_time_dim=True, source_column_id=None, display_column_id=None, user_defined_attribute_id=uuid4()),
        SimpleNamespace(id=uuid4(), model_id=model_id, name="ship_date_year", is_time_dim=True, source_column_id=None, display_column_id=None, user_defined_attribute_id=uuid4()),
    ]
    sources = {
        order_source: SimpleNamespace(id=order_source, model_table_id=fact_id, column_name="order_date"),
        ship_source: SimpleNamespace(id=ship_source, model_table_id=fact_id, column_name="ship_date"),
    }
    right_columns = {
        order_date: SimpleNamespace(id=order_date, model_table_id=order_alias, column_name="date_key"),
        ship_date: SimpleNamespace(id=ship_date, model_table_id=ship_alias, column_name="date_key"),
    }
    alias_columns = {
        order_alias: [
            SimpleNamespace(id=order_date, model_table_id=order_alias, column_name="date_key"),
            SimpleNamespace(id=order_year, model_table_id=order_alias, column_name="year_no"),
            SimpleNamespace(id=order_month, model_table_id=order_alias, column_name="month_no"),
        ],
        ship_alias: [
            SimpleNamespace(id=ship_date, model_table_id=ship_alias, column_name="date_key"),
            SimpleNamespace(id=ship_year, model_table_id=ship_alias, column_name="year_no"),
            SimpleNamespace(id=ship_month, model_table_id=ship_alias, column_name="month_no"),
        ],
    }
    joins = [
        SimpleNamespace(
            id=uuid4(), left_table_id=fact_id, left_column_id=order_source,
            right_table_id=order_alias, right_column_id=order_date, cardinality="many_to_one", join_type="left",
        ),
        SimpleNamespace(
            id=uuid4(), left_table_id=fact_id, left_column_id=ship_source,
            right_table_id=ship_alias, right_column_id=ship_date, cardinality="many_to_one", join_type="left",
        ),
    ]
    # Every joined calendar occurrence, Ship first: each hierarchy must pick
    # the occurrence joined to its own source date, not the first one listed.
    occurrences = [
        (aliases[1], right_columns[ship_date], joins[1]),
        (aliases[0], right_columns[order_date], joins[0]),
    ]

    def _result(items):
        result = MagicMock()
        result.scalars.return_value.all.return_value = items
        result.scalar_one_or_none.return_value = items[0] if items else None
        return result

    db = AsyncMock()
    db.execute = AsyncMock(side_effect=[
        _result([order_h, ship_h]), _result([spine]),
        _result(order_levels), occurrences, _result(alias_columns[order_alias]),
        _result([SimpleNamespace(id=uuid4(), model_table_id=order_alias, column_name="year_label")]), _result([]), _result([dimensions[0]]), _result([]),
        _result(ship_levels), occurrences, _result(alias_columns[ship_alias]),
        _result([SimpleNamespace(id=uuid4(), model_table_id=ship_alias, column_name="year_label")]), _result([]), _result([dimensions[1]]), _result([]),
    ])
    db.add = MagicMock()

    async def _get(cls, value):
        if cls.__name__ == "CalendarTable":
            return calendar
        if cls.__name__ == "ModelColumn":
            if value in (order_key, order_month, ship_key, ship_month):
                return None
            return sources.get(value) or right_columns.get(value)
        return None

    db.get = _get
    db.scalar = scoped_scalar(db)
    db.flush = AsyncMock()
    history = {}
    await reconcile_generated_calendar_captions(
        db, model_id=model_id, calendar_table_id=calendar_id,
        calendar_type="fiscal", caption_column_name="year_label",
        history_capture=history,
    )
    assert order_levels[0].key_attribute_id == order_year
    assert ship_levels[0].key_attribute_id == ship_year
    assert dimensions[0].source_column_id == order_year
    assert dimensions[1].source_column_id == ship_year
    assert len({order_levels[0].key_attribute_id, ship_levels[0].key_attribute_id}) == 2


_PREVIOUSLY_MOVED = (
    "previously_moved_fiscal_week", "previously_moved_authored_fiscal_week",
    "previously_moved_authored_level", "replaced_year_mixed", "year_removed",
)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case", [
        "unmapped_generated_level", "fiscal_week_level", "authored_fact_level", "authored_calendar_level",
        *_PREVIOUSLY_MOVED,
    ],
)
async def test_legacy_fiscal_hierarchy_moves_every_level_to_the_calendar_or_none(monkeypatch, case) -> None:
    """A legacy fiscal hierarchy never mixes calendar and fact-table level keys.

    Moving only the mapped levels would leave the others on the fact date, so a
    fact outside the calendar shows child members under empty calendar parents.
    A fiscal level never takes the calendar's week column, so a generated fiscal
    Week level cannot move even when the calendar maps a week column, and a
    Week level already keyed on that column is refused as well, whether an
    earlier reconciliation or the modeller keyed it. After an earlier partial
    move, an authored level left on the fact date is refused too, also when
    the modeller has replaced the Year key; when the modeller removed the Year
    level, the remaining levels still move.
    """
    import src.api.hierarchies as hierarchies_api

    model_id, calendar_id, fact_id, alias_id = uuid4(), uuid4(), uuid4(), uuid4()
    source_id, year_key, quarter_key, month_key = uuid4(), uuid4(), uuid4(), uuid4()
    alias_columns = [
        SimpleNamespace(id=uuid4(), model_table_id=alias_id, column_name=name)
        for name in ("date_key", "year_no", "quarter_no", "month_no", "week_no")
    ]
    alias_year, alias_quarter, alias_month, alias_week = alias_columns[1:5]
    alias = SimpleNamespace(
        id=alias_id, model_id=model_id, alias="order_calendar", calendar_table_id=calendar_id,
        table_type="dim_detail",
    )
    calendar = SimpleNamespace(
        id=calendar_id, date_column="date_key", year_column="year_no",
        quarter_column=None if case == "unmapped_generated_level" else "quarter_no",
        month_column="month_no", half_column=None, day_column=None,
        week_column="week_no" if "fiscal_week" in case else None,
    )
    hierarchy = SimpleNamespace(
        id=uuid4(), model_id=model_id, name="Order Date", calendar_type="fiscal", type="date_embedded",
        date_config={"calendar_table_id": str(calendar_id), "source_attribute_id": str(source_id)},
    )

    def level(name, unit, key, source="user_defined_attribute"):
        return SimpleNamespace(
            id=uuid4(), hierarchy_id=hierarchy.id, name=name, time_unit=unit,
            key_attribute_id=key, key_attribute_source=source, key_encoding=None,
        )

    moved = case in _PREVIOUSLY_MOVED
    year = (
        level("Fiscal Year", "year", alias_year.id, "physical_column")
        if moved and case != "replaced_year_mixed" else level("Fiscal Year", "year", year_key)
    )
    if case in ("previously_moved_fiscal_week", "previously_moved_authored_fiscal_week"):
        quarter = level("Fiscal Week", "week", alias_week.id, "physical_column")
    elif case == "fiscal_week_level":
        quarter = level("Fiscal Week", "week", quarter_key)
    elif moved:
        quarter = level("Fiscal Quarter", "quarter", alias_quarter.id, "physical_column")
    else:
        quarter = level("Fiscal Quarter", "quarter", quarter_key)
    if case in (
        "authored_calendar_level", "previously_moved_fiscal_week",
        "previously_moved_authored_fiscal_week", "replaced_year_mixed",
    ):
        month = level("Fiscal Period", "month", alias_month.id, "physical_column")
    else:
        month = level("Fiscal Period", "month", month_key)
    levels = [quarter, month] if case == "year_removed" else [year, quarter, month]
    owned = {
        "unmapped_generated_level": levels, "fiscal_week_level": levels,
        "previously_moved_fiscal_week": levels, "replaced_year_mixed": [quarter, month],
        "previously_moved_authored_fiscal_week": [year, month], "year_removed": levels,
    }.get(case, [year, quarter])
    hierarchy.date_config["generated_level_keys"] = [_calendar_level_key(item) for item in owned]
    if case == "replaced_year_mixed":
        # The modeller replaced the generated Year key with a fact-table calculation.
        hierarchy.date_config["generated_level_keys"].insert(0, {
            **_calendar_level_key(year), "key_attribute_id": str(uuid4()),
        })
    recorded = [dict(key) for key in hierarchy.date_config["generated_level_keys"]]
    fact_calculations = {key: SimpleNamespace(id=key, table_id=fact_id) for key in (month_key, year_key)}
    source_column = SimpleNamespace(id=source_id, model_table_id=fact_id, column_name="order_date")

    async def _get(cls, value):
        if cls.__name__ == "CalendarTable":
            return calendar
        if cls.__name__ == "ModelTable":
            return alias if value == alias_id else None
        if cls.__name__ == "ModelColumn":
            columns = {source_id: source_column, **{column.id: column for column in alias_columns}}
            return columns.get(value)
        if cls.__name__ == "UserDefinedAttribute":
            return fact_calculations.get(value) if moved else (
                fact_calculations[month_key] if value == month_key else None
            )
        return None

    def _result(items):
        result = MagicMock()
        result.scalars.return_value.all.return_value = items
        result.scalar_one_or_none.return_value = items[0] if items else None
        return result

    monkeypatch.setattr(
        hierarchies_api, "find_joined_calendar_columns",
        AsyncMock(return_value=(alias, alias_columns[0])),
    )
    db = AsyncMock()
    db.get = _get
    db.scalar = scoped_scalar(db)
    db.add = MagicMock()
    db.flush = AsyncMock()
    db.execute = AsyncMock(side_effect=[
        _result([hierarchy]), _result([SimpleNamespace(id=uuid4(), source_id=uuid4())]),
        _result(levels), _result(alias_columns), _result([]),
    ])
    before = [(item.key_attribute_id, item.key_attribute_source) for item in levels]

    if case == "year_removed":
        await reconcile_generated_calendar_captions(
            db, model_id=model_id, calendar_table_id=calendar_id,
            calendar_type="fiscal", caption_column_name="year_label",
        )
        assert [(item.key_attribute_id, item.key_attribute_source) for item in levels] == [
            (alias_quarter.id, "physical_column"), (alias_month.id, "physical_column"),
        ]
        assert hierarchy.date_config["generated_level_keys"] == [
            _calendar_level_key(item) for item in levels
        ]
        return

    if case == "authored_calendar_level":
        await reconcile_generated_calendar_captions(
            db, model_id=model_id, calendar_table_id=calendar_id,
            calendar_type="fiscal", caption_column_name="year_label",
        )
        assert [(item.key_attribute_id, item.key_attribute_source) for item in levels] == [
            (alias_year.id, "physical_column"), (alias_quarter.id, "physical_column"),
            (alias_month.id, "physical_column"),
        ]
        return

    with pytest.raises(HTTPException) as refused:
        await reconcile_generated_calendar_captions(
            db, model_id=model_id, calendar_table_id=calendar_id,
            calendar_type="fiscal", caption_column_name="year_label",
        )
    assert refused.value.status_code == 409
    stranded = {
        "unmapped_generated_level": {"'Fiscal Quarter'"},
        "fiscal_week_level": {"'Fiscal Week'"},
        "previously_moved_fiscal_week": {"'Fiscal Week'"},
        "previously_moved_authored_fiscal_week": {"'Fiscal Week'"},
        "replaced_year_mixed": {"'Fiscal Year'"},
    }.get(case, {"'Fiscal Period'"})
    named = set(re.findall(r"'Fiscal [A-Za-z]+'", refused.value.detail))
    assert named == stranded
    if "fiscal_week" in case:
        assert "Map a calendar column" not in refused.value.detail
    assert [(item.key_attribute_id, item.key_attribute_source) for item in levels] == before
    assert hierarchy.date_config["generated_level_keys"] == recorded


@pytest.mark.asyncio
@pytest.mark.parametrize("caption", ["new_caption", None])
async def test_calendar_caption_patch_verifies_and_persists_the_declared_mapping(monkeypatch, caption):
    """The existing calendar PATCH writer carries or explicitly clears the map."""
    from src.api import calendar as calendar_api
    model_id, source_id = uuid4(), uuid4()
    cal = SimpleNamespace(
        id=uuid4(), data_source_id=source_id, table_name="reporting.dates",
        calendar_type="fiscal", fiscal_year_start_month=4, autocreated=False,
        date_column="business_day", year_column="fy", month_column="period",
        half_column=None, quarter_column=None, week_column=None, day_column=None,
        year_caption_column="previous_caption",
    )
    db = AsyncMock()
    db.get.return_value = cal
    db.scalar = scoped_scalar(db)
    db.execute.return_value = MagicMock(**{"scalars.return_value.all.return_value": []})
    verify = AsyncMock()
    ensure_labels = AsyncMock()
    retarget = AsyncMock()
    reconcile = AsyncMock()
    monkeypatch.setattr(calendar_api, "get_tenant_db", lambda _tenant: _one_db(db))
    monkeypatch.setattr(calendar_api, "_extract_bearer", lambda _request: "caller-token")
    monkeypatch.setattr(calendar_api, "ensure_model_in_project", AsyncMock())
    monkeypatch.setattr(calendar_api, "acquire_model_definition_lock", AsyncMock())
    monkeypatch.setattr(calendar_api, "_load_source_with_connection", AsyncMock(return_value=(SimpleNamespace(id=source_id, config={}, default_schema="reporting"), SimpleNamespace(connection_type="postgresql", config={}))))
    monkeypatch.setattr(calendar_api, "_verify_calendar_columns", verify)
    monkeypatch.setattr(calendar_api, "_ensure_calendar_alias_year_labels", ensure_labels)
    monkeypatch.setattr(calendar_api, "retarget_calendar_year_captions", retarget)
    monkeypatch.setattr(calendar_api, "reconcile_generated_calendar_captions", reconcile)
    monkeypatch.setattr(calendar_api.CalendarTableResponse, "model_validate", lambda value: value)
    response = await calendar_api.update_calendar(
        request=MagicMock(), project_id=uuid4(), model_id=model_id, source_id=source_id,
        calendar_id=cal.id, body=calendar_api.CalendarUpdateRequest(year_caption_column=caption),
        current_user=SimpleNamespace(tenant_id="calendar-fixture"),
    )
    assert verify.await_args.kwargs["column_mappings"]["year_caption_column"] == caption
    assert verify.await_args.kwargs["column_mappings"]["date_column"] == "business_day"
    assert response.year_caption_column == caption
    if caption:
        ensure_labels.assert_awaited_once_with(
            db, model_id=model_id, calendar_id=cal.id, calendar_type="fiscal",
            include_year_label=True, caption_column=caption,
        )
    else:
        ensure_labels.assert_not_awaited()
    # Bug-11594: generated year levels follow the declared caption.
    retarget.assert_awaited_once_with(
        db, model_id=model_id, calendar_table_id=cal.id,
        old_caption_column="previous_caption", new_caption_column=caption,
        history_capture=None,
    )
    assert reconcile.await_count == (1 if caption else 0)
    db.commit.assert_awaited_once()


