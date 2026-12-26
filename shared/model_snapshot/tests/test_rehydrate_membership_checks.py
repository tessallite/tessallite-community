"""Bug-8932 / Bug-8950 — rehydrate/import membership checks for cross-model FKs.

The rehydrator pours import-bundle rows straight into the live tables, bypassing
the CRUD API's ownership guards (ensure_target_in_model / _validate_attachment_
target / the Bug-8878 calendar-binding guard). Four tenant-schema-wide foreign
keys therefore travelled verbatim from a hand-edited or cross-project bundle into
the DB, where the FK constraint (satisfied by ANY tenant row) does not catch a
foreign-model reference:

  * ``model_tables.calendar_table_id``     (Bug-8932)
  * ``kpis.time_dimension_id``             (Bug-8950)
  * ``models.target_id``                   (Bug-8950)
  * ``data_quality_rules.target_id``       (Bug-8950, polymorphic column ref)

Snapshot admission refuses a foreign reference before any definition write.
"""
from __future__ import annotations

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy.sql.dml import Insert, Update

from shared.db.models import KPI, ModelTable
from shared.model_snapshot import rehydrator
from shared.model_snapshot.rehydrator import (
    RehydrationMode,
    _insert_kpis,
    _insert_tables_and_columns,
    rehydrate_into_live,
)


def _u() -> str:
    return str(uuid.uuid4())


def _capture():
    """Mock AsyncSession recording (table_name, compiled-params) per DML call."""
    db = AsyncMock()
    calls: list[tuple[str | None, dict]] = []

    async def _execute(stmt):
        if isinstance(stmt, (Insert, Update)):
            tbl = getattr(getattr(stmt, "table", None), "name", None)
            # Compile is NOT guarded: a test row that names a non-existent
            # column must fail loudly here, not be silently swallowed.
            calls.append((tbl, dict(stmt.compile().params)))
        res = MagicMock()
        res.all.return_value = []
        res.first.return_value = None
        scalars = MagicMock()
        scalars.all.return_value = []
        scalars.first.return_value = None
        res.scalars.return_value = scalars
        return res

    db.execute = AsyncMock(side_effect=_execute)
    db._calls = calls
    return db


def _rows_for(db, table_name: str) -> list[dict]:
    return [params for tbl, params in db._calls if tbl == table_name]


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid", [
    {"ttl_days": 0}, {"ttl_days": -1}, {"ttl_days": None},
    {"refresh_policy": "schedule"},
    {"refresh_policy": {"is_enabled": True, "cron_expression": None}},
    {"refresh_policy": {"cron_expression": "not a cron"}},
    {"refresh_policy": {"unexpected": "field"}},
])
async def test_imported_pocket_settings_refuse_before_inserting_any_pocket(invalid):
    """Bug-9122: the shared import boundary cannot bypass pocket write rules."""
    db = _capture()
    valid = {"id": _u(), "physical_table_name": "pocket_valid", "ttl_days": 14}
    bad = {"id": _u(), "physical_table_name": "pocket_invalid", **invalid}
    with pytest.raises(rehydrator.SnapshotSchemaError, match="pocket_invalid"):
        await rehydrator._insert_pockets(uuid.uuid4(), {"pockets": [valid, bad]}, db)
    db.execute.assert_not_awaited()


@pytest.mark.parametrize("malformed_section", [{}, {"k": "v"}, "not-a-list", None, 0])
def test_validate_pocket_import_fields_rejects_non_list_pockets_section(malformed_section):
    """Bug-11474: 'pockets' defaults to [] only when the key is absent; any
    supplied non-list value (including an empty object {}) is rejected."""
    assert rehydrator.validate_pocket_import_fields({}) == []
    with pytest.raises(rehydrator.SnapshotSchemaError, match="pockets must be a list"):
        rehydrator.validate_pocket_import_fields({"pockets": malformed_section})



@pytest.mark.asyncio
@pytest.mark.parametrize("policy", [None, {}, {"is_enabled": False},
                                       {"is_enabled": True, "cron_expression": "0 * * * *"}])
async def test_imported_pocket_keeps_optional_defaults_and_clears_build_trust(policy):
    db = _capture()
    pocket = {"id": _u(), "physical_table_name": "pocket_valid", "refresh_policy": policy,
              "active_refresh_run_id": _u(), "built_for_version_id": _u(), "built_for_epoch": 3}
    await rehydrator._insert_pockets(uuid.uuid4(), {"pockets": [pocket]}, db, force_stale=True)
    row = _rows_for(db, "pocket_definitions")[0]
    assert "ttl_days" not in row or row["ttl_days"] is None  # ORM supplies the legacy14-day default.
    assert row["status"] == "stale"
    assert row["active_refresh_run_id"] is None
    assert row["built_for_version_id"] is None and row["built_for_epoch"] is None
    policies = _rows_for(db, "pocket_refresh_policies")
    assert len(policies) == (1 if policy else 0)
    if policies:
        assert policies[0]["is_enabled"] is policy.get("is_enabled", False)
        assert policies[0].get("cron_expression") == policy.get("cron_expression")


# ---------------------------------------------------------------------------
# Bug-8932 — model_tables.calendar_table_id
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_bug8932_null_calendar_table_id_passes_through():
    """A table with no calendar binding is untouched (no spurious warning)."""
    model_id = uuid.uuid4()
    snap = {
        "calendar_tables": [],
        "tables": [{"id": _u(), "display_name": "plain_fact"}],
        "columns": [],
    }
    db = _capture()
    await _insert_tables_and_columns(model_id, snap, db)
    rows = _rows_for(db, ModelTable.__tablename__)
    assert len(rows) == 1
    assert rows[0].get("calendar_table_id") is None


# ---------------------------------------------------------------------------
# Bug-8950 — kpis.time_dimension_id
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_bug8950_keeps_in_model_kpi_fks():
    """A self-consistent snapshot keeps all four references (no false drop)."""
    model_id = uuid.uuid4()
    dim_id = _u()
    measure_id = _u()
    snap = {
        "dimensions": [{"id": dim_id, "name": "Date"}],
        "measures": [{"id": measure_id, "name": "Revenue"}],
        "kpis": [
            {
                "id": _u(), "name": "kpi_in_model",
                "time_dimension_id": dim_id,
                "value_measure_id": measure_id,
                "goal_measure_id": measure_id,
                "target_measure_id": measure_id,
            },
        ],
    }
    db = _capture()
    await _insert_kpis(model_id, snap, db)

    row = _rows_for(db, KPI.__tablename__)[0]
    assert row.get("time_dimension_id") == uuid.UUID(dim_id)
    for field in ("value_measure_id", "goal_measure_id", "target_measure_id"):
        assert row.get(field) == uuid.UUID(measure_id)


@pytest.mark.parametrize("family, row, fields", [
    ("tables", {"display_name": "Orders", "calendar_table_id": _u()}, ("calendar_table_id",)),
    ("kpis", {"name": "Revenue", "time_dimension_id": _u(), "value_measure_id": _u(),
              "goal_measure_id": _u(), "target_measure_id": _u()},
     ("time_dimension_id", "value_measure_id", "goal_measure_id", "target_measure_id")),
    ("dimensions", {"name": "Calculated region", "calc_expression_tables": [_u()]},
     ("calc_expression_tables[0]",)),
    ("data_quality_rules", {"name": "Check amount", "target_type": "column",
                            "target_id": _u(), "rule_type": "not_null"}, ("target_id",)),
    ("data_quality_rules", {"name": "Check amount", "target_type": "galaxy",
                            "target_id": _u(), "rule_type": "not_null"}, ("target_id",)),
    ("hierarchies", {"name": "Date", "levels": [{"key_attribute_id": _u(),
                      "key_attribute_source": "physical_column"}]}, ("hierarchies[0]",)),
    ("hierarchies", {"name": "Date", "levels": [{"name": "Day",
                      "key_attribute_source": "physical_column"}]}, ("key_attribute_id",)),
])
@pytest.mark.asyncio
async def test_snapshot_refuses_missing_definition_references_before_writing(family, row, fields):
    """Bug-8932, Bug-8950, Bug-14210 and Bug-14217."""
    snapshot = {"schema_version": 5, family: [{"id": _u(), **row}]}
    db = _capture()
    with pytest.raises(rehydrator.SnapshotSchemaError) as refusal:
        await rehydrate_into_live(uuid.uuid4(), snapshot, db, mode=RehydrationMode.RESTORE)
    assert all(field in str(refusal.value) for field in fields)
    db.execute.assert_not_awaited()


_NEUTRALISED_HELPERS = [
    "_truncate_model_children", "_insert_data_sources_and_targets",
    "_insert_calendar_tables", "_insert_tables_and_columns", "_insert_udas",
    "_insert_joins", "_insert_hierarchies", "_insert_dimensions",
    "_insert_measures", "_insert_named_sets",
    "_insert_kpis", "_insert_drill_through_sets", "_insert_aggregate_lifecycle",
    "_insert_personas", "_insert_pockets", "_insert_data_tags",
    "_insert_row_security", "_insert_glossary", "_insert_source_statistics",
    "_insert_source_join_statistics", "_insert_ai_scheduler", "_insert_lineage",
    "_insert_model_parameters", "_insert_model_alias_map",
    "_insert_refresh_sla_config", "_insert_data_quality_rules",
    "_insert_entity_translations", "_invalidate_borrowing_models_on_source_repoint",
    "_validate_preserved_aggregates", "_validate_preserved_pockets",
]


def _empty_result() -> MagicMock:
    result = MagicMock()
    result.all.return_value = []
    result.first.return_value = None
    scalars = MagicMock()
    scalars.all.return_value = []
    scalars.first.return_value = None
    result.scalars.return_value = scalars
    return result


async def _run_rehydrate(snapshot, *, captured_settings=None) -> dict:
    db = AsyncMock()
    db.get = AsyncMock(return_value=SimpleNamespace(seed="destination-seed"))
    db.execute = AsyncMock(return_value=_empty_result())
    db.add = MagicMock()
    patches = {
        name: AsyncMock(return_value=[] if name == "_insert_aggregates" else None)
        for name in _NEUTRALISED_HELPERS
    }
    patches["_insert_aggregates"] = AsyncMock(return_value=[])
    with patch.multiple(rehydrator, **patches):
        await rehydrate_into_live(
            uuid.uuid4(), snapshot, db,
            mode=RehydrationMode.IMPORT,
            preserve_aggregates=False,
            preserve_pockets=False,
        )
    if captured_settings is not None:
        from shared.db.models import ModelSetting
        captured_settings.update({call.args[0].key:call.args[0].value_json
                                 for call in db.add.call_args_list
                                 if isinstance(call.args[0], ModelSetting)})
    updates = [
        call.args[0]
        for call in db.execute.await_args_list
        if getattr(call.args[0], "is_update", False)
    ]
    assert updates, "rehydration did not issue the model scalar update"
    return dict(updates[-1].compile().params)


@pytest.mark.asyncio
async def test_foreign_model_target_refuses_instead_of_detaching():
    foreign_target = _u()  # a DataTarget absent from THIS snapshot
    snapshot = {
        "schema_version": 5,
        "model": {"display_name": "imported", "target_id": foreign_target},
        "data_targets": [{"id": _u()}],  # a DIFFERENT (this-model) target
        "hierarchies": [],
        "aggregates": [],
    }
    with pytest.raises(rehydrator.SnapshotSchemaError, match="model.target_id"):
        await _run_rehydrate(snapshot)
    assert snapshot["model"]["target_id"] == foreign_target


@pytest.mark.asyncio
async def test_bug8950_keeps_in_model_target_id():
    valid_target = _u()
    snapshot = {
        "schema_version": 5,
        "model": {"display_name": "imported", "target_id": valid_target},
        "data_targets": [{"id": valid_target}],
        "hierarchies": [],
        "aggregates": [],
    }
    params = await _run_rehydrate(snapshot)
    assert params["target_id"] == uuid.UUID(valid_target)


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_identity", [False, True])
async def test_v15_direct_alias_column_identity_is_validated_and_persisted(bad_identity):
    """Bug-12431: importer rekeys identity and restore keeps the cascading link."""
    from shared.model_snapshot.rehydrator import reject_retired_snapshot_fields, SnapshotSchemaError
    from shared.model_snapshot.importer import prepare_snapshot_for_import
    model, source, canonical, alias, key, occurrence = (_u() for _ in range(6))
    snapshot = {
        "schema_version": 15,
        "model": {"id": model},
        "tables": [
            {"id": canonical, "model_id": model, "source_id": source,
             "table_type": "fact", "physical_name": "public.orders"},
            {"id": alias, "model_id": model, "source_id": source,
             "table_type": "fact", "physical_name": "public.orders", "alias_of_table_id": canonical},
        ],
        "columns": [
            {"id": key, "model_table_id": canonical, "column_name": "id", "data_type": "bigint"},
            {"id": occurrence, "model_table_id": alias, "column_name": "id", "data_type": "bigint",
             "alias_of_column_id": _u() if bad_identity else key},
        ],
    }
    if bad_identity:
        with pytest.raises(SnapshotSchemaError, match="canonical column id"):
            reject_retired_snapshot_fields(snapshot)
        return
    imported, _ = prepare_snapshot_for_import(snapshot, new_model_id=uuid.uuid4())
    reject_retired_snapshot_fields(imported)
    assert imported["columns"][1]["alias_of_column_id"] == imported["columns"][0]["id"]
    imported["columns"].reverse()  # self-FK targets must precede alias inserts
    db = _capture()
    await _insert_tables_and_columns(uuid.uuid4(), imported, db)
    columns = _rows_for(db, "model_columns")
    assert len(columns) == 2
    assert columns[0].get("alias_of_column_id") is None
    assert columns[1]["alias_of_column_id"] == columns[0]["id"]


def test_calendar_companion_import_preserves_only_its_own_calendar_links():
    from shared.model_snapshot.rehydrator import reject_retired_snapshot_fields, SnapshotSchemaError
    from shared.model_snapshot.importer import prepare_snapshot_for_import

    model, source, spine, copy, key, registration = (_u() for _ in range(6))
    identity = dict(model_id=model, source_id=source, physical_name="periods", calendar_table_id=registration)
    column = dict(column_name="period", data_type="integer")
    snapshot = {
        "schema_version": 17, "model": {"id": model},
        "tables": [
            dict(identity, id=spine, table_type="calendar"),
            dict(identity, id=copy, table_type="dim_detail"),
        ],
        "columns": [
            dict(column, id=_u(), model_table_id=copy, alias_of_column_id=key),
            dict(column, id=key, model_table_id=spine),
        ],
    }
    imported, _ = prepare_snapshot_for_import(snapshot, new_model_id=uuid.uuid4())
    reject_retired_snapshot_fields(imported)
    copied, original = imported["columns"]
    assert copied["alias_of_column_id"] == original["id"] != key
    for field in ("calendar_table_id", "source_id", "physical_name"):
        occurrence = imported["tables"][1]
        previous = occurrence[field]
        occurrence[field] = _u()
        with pytest.raises(SnapshotSchemaError, match="canonical calendar"):
            reject_retired_snapshot_fields(imported)
        occurrence[field] = previous


@pytest.mark.asyncio
@pytest.mark.parametrize("version,caption,identity_shape,accepted", [
    (15, True, "absent", True),
    (15, False, "absent", True),
    (15, False, "partial", False),
    (15, False, "null", False),
    (15, True, "partial", False),
    (15, True, "null", False),
    (16, True, "absent", True),
    (16, False, "absent", True),
    (16, True, "partial", False),
    (16, True, "null", False),
    (17, True, "absent", False),
])
async def test_bug12744_earlier_calendar_alias_format_keeps_modern_identity_checks(
    version, caption, identity_shape, accepted,
):
    from shared.model_snapshot.rehydrator import reject_retired_snapshot_fields, SnapshotSchemaError
    from shared.model_snapshot.importer import prepare_snapshot_for_import
    model, source, canonical, alias, key, occurrence = (_u() for _ in range(6))
    snapshot = {
        "schema_version": version, "model": {"id": model},
        "data_sources": [{"id": source}],
        "calendar_tables": [{"id": _u(), "year_caption_column": "year_label"}] if caption else [],
        "tables": [
            {"id": canonical, "model_id": model, "source_id": source,
             "table_type": "calendar", "physical_name": "public.dates"},
            {"id": alias, "model_id": model, "source_id": source,
             "table_type": "calendar", "physical_name": "public.dates", "alias_of_table_id": canonical},
        ],
        "columns": [
            {"id": key, "model_table_id": canonical, "column_name": "day", "data_type": "date"},
            {"id": occurrence, "model_table_id": alias, "column_name": "day", "data_type": "date"},
        ],
    }
    if identity_shape in {"partial", "null"}:
        snapshot["columns"][0]["alias_of_column_id"] = None
    if identity_shape == "null":
        snapshot["columns"][1]["alias_of_column_id"] = None
    if not accepted:
        with pytest.raises(SnapshotSchemaError, match="alias column has no source column id"):
            reject_retired_snapshot_fields(snapshot)
        return
    reject_retired_snapshot_fields(snapshot)
    await _run_rehydrate(snapshot)
    imported, _ = prepare_snapshot_for_import(snapshot, new_model_id=uuid.uuid4())
    reject_retired_snapshot_fields(imported)
    assert imported["columns"][1]["alias_of_column_id"] == imported["columns"][0]["id"]
    imported["columns"].reverse()
    db = _capture()
    await _insert_tables_and_columns(uuid.uuid4(), imported, db)
    columns = _rows_for(db, "model_columns")
    assert columns[1]["alias_of_column_id"] == columns[0]["id"]


@pytest.mark.asyncio
@pytest.mark.parametrize("explicit", [False, True])
async def test_legacy_pocket_threshold_restore_preserves_retention_and_admission(explicit):
    settings = {"pocket.min_hits_24h":7}
    if explicit:
        settings.update({"pocket.min_demand":11, "pocket.min_served_hits_24h":13})
    snapshot = {"schema_version":5, "model":{"display_name":"Restored"},
                "model_settings":settings, "data_targets":[], "hierarchies":[], "aggregates":[]}
    restored = {}
    await _run_rehydrate(snapshot, captured_settings=restored)
    assert restored == {"pocket.min_demand":11 if explicit else 7,
                        "pocket.min_served_hits_24h":13 if explicit else 7}
    assert snapshot["model_settings"] == settings
