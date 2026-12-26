"""Declared period-key encodings (Bug-10719)."""
from __future__ import annotations

import os

import pytest

from shared.semantic.period_key_encoding import (
    ENCODINGS,
    compatibility_error,
    month_value,
    month_identity_sql,
    year_value,
)

_DATED = {"source_attribute_id": "a", "source_attribute_source": "physical_column"}


@pytest.mark.asyncio
@pytest.mark.integration
@pytest.mark.skipif(not os.environ.get("TESSALLITE_VERSIONING_DB_URL"), reason="requires PostgreSQL")
async def test_declared_month_identities_accept_only_the_exact_encoded_values():
    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import create_async_engine

    engine = create_async_engine(os.environ["TESSALLITE_VERSIONING_DB_URL"])
    try:
        async with engine.connect() as db:
            for encoding, spec in ENCODINGS.items():
                if spec.unit != "month":
                    assert month_identity_sql(encoding, "key") is None
                    continue
                dtype = "bigint" if spec.value_type == "integer" else "text"
                statement = text(f"SELECT {month_identity_sql(encoding, 'key')} "
                                 f"FROM (SELECT CAST(:key AS {dtype}) AS key) AS encoded")
                identities = []
                for month in range(1, 13):
                    first = (await db.execute(statement, {"key": month_value(encoding, 2025, month)})).scalar_one()
                    second = (await db.execute(statement, {"key": month_value(encoding, 2026, month)})).scalar_one()
                    assert first is not None and first == second
                    identities.append(first)
                assert len(set(identities)) == 12
                invalid = [None, -1, 0, 13, 202513, 1000000] if dtype == "bigint" else [
                    None, "", "2025/01", "2025-001", "2025-13", "0000-01", "Jan ", "january",
                ]
                for key in invalid:
                    assert (await db.execute(statement, {"key": key})).scalar_one() is None, (encoding, key)
    finally:
        await engine.dispose()


@pytest.mark.parametrize(
    ("encoding", "year", "month", "expected"),
    [
        ("year_month_integer", 2026, 9, 202609),
        ("year_month_text_dash", 2026, 9, "2026-09"),
        ("year_month_text_dash_unpadded", 2026, 9, "2026-9"),
        ("year_month_text_dash_unpadded", 2026, 10, "2026-10"),
        ("year_month_text", 2026, 9, "202609"),
        ("month_integer", 2026, 9, 9),
        ("month_text_padded", 2026, 9, "09"),
        ("month_text", 2026, 9, "9"),
        ("month_abbr_en", 2026, 9, "Sep"),
        ("month_name_en", 2026, 12, "December"),
    ],
)
def test_month_values_are_exact(encoding, year, month, expected):
    assert month_value(encoding, year, month) == expected

def test_year_values_are_exact():
    assert year_value("year_integer", 2026) == 2026
    assert year_value("year_text", 2026) == "2026"


def test_no_quarter_encoding_in_this_delivery():
    assert all(spec.unit in {"month", "year"} for spec in ENCODINGS.values())


def test_a_year_encoding_is_not_a_month_encoding():
    with pytest.raises(ValueError):
        month_value("year_integer", 2026, 9)
    with pytest.raises(ValueError):
        year_value("month_integer", 2026)


def _error(encoding, **overrides):
    args = dict(
        time_unit="month", key_data_type="INTEGER", hierarchy_kind="time",
        calendar_type="standard", date_config=_DATED,
    )
    args.update(overrides)
    return compatibility_error(encoding, **args)


def test_a_compatible_declaration_has_no_error():
    assert _error("year_month_integer") is None
    assert _error("year_month_text_dash", key_data_type="varchar(7)") is None
    assert _error("month_abbr_en", key_data_type="NVARCHAR(3)") is None
    assert _error("year_integer", time_unit="year", key_data_type="bigint") is None
    assert _error("year_month_integer", calendar_type=None) is None


@pytest.mark.parametrize(
    ("encoding", "overrides", "fragment"),
    [
        ("year_month_integer", {"key_data_type": "VARCHAR"}, "integer key"),
        ("year_month_text_dash", {"key_data_type": "INTEGER"}, "text key"),
        ("year_month_integer", {"key_data_type": "NUMERIC(10,2)"}, "integer key"),
        ("year_month_integer", {"time_unit": "quarter"}, "month level"),
        ("year_integer", {}, "year level"),
        ("year_month_integer", {"calendar_type": "fiscal"}, "Gregorian"),
        ("year_month_integer", {"hierarchy_kind": "geo"}, "time hierarchy"),
        ("year_month_integer", {"date_config": None}, "declare the date"),
        ("year_month_integer", {"date_config": {"source_attribute_id": "a"}}, "declare the date"),
        ("year_quarter_integer", {}, "must be one of"),
    ],
)
def test_incompatible_declarations_are_refused(encoding, overrides, fragment):
    error = _error(encoding, **overrides)
    assert error is not None and fragment in error
