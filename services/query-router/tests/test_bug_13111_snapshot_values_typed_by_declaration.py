"""Bug-13111: a published snapshot value is typed by its field's declared type.

A name is text even when it reads like an id or a timestamp; an id that does
not fit its declared UUID column is refused (owner rulings of 21 Oct and 5 Nov).
"""
from __future__ import annotations

import uuid

import pytest

from shared.deploy_resolver_core import SnapshotValueError
from src.api.field_compatibility import _snapshot_rows
from src.rewrite.calendar_support import _hydrate_calendar_from_snapshot
from src.rewrite.table_resolution import _build_graph_from_snapshot

MODEL_ID = uuid.uuid4()
TABLE_ID = uuid.uuid4()
COLUMN_ID = uuid.uuid4()
UUID_NAME = "b4e33e7e-4a80-49e6-887d-f6f8d9091633"
TIMESTAMP_NAME = "2026-11-05T00:00:00"


def _snapshot(table_id=str(TABLE_ID)):
    return {
        "tables": [{"id": table_id, "model_id": str(MODEL_ID), "physical_name": UUID_NAME}],
        "columns": [{"id": str(COLUMN_ID), "model_table_id": str(TABLE_ID), "column_name": TIMESTAMP_NAME}],
    }


def test_names_that_read_like_ids_or_timestamps_stay_text():
    tables_by_id, _joins, columns_by_id, _udas = _build_graph_from_snapshot(_snapshot(), MODEL_ID)
    assert tables_by_id[TABLE_ID].physical_name == UUID_NAME
    assert columns_by_id[COLUMN_ID].column_name == TIMESTAMP_NAME

    (column,) = _snapshot_rows(_snapshot(), "columns")
    assert (column.id, column.column_name) == (COLUMN_ID, TIMESTAMP_NAME)

    calendar = _hydrate_calendar_from_snapshot({"id": str(TABLE_ID), "table_name": UUID_NAME})
    assert (calendar.id, calendar.table_name) == (TABLE_ID, UUID_NAME)


def test_an_id_that_does_not_fit_its_declared_type_is_refused():
    with pytest.raises(SnapshotValueError, match="model_tables.id"):
        _build_graph_from_snapshot(_snapshot(table_id="t-fact"), MODEL_ID)
    with pytest.raises(SnapshotValueError, match="model_tables.id"):
        _snapshot_rows(_snapshot(table_id="t-fact"), "tables")
