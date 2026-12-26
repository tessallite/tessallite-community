"""Resolve stored statistics against their build version, in one batch per model."""

from sqlalchemy import select

from shared.db.models import ModelVersion
from shared.deployed_shape import measure_index


async def built_measure_names(db, model_id, aggregates):
    """Index by aggregate and measure UUID. Only unversioned drafts use live rows."""
    versions = {
        agg.id: agg.built_for_version_id
        for agg in aggregates if getattr(agg, "built_for_version_id", None) is not None
    }
    if not versions:
        return {}
    rows = await db.execute(
        select(ModelVersion.id, ModelVersion.snapshot_json["measures"]).where(
            ModelVersion.model_id == model_id,
            ModelVersion.id.in_(set(versions.values())),
        )
    )
    by_version = {}
    for version, measures in rows:
        by_version[version] = {
            key: row["name"] for key, row in measure_index(measures).items()
        }
    return {agg_id: by_version.get(version, {}) for agg_id, version in versions.items()}


def column_measure_name(column, built_names):
    if built_names is not None:
        return built_names.get(str(column.measure_id))
    return getattr(getattr(column, "measure", None), "name", None)
