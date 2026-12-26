"""Demo import policy and read-only checks for canonical model definitions."""
from __future__ import annotations


def strip_demo_model_history(bundle: dict) -> int:
    """Seed the current model definitions without replaying old saved history.

    Keep exported_deployed_version_id: the product importer uses that marker
    to save a fresh authentic current-shape version for explicit deployment.
    It never publishes the exported version id.
    """
    removed = 0
    models = bundle.get("models")
    for snapshot in models if isinstance(models, list) else []:
        if not isinstance(snapshot, dict):
            continue  # The loader still validates the current model shape.
        history = snapshot.get("model_versions")
        removed += len(history) if isinstance(history, list) else 0
        snapshot["model_versions"] = []
        # An export describes another deployment. Its measurements are not
        # observations of the newly bound source or its materialisations.
        for section in ("source_statistics", "source_join_statistics", "aggregate_lifecycle_events"):
            snapshot[section] = []
        for table in snapshot.get("tables") or []:
            table.update(row_count_estimate=None, last_stats_at=None)
        for column in snapshot.get("columns") or []:
            column.update(cardinality_estimate=None, last_stats_at=None)
        for aggregate in snapshot.get("aggregates") or []:
            aggregate.update(hit_count=0, estimated_hit_rate=None, storage_bytes=None,
                             predictive_validated_at=None, proven_as_of_watermark=None)
    return removed


def validate_bundle_calendar_tables(bundle: dict) -> list[str]:
    """Return conflicting calendar registrations before any DB writes."""
    errors: list[str] = []
    for model_snap in bundle.get("models", []):
        slug = model_snap.get("model", {}).get("slug", "<unknown>")
        seen: dict[tuple[str, str], tuple] = {}
        for row in model_snap.get("calendar_tables", []) or []:
            source_id = str(row.get("data_source_id") or "")
            raw_table = row.get("table_name") or ""
            parts = str(raw_table).split(".")
            table_key = ".".join(parts[-2:]) if len(parts) >= 3 else str(raw_table)
            if not source_id or not table_key:
                continue
            key = (source_id, table_key)
            signature = (
                row.get("calendar_type"),
                row.get("date_column"),
                row.get("year_column"),
                row.get("half_column"),
                row.get("quarter_column"),
                row.get("month_column"),
                row.get("week_column"),
                row.get("day_column"),
            )
            previous = seen.get(key)
            if previous is not None and previous != signature:
                errors.append(
                    f"model '{slug}': conflicting calendar mappings for "
                    f"source table {table_key!r} (data_source_id={source_id})"
                )
            seen[key] = signature
    return errors


def validate_demo_joins(bundle: dict) -> None:
    """Reject broken fact anchors before a tenant can be reset."""
    expected = {
        "modell": (
            "large_demo_data.calendar",
            "large_demo_data.dim_channel_code",
            "large_demo_data.dim_yes_no_flag",
        ),
        "onboarding": ("cmb_digital_banking.dim_date",),
    }
    for model_snap in bundle.get("models", []):
        model = model_snap.get("model") or {}
        slug = model.get("slug")
        source_names = expected.get(slug)
        if source_names is None:
            continue
        tables = {row.get("id"): row for row in model_snap.get("tables", [])}
        fact_ids = {
            table_id
            for table_id, row in tables.items()
            if row.get("table_type") == "fact"
        }
        for source_name in source_names:
            source_ids = {
                table_id
                for table_id, row in tables.items()
                if row.get("physical_name") == source_name
            }
            reachable_join = any(
                {join.get("left_table_id"), join.get("right_table_id")}
                == {source_id, fact_id}
                for join in model_snap.get("joins", [])
                for source_id in source_ids
                for fact_id in fact_ids
            )
            if not reachable_join:
                raise ValueError(
                    f"canonical demo bundle {slug!r} is missing the required "
                    f"fact-anchor join for {source_name!r}"
                )
