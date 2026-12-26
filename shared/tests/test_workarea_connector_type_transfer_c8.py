"""P3-C8 — connector key/measure spellings → exact PostgreSQL workarea types.

The composition path pins workarea columns through
``shared.db.runtime_workarea_contracts.type_kind``. Connector metadata may
report ``INT64``, ``STRING``, or ``NUMERIC(20,0)``; those must become exact
workarea types without free-text coercion; floating-point families are
stored as NUMERIC with each value as the exact decimal of its float.
"""
from __future__ import annotations

from decimal import Decimal

import pytest

from shared.db.runtime_workarea_contracts import type_kind


@pytest.mark.parametrize(
    ("spelling", "canonical"),
    [
        ("NUMERIC", "NUMERIC"),
        ("numeric(20,0)", "NUMERIC"),
        ("NUMERIC(38, 10)", "NUMERIC"),
        ("decimal", "NUMERIC"),
        ("NUMBER", "NUMERIC"),
        ("INT64", "BIGINT"),
        ("int8", "BIGINT"),
        ("INT32", "INTEGER"),
        ("int4", "INTEGER"),
        ("INT16", "SMALLINT"),
        ("STRING", "TEXT"),
        ("VARCHAR(64)", "TEXT"),
        ("nvarchar(128)", "TEXT"),
        ("UUID", "UUID"),
        ("uniqueidentifier", "UUID"),
        ("BOOLEAN", "BOOLEAN"),
        ("bool", "BOOLEAN"),
    ],
)
def test_connector_spellings_map_to_exact_workarea_types(spelling, canonical):
    _kind, mapped = type_kind(spelling)
    assert mapped == canonical


@pytest.mark.parametrize(
    "spelling",
    [
        "FLOAT64",
        "float",
        "DOUBLE",
        "double precision",
        "REAL",
        "FLOAT32",
        "binary_double",
    ],
)
def test_floating_point_spellings_are_stored_as_numeric(spelling):
    """Owner decision 2026-10-14 (Bug-11343): a source answering in floating
    point is stored as NUMERIC, each value as the exact decimal of its float."""
    assert type_kind(spelling) == ("numeric", "NUMERIC")


@pytest.mark.parametrize("value, stored", [
    (1.5, Decimal("1.5")),
    (0.1, Decimal("0.1")),             # the shortest decimal that reads back as the float
    (1e-7, Decimal("1E-7")),
    (-2.0, Decimal("-2.0")),
    (7, 7),                            # other values are unchanged
    (Decimal("3.25"), Decimal("3.25")),
    (None, None),
])
def test_a_float_value_is_stored_as_its_exact_decimal(value, stored):
    from shared.db.runtime_workarea_contracts import WorkareaColumn, normalize_value

    assert normalize_value(value, WorkareaColumn("v", "NUMERIC")) == stored
    assert normalize_value(value, WorkareaColumn("v", "FLOAT64")) == stored


@pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf")])
def test_a_float_that_is_not_a_number_is_refused(value):
    from shared.db.runtime_workarea_contracts import WorkareaColumn, normalize_value

    with pytest.raises(ValueError, match="finite"):
        normalize_value(value, WorkareaColumn("v", "NUMERIC"))


def test_unknown_connector_spelling_refuses_clearly():
    with pytest.raises(ValueError, match="not an allowed exact type"):
        type_kind("GEOMETRY")


def test_timestamp_precision_preserves_time_zone_suffix():
    """M6: precision must not drop WITH / WITHOUT TIME ZONE."""
    from datetime import datetime, timezone

    from shared.db.runtime_workarea_contracts import WorkareaColumn, type_kind, validate_value

    for spelling in (
        "timestamp with time zone",
        "timestamp(6) with time zone",
        "TIMESTAMP(3) WITH TIME ZONE",
    ):
        kind, canonical = type_kind(spelling)
        assert canonical == "TIMESTAMPTZ", spelling
        assert kind == "timestamptz" or kind == "timestamp with time zone"
        col = WorkareaColumn(name="ts", sql_type=spelling)
        validate_value(datetime(2026, 9, 14, 12, 0, tzinfo=timezone.utc), col)

    for spelling in (
        "timestamp without time zone",
        "timestamp(6) without time zone",
    ):
        _kind, canonical = type_kind(spelling)
        assert canonical == "TIMESTAMP", spelling
