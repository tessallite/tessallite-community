"""A model revert checks each aggregate against the reverted model.

Aggregates are not part of a model version. A revert keeps every aggregate
that still fits the reverted model, whether or not the reverted-to version
listed it, and marks it for a rebuild. One that no longer fits is retired; a
protected or hand-built one is the modeller's work, so it is kept, disabled,
with the reason (Bug-10284, Bug-10969, Bug-11002).

Test escape: revert tests seeded only aggregates already present in the
snapshot, and nothing checked an aggregate against the model it was left with.
Guard: against real PostgreSQL and the production revert steps, the four
outcomes are asserted on the stored rows.
Tier: T3 (data loss; a stale aggregate would return wrong numbers).
"""
from __future__ import annotations

import uuid

import pytest
from sqlalchemy import select, text

from shared.db.models import (
    AggregateDefinition,
    DataSource,
    DataTarget,
    ModelTable,
    ProjectConnection,
)
from shared.model_snapshot.project_rehydrator import aggregate_not_imported_warnings
from shared.model_snapshot.rehydrator import RehydrationMode, rehydrate_into_live
from shared.model_snapshot.serialiser import snapshot_model
from shared.semantic.model_validator import retire_invalid_aggregates

from tests.integration.test_versioning_consistency_db import (
    _DB_URL,
    _isolated_schema,
    _seed_model,
)

pytestmark = [pytest.mark.integration]


@pytest.mark.skipif(not _DB_URL, reason="no versioning DB URL configured")
@pytest.mark.asyncio
async def test_revert_retires_only_the_aggregates_that_no_longer_fit(tenant_schema_pool):
    async with _isolated_schema(pool=tenant_schema_pool) as (factory, _schema):
        async with factory() as s:
            model_id = await _seed_model(s)
            project_id = (await s.execute(
                text("SELECT project_id FROM models WHERE id = :m"),
                {"m": model_id},
            )).scalar_one()
            conn_id, target_id, source_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
            s.add(ProjectConnection(
                id=conn_id, project_id=project_id, display_name="c",
                connection_type="postgresql", encrypted_credentials=b"x"))
            await s.flush()
            s.add(DataSource(id=source_id, model_id=model_id,
                             project_connection_id=conn_id, display_name="src",
                             source_type="postgresql"))
            s.add(DataTarget(id=target_id, model_id=model_id,
                             project_connection_id=conn_id,
                             target_type="postgresql", display_name="t"))
            await s.flush()
            s.add(ModelTable(
                id=uuid.uuid4(), model_id=model_id, source_id=source_id,
                table_type="dim_detail", physical_name="public.sales", alias="sales",
                display_name="Sales"))
            await s.commit()

        # A saved version does not hold the model's aggregates.
        async with factory() as s:
            snapshot = await snapshot_model(model_id, s)
        assert "aggregates" not in snapshot
        assert "aggregate_lifecycle_events" not in snapshot
        # A version stored before that still lists some. The list is ignored:
        # a revert never creates or retires an aggregate from it.
        listed_only_in_the_old_version = uuid.uuid4()
        snapshot["aggregates"] = [{
            "id": str(listed_only_in_the_old_version),
            "model_id": str(model_id), "target_id": str(target_id),
            "physical_table_name": "agg_from_an_old_version", "status": "fresh",
            "grain": [], "creation_reason": "demand", "protected": False,
            "columns": [], "refresh_policy": None, "quantile_coverage": [],
        }]
        snapshot["aggregate_lifecycle_events"] = []

        ids = {k: uuid.uuid4() for k in (
            "protected_manual", "manual", "demand_broken", "demand_fits",
        )}
        async with factory() as s:
            # Grain "d" names a dimension the model does not have; an empty
            # grain fits any model that has a table.
            for key, grain, reason, protected in (
                ("protected_manual", ["d"], "manual", True),
                ("manual", ["d"], "manual", False),
                ("demand_broken", ["d"], "demand", False),
                ("demand_fits", [], "demand", False),
            ):
                s.add(AggregateDefinition(
                    id=ids[key], model_id=model_id, target_id=target_id,
                    physical_table_name=f"agg_{key}", status="fresh", grain=grain,
                    creation_reason=reason, protected=protected))
            await s.commit()

        async with factory() as s:
            # The production revert's steps (api/versions.py revert_to_version).
            await rehydrate_into_live(
                model_id, snapshot, s,
                mode=RehydrationMode.RESTORE,
                preserve_aggregates=True,
                preserve_pockets=True,
                restore_governance=False,
                restore_shared_calculations=False,
                actor="revert-aggregate-validity-test",
            )
            await retire_invalid_aggregates(model_id, s)
            await s.commit()

        async with factory() as verify:
            rows = {
                r.id: r for r in (await verify.execute(
                    select(AggregateDefinition)
                    .where(AggregateDefinition.model_id == model_id)
                )).scalars().all()
            }

    assert listed_only_in_the_old_version not in rows
    assert len(rows) == 4
    reason = "Grain dimension 'd' no longer exists"
    for key in ("protected_manual", "manual"):
        kept = rows[ids[key]]
        assert kept.retired_at is None, key
        assert kept.physical_table_purged_at is None, key
        # Kept, switched off, with the reason the Aggregates page shows.
        assert (kept.status, kept.invalid_reason) == ("disabled", reason), key
    broken = rows[ids["demand_broken"]]
    assert (broken.status, broken.invalid_reason) == ("retired", reason)
    assert broken.retired_at is not None
    # Absent from the reverted-to version, but it fits the model: kept, and
    # rebuilt before it serves again.
    fits = rows[ids["demand_fits"]]
    assert (fits.status, fits.retired_at, fits.is_stale) == ("fresh", None, True)


@pytest.mark.skipif(not _DB_URL, reason="no versioning DB URL configured")
@pytest.mark.asyncio
async def test_import_rebuilds_the_aggregates_that_fit_and_does_not_create_the_others(
    tenant_schema_pool,
):
    """An export carries the model's aggregates; an import checks each against
    the imported model. One that fits waits for its first build and serves
    nothing until then. One built on something the model does not have is not
    created, and the import returns it with the reason. One the exporting
    model held disabled for not fitting, and that fits here, is rebuilt too;
    one a modeller switched off stays switched off."""
    async with _isolated_schema(pool=tenant_schema_pool) as (factory, _schema):
        async with factory() as s:
            model_id = await _seed_model(s)
            project_id = (await s.execute(
                text("SELECT project_id FROM models WHERE id = :m"),
                {"m": model_id},
            )).scalar_one()
            conn_id, target_id, source_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
            s.add(ProjectConnection(
                id=conn_id, project_id=project_id, display_name="c",
                connection_type="postgresql", encrypted_credentials=b"x"))
            await s.flush()
            s.add(DataSource(id=source_id, model_id=model_id,
                             project_connection_id=conn_id, display_name="src",
                             source_type="postgresql"))
            s.add(DataTarget(id=target_id, model_id=model_id,
                             project_connection_id=conn_id,
                             target_type="postgresql", display_name="t"))
            await s.flush()
            s.add(ModelTable(
                id=uuid.uuid4(), model_id=model_id, source_id=source_id,
                table_type="dim_detail", physical_name="public.sales", alias="sales",
                display_name="Sales"))
            for name, grain, status, reason, how in (
                ("agg_src_fits", [], "fresh", None, "demand"),
                ("agg_src_unfit", ["d"], "fresh", None, "demand"),
                # Hand-built: an import does not create it either when it
                # does not fit; the export file still holds it.
                ("agg_src_manual", ["d"], "fresh", None, "manual"),
                ("agg_src_there", [], "disabled", "did not fit there", "demand"),
                ("agg_src_off", [], "disabled", None, "demand"),
            ):
                s.add(AggregateDefinition(
                    id=uuid.uuid4(), model_id=model_id, target_id=target_id,
                    physical_table_name=name, status=status, grain=grain,
                    invalid_reason=reason,
                    creation_reason=how, protected=False))
            await s.commit()

        # Only an export carries the aggregates.
        async with factory() as s:
            bundle = await snapshot_model(model_id, s, include_aggregates=True)
        assert len(bundle["aggregates"]) == 5

        async with factory() as s:
            # The arguments of an import over an existing model.
            not_imported = await rehydrate_into_live(
                model_id, bundle, s,
                force_aggregate_pending=True,
                force_pocket_stale=True,
                actor="import-aggregate-validity-test",
            )
            await s.commit()

        async with factory() as verify:
            # An import gives each aggregate table the model's own name
            # prefix; the last part of the name is kept.
            rows = {
                r.physical_table_name.rsplit("_", 1)[-1]: r for r in (await verify.execute(
                    select(AggregateDefinition)
                    .where(AggregateDefinition.model_id == model_id)
                )).scalars().all()
            }

    # The two that do not fit were not created, and the import says which and why.
    assert sorted(rows) == ["fits", "off", "there"]
    assert sorted(
        (a.physical_table_name.rsplit("_", 1)[-1], a.reason) for a in not_imported
    ) == [
        ("manual", "Grain dimension 'd' no longer exists"),
        ("unfit", "Grain dimension 'd' no longer exists"),
    ]
    warning = aggregate_not_imported_warnings("Sales", not_imported)[-1]
    assert (warning.code, warning.severity, warning.source) == (
        "model_import.aggregate_not_valid", "warning", "model_import",
    )
    assert warning.params == {
        "aggregate": not_imported[-1].physical_table_name, "model": "Sales",
        "reason": "Grain dimension 'd' no longer exists",
    }
    # Nothing built under the bundle's source serves: pending until rebuilt,
    # with no version it was built for.
    for name in ("fits", "there"):
        fits = rows[name]
        assert (
            fits.status, fits.invalid_reason, fits.retired_at,
            fits.built_for_version_id,
        ) == ("pending", None, None, None), name
    off = rows["off"]
    assert (off.status, off.invalid_reason) == ("disabled", None)
