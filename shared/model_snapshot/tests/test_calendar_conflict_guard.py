import pytest

from shared.model_snapshot.rehydrator import (
    SnapshotSchemaError,
    _guard_conflicting_calendar_tables,
)


def test_rejects_conflicting_calendar_maps_for_same_bigquery_table():
    snapshot = {
        "calendar_tables": [
            {
                "data_source_id": "source-1",
                "table_name": "inventory_analytics.dim_date",
                "calendar_type": "standard",
                "date_column": "full_date",
                "year_column": "year",
            },
            {
                "data_source_id": "source-1",
                "table_name": "tessallite-io.inventory_analytics.dim_date",
                "calendar_type": "standard",
                "date_column": "date_key",
                "year_column": "year_no",
            },
        ]
    }

    with pytest.raises(SnapshotSchemaError, match="conflicting calendar mappings"):
        _guard_conflicting_calendar_tables(snapshot)


@pytest.mark.parametrize(("calendar_type", "pattern"), [("standard", None), ("retail_445", "4-5-4")])
def test_allows_project_qualified_duplicate_with_same_mapping(calendar_type, pattern):
    snapshot = {
        "calendar_tables": [
            {
                "data_source_id": "source-1",
                "table_name": "inventory_analytics.dim_date",
                "calendar_type": calendar_type,
                "date_column": "full_date",
                "year_column": "year",
            },
            {
                "data_source_id": "source-1",
                "table_name": "tessallite-io.inventory_analytics.dim_date",
                "calendar_type": calendar_type,
                "retail_week_pattern": pattern,
                "date_column": "full_date",
                "year_column": "year",
            },
        ]
    }

    _guard_conflicting_calendar_tables(snapshot)


def test_rejects_different_declared_captions_for_one_physical_calendar():
    common = {"data_source_id": "source", "table_name": "reporting.dates",
        "calendar_type": "fiscal", "date_column": "business_day", "year_column": "fy"}
    with pytest.raises(SnapshotSchemaError, match="conflicting calendar mappings"):
        _guard_conflicting_calendar_tables({"calendar_tables": [
            {**common, "year_caption_column": "caption_a"},
            {**common, "year_caption_column": "caption_b"},
        ]})


@pytest.mark.parametrize(("calendar_type", "pattern"), [
    ("retail_445", "5-5-3"), ("retail_445", ""), ("retail_445", [4, 4, 5]),
    ("fiscal", "4-4-5"),
])
def test_rejects_invalid_retail_pattern_in_snapshot(calendar_type, pattern):
    with pytest.raises(SnapshotSchemaError, match=r"calendar_tables\[0\]\.retail_week_pattern"):
        _guard_conflicting_calendar_tables({"calendar_tables": [{
            "data_source_id": "source", "table_name": "reporting.dates",
            "calendar_type": calendar_type, "retail_week_pattern": pattern,
        }]})
