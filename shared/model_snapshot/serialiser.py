"""Model snapshot serialiser.

Produces a JSON-friendly dict capturing every per-model row plus the
canvas layout and per-model settings. Excludes credentials, source data,
runtime logs, and tenant / project / system rows, except for the typed
project-scoped shared-calculation declarations explicitly pinned into a model
version so deployed serving never reads the mutable project recipe.
"""
from __future__ import annotations

import asyncio
import json
import uuid
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy import Text, cast, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import defer

from shared.db.calendar_caption_provenance import calendar_history_caption_ids, portable_caption_ownership
from shared.db.models import (
    AggregateColumn,
    AggregateDefinition,
    AggregateLifecycleEvent,
    AggregateRefreshPolicy,
    CalendarTable,
    ConformedDimension,
    DataQualityRule,
    DataSource,
    DataTag,
    DataTarget,
    Dimension,
    DrillThroughSet,
    EntityTranslation,
    FactGroup,
    FactGroupDimensionBinding,
    FactGroupTableBinding,
    GlossaryAttachment,
    GlossaryEntry,
    GlossarySynonym,
    HierarchyDefinition,
    HierarchyLevel,
    HierarchyLevelAttribute,
    Join,
    KPI,
    LineageMapping,
    Measure,
    Model,
    ModelAISchedulerConfig,
    ModelAliasMap,
    ModelColumn,
    ModelParameter,
    ModelSetting,
    ModelTable,
    ModelVersion,
    NamedQuery,
    NamedQueryArtifact,
    NamedQueryRefreshPolicy,
    NamedSet,
    Persona,
    PersonaTagRestriction,
    PocketDefinition,
    PocketPredicate,
    PocketRefreshPolicy,
    ProjectConnection,
    QuantileCoverage,
    RefreshSLAConfig,
    RowSecurityRule,
    SourceColumnStatistics,
    SourceJoinStatistics,
    SourceStatistics,
    ProjectCrossModelRecipe,
    UserDefinedAttribute,
    UserDefinedAttributeColumnRef,
    data_tag_columns,
)
from shared.named_query.star_expansion import (
    exposed_star_fields_by_kind,
    is_expandable_star_definition,
)
from shared.schemas.connection_type import normalize_connection_type
from shared.schemas.measure_kinds import effective_is_additive
from shared.semantic.graph_order import MODEL_JOIN_ORDER, MODEL_TABLE_ORDER
from shared.semantic.published_glossary import glossary_descriptions
from shared.recipes.schema import (
    SemanticProgramSchemaError,
    program_operand_model_ids,
    validate_semantic_program,
)
from shared.type_family import BOOLEAN, DATETIME, NUMERIC, type_family
from shared.semantic.kpi_formatter import serialize_kpi_number


# v3 (F-013-06): adds the six previously-missing model-scoped configuration
# families — model_parameters, model_alias_maps, refresh_sla_configs,
# data_quality_rules, entity_translations. (DataTag + persona_tag_restrictions
# were already folded in at v2 by H24/F-008-09.) Bumped from 2.
# v4 (Bug-7359, derived-grain routing §5.3): adds attribute_relationships —
# modeller-declared dimension key-to-detail relationships. These are PINNED
# semantic model content (declaration shape), so they travel in the snapshot.
# Runtime verification EVIDENCE and active-refresh pointers are deliberately
# EXCLUDED: they are live operational state tied to a physical artifact run, not
# model content, and are re-established by the Phase-2 verifier after rehydrate.
# Bug-10631 (2026-10-01) removed attribute relationships: new snapshots omit the
# section and the rehydrator ignores it (with a warning) in older ones.
# v5 (Bug-8615, join population governance phase G1): adds
# ``joins[].population_participation`` and ``joins[].cardinality`` — declared
# population intent and fan-out, pinned content that travels like ``join_type``. The bump is
# NOT cosmetic: the rehydrator builds its INSERT from the snapshot dict's keys,
# so a v5 snapshot carried back to a pre-G1 build would raise an opaque
# "unconsumed column names" error instead of the version gate's clear "upgrade
# Tessallite first". Older snapshots (v1-v4) still rehydrate unchanged — their
# joins omit the keys and keep their historical defaults. The deploy-time CLASSIFICATION evidence
# (``join_population_checks``) is live operational state and deliberately does
# NOT travel; it is re-established by the next deploy.
# v6 (G4): adds ``joins[].population_participation_source`` so an explicit
# modeller override cannot be mistaken for the compatibility default during a
# later source introspection pass. Missing v5 values are default-owned.
# v7 (Tessallite 2.0 Phase 1): adds explicit model-scoped ``fact_groups`` and
# their existing-table bindings. The declarations are authoring/publishing
# content; composed query execution remains a later phase.
# v8 (Tessallite 2.0 Phase 1 Audience) added ``audience_bindings``; removed by the
# 2.0 revival (Audience dropped, owner 2026-09-25; clean sheet, no old bundles).
# v9 (Tessallite 2.0 Phase 1 conformed dimensions): adds project identity
# metadata plus explicit model/fact-group/dimension bindings. The identity
# metadata is pinned in each model snapshot so later draft edits do not mutate
# a deployed version; project export/import remaps shared ids.
# v11 adds typed project-scoped shared-calculation declarations.  They are
# pinned into every participating model version for immutable publication and
# remain declaration-only until the Phase 3 composed planner is available.
# v12 makes the explicit direct ModelTable alias relationship part of the
# persisted model contract and removes the retired FactGroup/allocation and
# duplicate conformed-dimension fields.
# v13 (merge of main BA-05/BA-06 into 2.0): adds ``aggregates[].protected``.
# On main this was v7; the 2.0 series had already used v7-v12, so it is v13
# here. Snapshots without the key get the migration-0229 default in the
# rehydrator (manual aggregates protected, others not).
# v14 adds ``personas[].no_measure_access``, ``no_dimension_access`` and
# ``no_hierarchy_access``. Snapshots without the keys read as false.
# v15 adds explicit alias-column identities. Older snapshots from this branch
# also used it for calendar captions and remain readable here.
# v16 adds the calendar year-caption column and generated level-key provenance.
# v18 records ordered join key pairs.
# v19 stores persona dimension-filter keys as stable UUIDs.
SNAPSHOT_SCHEMA_VERSION = 19


class SnapshotReferenceError(ValueError):
    """A live declaration reference cannot be resolved for publication."""


async def _validate_semantic_program_references(
    tenant_db: AsyncSession,
    *,
    project_id: UUID,
    recipe_name: str,
    program: dict[str, Any],
) -> None:
    """Resolve a typed shared calculation before it becomes a ModelVersion.

    The refusal names the calculation and says how to repair it, in the words
    Model Health uses.
    """
    from shared.semantic.model_validator import (
        SHARED_CALCULATION,
        shared_calculation_reason,
    )

    reason = await shared_calculation_reason(
        tenant_db, project_id, program, kind=SHARED_CALCULATION
    )
    if reason:
        raise SnapshotReferenceError(
            f"shared calculation '{recipe_name}' cannot be published. {reason}"
        )


def _j(value: Any) -> Any:
    """Coerce SQLAlchemy / UUID / datetime values into JSON-friendly types."""
    if value is None:
        return None
    if isinstance(value, UUID):
        return str(value)
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, Decimal):
        if not value.is_finite():
            raise ValueError("Snapshot numeric value must be finite")
        # NUMERIC is transported exactly; readers recover its declared type.
        return str(value)
    if isinstance(value, (list, tuple)):
        return [_j(v) for v in value]
    if isinstance(value, dict):
        return {str(k): _j(v) for k, v in value.items()}
    return value


_GLOSSARY_SOURCE_VALUES = ("sample_values",)
_COLUMN_STATISTIC_SOURCE_VALUES = ("min_value", "max_value", "top_values")


def without_sampled_source_values(snapshot: Any) -> Any:
    """Project legacy snapshots onto the definition-only export contract."""
    if not isinstance(snapshot, dict):
        return snapshot

    def without_fields(row: Any, fields: tuple[str, ...]) -> Any:
        return {key: value for key, value in row.items() if key not in fields} if isinstance(row, dict) else row

    result = dict(snapshot)
    if isinstance(entries := snapshot.get("glossary_entries"), list):
        result["glossary_entries"] = [without_fields(row, _GLOSSARY_SOURCE_VALUES) for row in entries]
    if isinstance(statistics := snapshot.get("source_statistics"), list):
        result["source_statistics"] = [
            {**row, "columns": [without_fields(column, _COLUMN_STATISTIC_SOURCE_VALUES) for column in columns]}
            if isinstance(row, dict) and isinstance(columns := row.get("columns"), list) else row
            for row in statistics
        ]
    return result


def _row_to_dict(row: Any, *, exclude: tuple[str, ...] = ()) -> dict[str, Any]:
    """ORM row -> dict using SQLAlchemy column keys."""
    out: dict[str, Any] = {}
    for col in row.__table__.columns:
        name = col.key
        if name in exclude:
            continue
        value = getattr(row, name)
        if isinstance(row, Join) and name == "key_pairs" and value is None:
            continue
        # KPI targets also cross Save/deploy/revert and export as JSON.
        out[name] = serialize_kpi_number(value) if isinstance(row, KPI) and name == "target_value" else _j(value)
    return out


#: Public alias for the snapshot row normaliser (Bug-8250 re-gate).
#:
#: ``shared.deployed_definition_drift`` compares LIVE ORM rows against the rows
#: stored in a deployed snapshot. Those two sides are only comparable if they
#: are normalised by the SAME function — a second, near-identical normaliser is
#: exactly how a comparison silently stops catching a field. Exported here so
#: the drift checker uses this module's normalisation rather than reproducing
#: it, and so any future change to ``_j`` reaches both sides at once.
row_to_snapshot_dict = _row_to_dict


def _deployed_named_query_output_columns(
    named_query: dict[str, Any],
    snapshot: dict[str, Any],
) -> list[dict[str, str]]:
    """Return the catalogue schema pinned into a deployed Named Query row.

    Authoring cannot derive the width of ``SELECT *`` and stores a single
    ``*`` placeholder. Deployment has the complete snapshot, so Bug-9180
    expands that placeholder from the exact field enumeration used by the
    refresh/live population compiler. Explicit projections retain their
    authoring-time metadata.
    """
    current = named_query.get("output_columns")
    if not is_expandable_star_definition(
        str(named_query.get("definition_sql") or "")
    ):
        return current if isinstance(current, list) else []

    snapshot_columns = {
        str(row["id"]): row
        for row in snapshot.get("columns") or []
        if isinstance(row, dict) and row.get("id") is not None
    }
    attributes = {
        str(row["id"]): row
        for row in snapshot.get("user_defined_attributes") or []
        if isinstance(row, dict) and row.get("id") is not None
    }
    dimensions, measures = exposed_star_fields_by_kind(snapshot)
    output: list[dict[str, str]] = []

    for dimension in dimensions:
        source = snapshot_columns.get(str(dimension.get("source_column_id")))
        data_type = dimension.get("data_type")
        if not data_type and source is not None:
            data_type = source.get("data_type")
        attribute = attributes.get(str(dimension.get("user_defined_attribute_id")))
        if not data_type and attribute is not None:
            data_type = attribute.get("output_data_type")
        family = type_family(data_type)
        if family == NUMERIC:
            output_type = "number"
        elif family == BOOLEAN:
            output_type = "boolean"
        elif family == DATETIME:
            normalized = str(data_type or "").strip().lower()
            output_type = "date" if normalized == "date" else "timestamp"
        else:
            output_type = "string"
        output.append({"name": str(dimension["name"]), "type": output_type})

    output.extend(
        {"name": str(measure["name"]), "type": "number"}
        for measure in measures
    )
    return output


def _statistics_snapshot(
    row: SourceStatistics | SourceColumnStatistics | SourceJoinStatistics,
    *,
    exclude: tuple[str, ...] = (),
) -> dict[str, Any]:
    # Retained values and their observation time travel together. Connector
    # diagnostics can contain source details and must stay out of exports;
    # column source values are definition-only export exclusions.
    result = _row_to_dict(row, exclude=("created_at", "updated_at", "last_error", *exclude))
    if row.last_error:
        result["last_error"] = "Source statistics probe failed."
    return result


def _merge_effective_descriptions(snap: dict[str, Any]) -> None:
    """Add curated text to the authoring snapshot before export."""
    descriptions = glossary_descriptions(snap, None)
    for family, overrides in descriptions.items():
        for row in snap.get(family) or ():
            row["effective_description"] = overrides.get(str(row.get("id"))) or row.get("description") or ""


async def _version_rows(model_id: UUID, tenant_db: AsyncSession) -> list[dict[str, Any]]:
    """Every saved version of the model, with its stored snapshot, for an export.

    A model's history can hold tens of megabytes of snapshots. Decoding them
    is processor work that would keep the service from answering anyone else,
    so the snapshots are read as text and decoded one version at a time on a
    worker thread; the event loop keeps serving meanwhile. The rows are the
    same as ``_row_to_dict`` gives for the full row.
    """
    versions_q = await tenant_db.execute(
        select(ModelVersion)
        .options(defer(ModelVersion.snapshot_json, raiseload=True))
        .where(ModelVersion.model_id == model_id)
        .order_by(ModelVersion.version_number)
    )
    versions = list(versions_q.scalars().all())
    texts_q = await tenant_db.execute(
        select(ModelVersion.id, cast(ModelVersion.snapshot_json, Text))
        .where(ModelVersion.model_id == model_id)
    )
    texts = {version_id: text for version_id, text in texts_q.all()}
    rows: list[dict[str, Any]] = []
    for version in versions:
        row: dict[str, Any] = {}
        for col in version.__table__.columns:
            if col.name != "snapshot_json":
                row[col.name] = _j(getattr(version, col.name))
                continue
            text = texts.get(version.id)
            row[col.name] = (
                None if text is None else await asyncio.to_thread(
                    lambda encoded: without_sampled_source_values(json.loads(encoded)), text,
                )
            )
        rows.append(row)
    return rows


async def snapshot_aggregates(
    model_id: UUID, tenant_db: AsyncSession
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """The model's aggregates and their lifecycle events, as an export carries them.

    Aggregates only accelerate and are not part of the model, so a saved
    model version does not hold them. An export does: the import checks each
    one against the imported model and rebuilds the ones that fit.
    """
    # Bug-10129: exclude retired aggregates — they are dead optimizer state, not
    # part of the model contract. The rehydrator marks DB-only orphans as retired
    # on import and never reads retired rows from the snapshot.
    aggs_q = await tenant_db.execute(
        select(AggregateDefinition)
        .where(
            AggregateDefinition.model_id == model_id,
            AggregateDefinition.status != "retired",
        )
        .order_by(AggregateDefinition.created_at, AggregateDefinition.id)
    )
    aggs = list(aggs_q.scalars().all())
    agg_dicts: list[dict[str, Any]] = []
    for agg in aggs:
        a_dict = _row_to_dict(
            agg,
            exclude=(
                "created_at", "updated_at", "last_refreshed_at", "retired_at",
                "source_row_count", "agg_row_count",
                # Derived-grain (Bug-7359, §5.3): active_refresh_run_id is a LIVE
                # pointer to a physical run that will not exist after import/
                # clone/rehydrate, so it is snapshot-EXCLUDED and re-earned by a
                # rebuild. The manifests (grain_keys/attribute_edges/
                # passenger_columns) DO travel as descriptive build metadata.
                "active_refresh_run_id",
                # F-013-02 (Bug-8250): built_for_version_id/built_for_epoch are LIVE
                # build metadata tied to a physical run that will not exist after
                # import/clone/rehydrate. Snapshot-EXCLUDED and re-earned by a
                # rebuild — a rehydrated aggregate has no build for the current
                # version and stays non-servable until it rebuilds.
                "built_for_version_id",
                "built_for_epoch", "reuse_version_id", "reuse_epoch", "build_select_sql",
                # Bug-8481: physical target/connection routing identity is LIVE
                # build metadata. A snapshot has no table at that location and
                # must re-earn the binding through a successful rebuild.
                "built_for_storage_binding",
                # Bug-8602: the SOURCE routing identity is LIVE build metadata
                # for the same reason as the storage one — a rehydrated
                # aggregate has no rows read from any recorded database and must
                # re-earn the binding through a successful rebuild.
                "built_for_source_binding",
                "built_from_source_tables", "source_update_epoch", "source_invalidated_at",
                "source_update_retry_at", "source_update_build", "source_update_was_servable",
                "built_from_source_connection_id",
                "built_for_population_fingerprint",
                # Bug-7903: refresh_prior_status is LIVE in-flight refresh state
                # (the durable pre-refresh status snapshot). The rehydrator SETS it
                # itself when it forces active/disabled aggregates to pending on
                # import, so a stale exported value must never override that.
                "refresh_prior_status",
            ),
        )
        # Bug-7903 (Fable MED #5): export the EFFECTIVE status, not the transient
        # in-flight "pending". A refresh may be mid-flight when the bundle is
        # exported, holding status=="pending" with the true prior status durable in
        # refresh_prior_status. Exporting raw "pending" would launder a "disabled"
        # aggregate through an export→import chain into "fresh" (the prior is lost
        # in the pending state, and the rehydrator only records active/disabled
        # priors). Substitute the durable prior status so a bundle always carries
        # the aggregate's settled user-visible status.
        _prior = getattr(agg, "refresh_prior_status", None)
        if a_dict.get("status") in ("pending", "invalid") and _prior in ("fresh", "disabled"):
            a_dict["status"] = _prior
        cols_q = await tenant_db.execute(
            select(AggregateColumn)
            .where(AggregateColumn.aggregate_definition_id == agg.id)
            .order_by(AggregateColumn.id)
        )
        a_dict["columns"] = [_row_to_dict(c) for c in cols_q.scalars().all()]
        policy_q = await tenant_db.execute(
            select(AggregateRefreshPolicy)
            .where(AggregateRefreshPolicy.aggregate_definition_id == agg.id)
        )
        policy = policy_q.scalar_one_or_none()
        a_dict["refresh_policy"] = (
            _row_to_dict(policy, exclude=("created_at", "updated_at")) if policy else None
        )
        # Bug-7852 / Bug-6969: include QuantileCoverage rows so the proof-
        # carrying coverage travels with export/import/version snapshots.
        # The consumer's proof gate reads from the DB, so rehydrate must
        # recreate these rows for the imported aggregate to be routable.
        qc_q = await tenant_db.execute(
            select(QuantileCoverage)
            .where(QuantileCoverage.aggregate_definition_id == agg.id)
            .order_by(QuantileCoverage.id)
        )
        a_dict["quantile_coverage"] = [
            _row_to_dict(qc, exclude=(
                "created_at", "updated_at",
                # refresh_run_id references AggregateRefreshRun which is NOT
                # serialised — rehydrating it would insert a dangling FK and
                # break import/restore (Bug-7852 R1 fix, finding 2).
                "refresh_run_id",
            ))
            for qc in qc_q.scalars().all()
        ]
        agg_dicts.append(a_dict)
    agg_ids = [a.id for a in aggs] or [uuid.uuid4()]
    # Bug-10129: scope to the exported (non-retired) aggregate set.
    lifecycle_q = await tenant_db.execute(
        select(AggregateLifecycleEvent)
        .where(
            AggregateLifecycleEvent.model_id == model_id,
            or_(
                AggregateLifecycleEvent.aggregate_id.in_(agg_ids),
                AggregateLifecycleEvent.aggregate_id.is_(None),
            ),
        )
        .order_by(AggregateLifecycleEvent.occurred_at, AggregateLifecycleEvent.id)
    )
    return agg_dicts, [_row_to_dict(e) for e in lifecycle_q.scalars().all()]


async def snapshot_governance(model_id: UUID, tenant_db: AsyncSession) -> dict[str, Any]:
    """Read live access policies without validating the mutable definition.

    Shared by full snapshots and publication's unlocked-bind recheck. A broken
    draft must not prevent restoring a valid saved definition.
    """
    personas = list((await tenant_db.execute(
        select(Persona).where(Persona.model_id == model_id)
        .order_by(Persona.created_at, Persona.id)
    )).scalars().all())
    tags = list((await tenant_db.execute(
        select(DataTag).where(DataTag.model_id == model_id)
        .order_by(DataTag.created_at, DataTag.id)
    )).scalars().all())
    tag_columns = await tenant_db.execute(
        select(data_tag_columns.c.tag_id, data_tag_columns.c.model_column_id)
        .where(data_tag_columns.c.tag_id.in_([t.id for t in tags]))
        .order_by(data_tag_columns.c.tag_id, data_tag_columns.c.model_column_id)
    )
    cols_by_tag: dict[str, list[str]] = {}
    for tag_id, column_id in tag_columns.all():
        cols_by_tag.setdefault(str(tag_id), []).append(str(column_id))
    restrictions = await tenant_db.execute(
        select(PersonaTagRestriction)
        .where(PersonaTagRestriction.persona_id.in_([p.id for p in personas]))
        .order_by(PersonaTagRestriction.persona_id, PersonaTagRestriction.data_tag_id)
    )
    rules = await tenant_db.execute(
        select(RowSecurityRule).where(RowSecurityRule.model_id == model_id)
        .order_by(RowSecurityRule.created_at, RowSecurityRule.id)
    )
    return {
        # The wire format carries the reserved Technical identity as its
        # name and slug. The stored marker governs the live model.
        "personas": [
            _row_to_dict(p, exclude=("created_at", "updated_at", "is_builtin_technical"))
            for p in personas
        ],
        "data_tags": [{**_row_to_dict(t, exclude=("created_at",)),
                       "column_ids": cols_by_tag.get(str(t.id), [])} for t in tags],
        "persona_tag_restrictions": [_row_to_dict(r) for r in restrictions.scalars().all()],
        "row_security_rules": [_row_to_dict(r, exclude=("created_at", "updated_at"))
                               for r in rules.scalars().all()],
    }


def with_saved_version_policy(snapshot: dict[str, Any], model: Model) -> dict[str, Any]:
    """Record the current persona requirement as historical Git review metadata.

    It belongs outside the restorable model fields. Add it only when creating
    a version from current state, never when reading an existing version.
    """
    return {**snapshot, "require_persona": bool(model.require_persona)}


async def snapshot_model(
    model_id: UUID,
    tenant_db: AsyncSession,
    *,
    include_versions: bool = False,
    include_aggregates: bool = False,
) -> dict[str, Any]:
    """Walk every per-model table and produce the snapshot dict.

    ``include_aggregates`` is for exports: a saved model version never holds
    the model's aggregates (see :func:`snapshot_aggregates`). Exports also carry
    verified caption ownership from calendar history, which is local to the
    source model and absent from a portable bundle.

    Deterministic ordering: rows are sorted by (created_at, id) so the
    *model-state* portion of two snapshots of the same state is
    byte-identical.

    Bug-8605 exception: ``tables`` and ``joins`` sort by ``id`` alone, matching
    ``shared/semantic/graph_order.py``'s canonical graph order. Those two
    families feed the FROM anchor and the JOIN expansion, so the snapshot's
    stored list order must BE the canonical order — otherwise the system
    carries two different orders for the same rows and a consumer that trusts
    list order anchors somewhere the builders do not. ``created_at`` cannot be
    the shared key because it is excluded from the row bodies below and
    ``rehydrate_into_live`` re-stamps it on every revert; ``id`` survives both.

    The top-level ``exported_at`` field is a wall-clock
    timestamp and therefore differs between any two calls; it is excluded
    from rehydrate (F-013-15). Callers comparing snapshots for "did the
    model change" must drop ``exported_at`` (and ``schema_version``) first
    — see ``shared.model_snapshot.differ.diff_snapshots`` which already
    ignores both metadata keys.
    """
    model = await tenant_db.get(Model, model_id)
    if model is None:
        raise ValueError(f"Model {model_id} not found")

    snap: dict[str, Any] = {
        "schema_version": SNAPSHOT_SCHEMA_VERSION,
        "exported_at": datetime.now(timezone.utc).isoformat(),
        "model": _row_to_dict(
            model,
            exclude=(
                "created_at",
                "updated_at",
                "deployed_version_id",
                "last_published_version_id",
                "last_deployed_at",
                "deploy_epoch",
                "public_glossary_policy",
                "require_persona",
                # Bug-8708: predictive build stamps identify an optimizer
                # artifact, not model definition state. Exporting either half
                # lets an imported/reverted model claim that its current
                # deployment was already considered by the optimizer.
                "predictive_built_for_version_id",
                "predictive_built_for_epoch",
                # Bug-7982 R7 (review round 3, B3): same monotonic-counter
                # contract as deploy_epoch — carrying data_epoch in the snapshot
                # let a revert move the KPI cache key BACKWARDS and re-serve a
                # pre-refresh scorecard value. Symmetric with the rehydrate
                # exclusion (_MODEL_SCALAR_EXCLUDE).
                "data_epoch",
                "security_epoch",
                "source_update_epoch",
                # Bug-9023: the data-freshness date is runtime state set by the
                # refresh sweep; a snapshot must never carry or restore it.
                "data_refreshed_at",
                # Bug-7787 §6.3: draft control metadata, not model shape. The
                # destination re-earns its own dependency_revision via the
                # mutation lock after rehydrate/import; carrying a stale counter
                # in the snapshot would race it. Symmetric with the rehydrate
                # exclusion (_MODEL_SCALAR_EXCLUDE).
                "dependency_revision",
            ),
        ),
    }

    # Tables + columns
    tables_q = await tenant_db.execute(
        select(ModelTable)
        .where(ModelTable.model_id == model_id)
        .order_by(*MODEL_TABLE_ORDER)  # Bug-8605: canonical graph order
    )
    tables = list(tables_q.scalars().all())
    snap["tables"] = [_row_to_dict(t, exclude=("created_at", "updated_at")) for t in tables]

    table_ids = [t.id for t in tables] or [uuid.uuid4()]  # avoid empty-IN
    cols_q = await tenant_db.execute(
        select(ModelColumn)
        .where(ModelColumn.model_table_id.in_(table_ids))
        .order_by(ModelColumn.model_table_id, ModelColumn.id)
    )
    snap["columns"] = [
        _row_to_dict(c, exclude=("created_at", "updated_at"))
        for c in cols_q.scalars().all()
    ]

    # User-defined attributes + their column refs
    udas_q = await tenant_db.execute(
        select(UserDefinedAttribute)
        .where(UserDefinedAttribute.model_id == model_id)
        .order_by(UserDefinedAttribute.created_at, UserDefinedAttribute.id)
    )
    udas = list(udas_q.scalars().all())
    snap["user_defined_attributes"] = [
        _row_to_dict(u, exclude=("created_at", "updated_at")) for u in udas
    ]
    uda_ids = [u.id for u in udas] or [uuid.uuid4()]
    refs_q = await tenant_db.execute(
        select(UserDefinedAttributeColumnRef)
        .where(UserDefinedAttributeColumnRef.attribute_id.in_(uda_ids))
        .order_by(UserDefinedAttributeColumnRef.id)
    )
    snap["uda_column_refs"] = [_row_to_dict(r) for r in refs_q.scalars().all()]

    # Joins
    joins_q = await tenant_db.execute(
        select(Join)
        .where(Join.model_id == model_id)
        .order_by(*MODEL_JOIN_ORDER)  # Bug-8605: canonical graph order
    )
    snap["joins"] = [_row_to_dict(j, exclude=("created_at", "updated_at")) for j in joins_q.scalars().all()]

    # Hierarchies + nested structures
    hier_q = await tenant_db.execute(
        select(HierarchyDefinition)
        .where(HierarchyDefinition.model_id == model_id)
        .order_by(HierarchyDefinition.created_at, HierarchyDefinition.id)
    )
    hierarchies = list(hier_q.scalars().all())
    history_caption_ids = {}
    if include_aggregates and any((h.date_config or {}).get("generated_level_keys") for h in hierarchies):
        history_caption_ids = await calendar_history_caption_ids(tenant_db, model_id)
    hierarchy_dicts: list[dict[str, Any]] = []
    for h in hierarchies:
        h_dict = _row_to_dict(h, exclude=("created_at", "updated_at"))
        levels_q = await tenant_db.execute(
            select(HierarchyLevel)
            .where(HierarchyLevel.hierarchy_id == h.id)
            .order_by(HierarchyLevel.ordinal, HierarchyLevel.id)
        )
        levels = list(levels_q.scalars().all())
        h_dict["levels"] = []
        levels_and_attributes = []
        for lvl in levels:
            l_dict = _row_to_dict(lvl, exclude=("created_at", "updated_at"))
            attrs_q = await tenant_db.execute(
                select(HierarchyLevelAttribute)
                .where(HierarchyLevelAttribute.level_id == lvl.id)
                .order_by(HierarchyLevelAttribute.id)
            )
            attributes = attrs_q.scalars().all()
            l_dict["attributes"] = [_row_to_dict(a) for a in attributes]
            h_dict["levels"].append(l_dict)
            levels_and_attributes.append((lvl, attributes))
        if include_aggregates:
            h_dict["date_config"] = portable_caption_ownership(
                h.date_config, levels_and_attributes, history_caption_ids,
            )
        hierarchy_dicts.append(h_dict)
    snap["hierarchies"] = hierarchy_dicts

    # Dimensions + measures
    dims_q = await tenant_db.execute(
        select(Dimension)
        .where(Dimension.model_id == model_id)
        .order_by(Dimension.created_at, Dimension.id)
    )
    snap["dimensions"] = [
        _row_to_dict(d, exclude=("created_at", "updated_at"))
        for d in dims_q.scalars().all()
    ]

    meas_q = await tenant_db.execute(
        select(Measure)
        .where(Measure.model_id == model_id)
        .order_by(Measure.created_at, Measure.id)
    )
    measures = list(meas_q.scalars().all())
    snap["measures"] = [
        {
            **_row_to_dict(m, exclude=("created_at", "updated_at", "non_additive_declared")),
            "is_additive": effective_is_additive(m) is not False,
            **({"non_additive_declared": True} if m.non_additive_declared else {}),
        }
        for m in measures
    ]
    measure_ids = [m.id for m in measures] or [uuid.uuid4()]

    # Fact-group declarations (Tessallite 2.0 Phase 1). Groups deliberately
    # point at the existing model-table rows instead of carrying a second
    # catalog. Keep nested bindings in the immutable snapshot so later draft
    # edits cannot change a saved version.
    fact_groups_q = await tenant_db.execute(
        select(FactGroup)
        .where(FactGroup.model_id == model_id)
        .order_by(FactGroup.created_at, FactGroup.id)
    )
    fact_groups = list(fact_groups_q.scalars().all())
    fact_group_dicts: list[dict[str, Any]] = []
    for group in fact_groups:
        group_dict = _row_to_dict(group, exclude=("created_at", "updated_at"))
        bindings_q = await tenant_db.execute(
            select(FactGroupTableBinding)
            .where(FactGroupTableBinding.fact_group_id == group.id)
            .order_by(FactGroupTableBinding.model_table_id, FactGroupTableBinding.id)
        )
        group_dict["table_bindings"] = [
            _row_to_dict(binding, exclude=("created_at", "updated_at"))
            for binding in bindings_q.scalars().all()
        ]
        fact_group_dicts.append(group_dict)
    snap["fact_groups"] = fact_group_dicts

    # Project conformed-dimension declarations.  The live identity is
    # project-scoped, but a model snapshot carries a pinned copy of its
    # identity metadata and only the explicit bindings used by this model.
    # No names/captions are resolved here and no composition plan is built.
    conformed_bindings_q = await tenant_db.execute(
        select(FactGroupDimensionBinding)
        .where(FactGroupDimensionBinding.model_id == model_id)
        .order_by(
            FactGroupDimensionBinding.conformed_dimension_id,
            FactGroupDimensionBinding.fact_group_id,
            FactGroupDimensionBinding.id,
        )
    )
    conformed_bindings = list(conformed_bindings_q.scalars().all())
    conformed_ids = [b.conformed_dimension_id for b in conformed_bindings] or [uuid.uuid4()]
    conformed_q = await tenant_db.execute(
        select(ConformedDimension)
        .where(
            ConformedDimension.id.in_(conformed_ids),
            ConformedDimension.project_id == model.project_id,
        )
        .order_by(ConformedDimension.created_at, ConformedDimension.id)
    )
    identities = {identity.id: identity for identity in conformed_q.scalars().all()}
    conformed_declarations: list[dict[str, Any]] = []
    grouped_bindings: dict[UUID, list[FactGroupDimensionBinding]] = {}
    for binding in conformed_bindings:
        if binding.conformed_dimension_id not in identities:
            raise ValueError(
                f"ConformedDimension {binding.conformed_dimension_id} is missing "
                "from its project identity while snapshotting model "
                f"{model_id}"
            )
        grouped_bindings.setdefault(binding.conformed_dimension_id, []).append(binding)
    for identity_id, identity in identities.items():
        declaration = _row_to_dict(identity, exclude=("created_at", "updated_at"))
        declaration["bindings"] = [
            _row_to_dict(binding, exclude=("created_at", "updated_at"))
            for binding in grouped_bindings.get(identity_id, [])
        ]
        conformed_declarations.append(declaration)
    snap["conformed_dimensions"] = conformed_declarations

    # Independent shared calculations are pinned in their operand models.
    # A composite measure's recipe is plain definition data: pin it only in
    # the home model that owns its linked measure, never in operand snapshots.
    semantic_recipes_q = await tenant_db.execute(
        select(ProjectCrossModelRecipe)
        .where(
            ProjectCrossModelRecipe.project_id == model.project_id,
            ProjectCrossModelRecipe.semantic_program.is_not(None),
        )
        .order_by(ProjectCrossModelRecipe.name, ProjectCrossModelRecipe.id)
    )
    semantic_programs: list[dict[str, Any]] = []
    # The measure FK, not recipe kind or name, proves the home link. A recipe
    # linked by several measures has no unambiguous home and cannot publish.
    # Only the calculations this model takes part in are checked here, so a
    # broken calculation of another model never blocks this model's Save.
    linked_rows = (
        await tenant_db.execute(
            select(Measure.semantic_program_id, Measure.model_id, Measure.id, Measure.name)
            .join(Model, Model.id == Measure.model_id)
            .where(
                Model.project_id == model.project_id,
                Measure.semantic_program_id.is_not(None),
            )
        )
    ).all()
    composite_links: dict[str, list[tuple[str, str, str]]] = {}
    for program_id, home_model_id, measure_id, measure_name in linked_rows:
        composite_links.setdefault(str(program_id), []).append(
            (str(home_model_id), str(measure_id), measure_name)
        )
    shared_homes = sorted(
        name
        for links in composite_links.values() if len(links) > 1
        for home_model_id, _measure_id, name in links if home_model_id == str(model_id)
    )
    if shared_homes:
        raise SnapshotReferenceError(
            "composite measure "
            + ", ".join(f"'{name}'" for name in shared_homes)
            + " shares its definition with another measure. Give each "
            "composite measure its own definition."
        )
    composite_program_ids = {
        program_id for program_id, links in composite_links.items()
        if len(links) == 1 and str(model_id) == links[0][0]
    }
    for recipe in semantic_recipes_q.scalars().all():
        if str(recipe.id) in composite_links and str(recipe.id) not in composite_program_ids:
            continue
        if str(recipe.id) not in composite_program_ids and str(
            model_id
        ) not in program_operand_model_ids(recipe.semantic_program):
            continue
        try:
            validate_semantic_program(recipe.semantic_program)
        except SemanticProgramSchemaError as exc:
            raise SnapshotReferenceError(
                f"shared calculation '{recipe.name}' cannot be published: the "
                f"definition is not valid ({exc}). Edit the shared calculation "
                "and save it again."
            ) from exc
        if str(recipe.id) in composite_program_ids:
            # A composite measure of this model: the refusal names the measure
            # and says how to repair it, in the words Model Health uses.
            from shared.semantic.model_validator import composite_measure_reason

            home_measure = await tenant_db.get(
                Measure, UUID(composite_links[str(recipe.id)][0][1])
            )
            reason = await composite_measure_reason(tenant_db, home_measure)
            if reason:
                raise SnapshotReferenceError(
                    f"composite measure '{home_measure.name}' is invalid. {reason}"
                )
        else:
            await _validate_semantic_program_references(
                tenant_db,
                project_id=model.project_id,
                recipe_name=recipe.name,
                program=recipe.semantic_program,
            )
        declaration = {
            "id": str(recipe.id),
            "name": recipe.name,
            "description": recipe.description,
            "parameters": _j(recipe.parameters or []),
            "semantic_program": _j(recipe.semantic_program),
            "notes": recipe.notes,
        }
        if str(recipe.id) in composite_program_ids:
            declaration["home_measure_id"] = composite_links[str(recipe.id)][0][1]
        semantic_programs.append(declaration)
    snap["semantic_programs"] = semantic_programs

    # Named sets
    ns_q = await tenant_db.execute(
        select(NamedSet)
        .where(NamedSet.model_id == model_id)
        .order_by(NamedSet.created_at, NamedSet.id)
    )
    snap["named_sets"] = [
        _row_to_dict(ns, exclude=("created_at", "updated_at"))
        for ns in ns_q.scalars().all()
    ]

    # Named Queries (definition + artifact identity pointer + refresh policy).
    # The DEFINITION travels (governed model content); the artifact pointer
    # carries ONLY the physical identity (table name, schema, target, status)
    # plus the row manifest and liveness pointer — the manifest travels
    # UNTRUSTED exactly like the pocket row_manifest: the rehydrator clears
    # the liveness pointer and forces ``stale``, so a travelled manifest can
    # never admit a rehydrated artifact under row security (the serve-time
    # gate requires status=fresh AND the version binding, both re-earned by a
    # rebuild).
    nq_q = await tenant_db.execute(
        select(NamedQuery)
        .where(NamedQuery.model_id == model_id)
        .order_by(NamedQuery.created_at, NamedQuery.id)
    )
    nq_dicts: list[dict[str, Any]] = []
    for nq in nq_q.scalars().all():
        nq_dict = _row_to_dict(nq, exclude=("created_at", "updated_at"))
        nq_dict["output_columns"] = _deployed_named_query_output_columns(
            nq_dict, snap,
        )
        art = await tenant_db.execute(
            select(NamedQueryArtifact).where(
                NamedQueryArtifact.named_query_id == nq.id
            )
        )
        art_row = art.scalar_one_or_none()
        if art_row is not None:
            nq_dict["artifact"] = {
                "physical_table_name": art_row.physical_table_name,
                "target_schema": art_row.target_schema,
                "status": art_row.status,
                "row_manifest": art_row.row_manifest,
                "active_refresh_run_id": (
                    str(art_row.active_refresh_run_id)
                    if art_row.active_refresh_run_id
                    else None
                ),
                "target_id": str(art_row.target_id),
            }
        else:
            nq_dict["artifact"] = None
        pol = await tenant_db.execute(
            select(NamedQueryRefreshPolicy).where(
                NamedQueryRefreshPolicy.named_query_id == nq.id
            )
        )
        pol_row = pol.scalar_one_or_none()
        nq_dict["refresh_policy"] = (
            {
                "cron_expression": pol_row.cron_expression,
                "is_enabled": pol_row.is_enabled,
            }
            if pol_row is not None
            else None
        )
        nq_dicts.append(nq_dict)
    snap["named_queries"] = nq_dicts

    # KPIs
    kpi_q = await tenant_db.execute(
        select(KPI)
        .where(KPI.model_id == model_id)
        .order_by(KPI.created_at, KPI.id)
    )
    snap["kpis"] = [
        _row_to_dict(k, exclude=("created_at", "updated_at"))
        for k in kpi_q.scalars().all()
    ]

    # Drill-through sets (one optional row per measure; v2)
    drill_q = await tenant_db.execute(
        select(DrillThroughSet)
        .where(DrillThroughSet.measure_id.in_(measure_ids))
        .order_by(DrillThroughSet.created_at, DrillThroughSet.id)
    )
    snap["drill_through_sets"] = [
        _row_to_dict(d, exclude=("created_at", "updated_at"))
        for d in drill_q.scalars().all()
    ]

    # Sources + targets (by id; the project_connection_id reference travels
    # but the connection itself stays in project_connections — credentials
    # never leave the source DB).
    sources_q = await tenant_db.execute(
        select(DataSource)
        .where(DataSource.model_id == model_id)
        .order_by(DataSource.created_at, DataSource.id)
    )
    sources = list(sources_q.scalars().all())
    connection_types: dict[UUID, str] = {}
    connection_ids = {s.project_connection_id for s in sources if s.project_connection_id}
    if connection_ids:
        connection_types = {
            row.id: row.connection_type
            for row in (
                await tenant_db.execute(
                    select(ProjectConnection.id, ProjectConnection.connection_type).where(
                        ProjectConnection.id.in_(connection_ids)
                    )
                )
            ).all()
        }
    snap["data_sources"] = []
    for s in sources:
        row = _row_to_dict(s, exclude=("created_at", "updated_at"))
        # The connector type belongs to the referenced connection. The stored
        # DataSource copy is retained only as a compatibility field for older
        # readers; a snapshot written now carries the connection's type.
        connection_type = connection_types.get(s.project_connection_id)
        if connection_type:
            row["source_type"] = normalize_connection_type(connection_type)
        snap["data_sources"].append(row)
    source_ids = [s.id for s in sources] or [uuid.uuid4()]
    targets_q = await tenant_db.execute(
        select(DataTarget)
        .where(DataTarget.model_id == model_id)
        .order_by(DataTarget.created_at, DataTarget.id)
    )
    snap["data_targets"] = []
    for t in targets_q.scalars().all():
        row = _row_to_dict(t, exclude=("created_at", "updated_at"))
        # Bug-8790: strip the deprecated config.project_id from serialised
        # snapshots so exports, imports, and clones do not carry a second
        # project authority.
        config = row.get("config", {})
        if isinstance(config, dict) and "project_id" in config:
            config.pop("project_id")
        snap["data_targets"].append(row)

    # Calendar tables (per-data-source; v2)
    cal_q = await tenant_db.execute(
        select(CalendarTable)
        .where(CalendarTable.data_source_id.in_(source_ids))
        .order_by(CalendarTable.created_at, CalendarTable.id)
    )
    snap["calendar_tables"] = [
        _row_to_dict(c, exclude=("created_at", "updated_at"))
        for c in cal_q.scalars().all()
    ]

    # Lineage mappings
    lineage_q = await tenant_db.execute(
        select(LineageMapping)
        .where(LineageMapping.model_id == model_id)
        .order_by(LineageMapping.id)
    )
    snap["lineage_mappings"] = [_row_to_dict(l) for l in lineage_q.scalars().all()]


    # ----- v2 additions (Bug-106) -----------------------------------------
    snap.update(await snapshot_governance(model_id, tenant_db))

    # Pockets + nested predicates + nested refresh_policy (v2)
    pockets_q = await tenant_db.execute(
        select(PocketDefinition)
        .where(PocketDefinition.model_id == model_id)
        .order_by(PocketDefinition.created_at, PocketDefinition.id)
    )
    pockets = list(pockets_q.scalars().all())
    pocket_dicts: list[dict[str, Any]] = []
    for p in pockets:
        p_dict = _row_to_dict(
            p,
            exclude=(
                "created_at", "updated_at", "retired_at",
                "last_refresh_at", "last_access_at", "last_match_at",
                "hit_count", "time_saved_ms_total",
                # Derived-grain (Bug-7359, §5.3): active_refresh_run_id is a LIVE
                # pointer, snapshot-EXCLUDED + re-earned by a rebuild.
                # row_manifest travels UNTRUSTED: it is security-load-bearing at
                # serve time (Bug-8018/Bug-8393) but the query-router only trusts
                # it while its build_refresh_run_id matches this pointer, and the
                # pointer is excluded here and cleared on import — so a travelled
                # manifest can never admit an imported pocket under row security.
                # Excluding the pointer is what makes that safe; do not start
                # carrying it.
                "active_refresh_run_id",
                # F-013-03 (Bug-8250): built-for binding is LIVE build metadata,
                # snapshot-EXCLUDED + re-earned by a rebuild (same as the aggregate
                # columns). A rehydrated pocket has no build for the current
                # version and stays non-servable until it rebuilds.
                "built_for_version_id",
                "built_for_epoch", "reuse_version_id", "reuse_epoch", "build_select_sql", "publication_rebuild",
                "built_from_source_tables", "source_update_epoch", "source_invalidated_at",
                "source_update_retry_at", "source_update_build", "source_update_was_servable",
                "built_from_source_connection_id", "source_update_previous_manifest",
                "invalidation_reason",
                # Physical cleanup identity belongs only to this installation.
                "built_for_storage_binding",
            ),
        )
        preds_q = await tenant_db.execute(
            select(PocketPredicate)
            .where(PocketPredicate.pocket_definition_id == p.id)
            .order_by(PocketPredicate.created_at, PocketPredicate.id)
        )
        p_dict["predicates"] = [
            _row_to_dict(pr, exclude=("created_at",))
            for pr in preds_q.scalars().all()
        ]
        rp_q = await tenant_db.execute(
            select(PocketRefreshPolicy)
            .where(PocketRefreshPolicy.pocket_definition_id == p.id)
        )
        rp = rp_q.scalar_one_or_none()
        p_dict["refresh_policy"] = (
            _row_to_dict(rp, exclude=("created_at", "updated_at")) if rp else None
        )
        pocket_dicts.append(p_dict)
    snap["pockets"] = pocket_dicts

    # Glossary entries + nested synonyms + attachments (v2)
    glossary_q = await tenant_db.execute(
        select(GlossaryEntry)
        .where(GlossaryEntry.model_id == model_id)
        .order_by(GlossaryEntry.created_at, GlossaryEntry.id)
    )
    glossary_entries = list(glossary_q.scalars().all())
    glossary_dicts: list[dict[str, Any]] = []
    for g in glossary_entries:
        g_dict = _row_to_dict(g, exclude=("created_at", "updated_at", *_GLOSSARY_SOURCE_VALUES))
        syn_q = await tenant_db.execute(
            select(GlossarySynonym).where(GlossarySynonym.entry_id == g.id)
            .order_by(GlossarySynonym.id)
        )
        g_dict["synonyms"] = [_row_to_dict(s) for s in syn_q.scalars().all()]
        att_q = await tenant_db.execute(
            select(GlossaryAttachment).where(GlossaryAttachment.entry_id == g.id)
            .order_by(GlossaryAttachment.id)
        )
        g_dict["attachments"] = [_row_to_dict(a) for a in att_q.scalars().all()]
        glossary_dicts.append(g_dict)
    snap["glossary_entries"] = glossary_dicts

    # Keep the unscoped merge in authoring exports. Consumption catalogues
    # select glossary descriptions over their governed field surface.
    _merge_effective_descriptions(snap)

    # Aggregates and their lifecycle events travel in an export only.
    if include_aggregates:
        snap["aggregates"], snap["aggregate_lifecycle_events"] = (
            await snapshot_aggregates(model_id, tenant_db)
        )
        # An exported draft carries no built rows. Preserve the missing-link
        # verdict for import without exporting a reference outside this model.
        exported_measures = {str(m.id) for m in measures}
        for aggregate in snap["aggregates"]:
            for column in aggregate["columns"]:
                if str(column.get("measure_id")) not in exported_measures:
                    column["measure_id"] = None

    # Source statistics + column stats + join stats (v2)
    stats_q = await tenant_db.execute(
        select(SourceStatistics)
        .where(SourceStatistics.data_source_id.in_(source_ids))
        .order_by(SourceStatistics.created_at, SourceStatistics.id)
    )
    stats_rows = list(stats_q.scalars().all())
    stats_dicts: list[dict[str, Any]] = []
    for st in stats_rows:
        st_dict = _statistics_snapshot(st)
        col_stats_q = await tenant_db.execute(
            select(SourceColumnStatistics)
            .where(SourceColumnStatistics.source_statistics_id == st.id)
            .order_by(SourceColumnStatistics.id)
        )
        st_dict["columns"] = [
            _statistics_snapshot(c, exclude=_COLUMN_STATISTIC_SOURCE_VALUES)
            for c in col_stats_q.scalars().all()
        ]
        stats_dicts.append(st_dict)
    snap["source_statistics"] = stats_dicts

    join_stats_q = await tenant_db.execute(
        select(SourceJoinStatistics)
        .where(SourceJoinStatistics.data_source_id.in_(source_ids))
        .order_by(SourceJoinStatistics.id)
    )
    snap["source_join_statistics"] = [
        _statistics_snapshot(j)
        for j in join_stats_q.scalars().all()
    ]
    # ----- end v2 additions ------------------------------------------------

    # ----- v3 additions (F-013-06) -----------------------------------------
    # Six model-scoped configuration families that previously fell out of the
    # snapshot contract, silently lost on export/import and dangling on revert.

    # Model parameters (parameterized filters)
    params_q = await tenant_db.execute(
        select(ModelParameter)
        .where(ModelParameter.model_id == model_id)
        .order_by(ModelParameter.created_at, ModelParameter.id)
    )
    snap["model_parameters"] = [
        _row_to_dict(p, exclude=("created_at", "updated_at"))
        for p in params_q.scalars().all()
    ]

    # Model alias map (single row keyed by model_id; the phrase->attribute
    # map the agent uses for natural-language resolution)
    alias_q = await tenant_db.execute(
        select(ModelAliasMap).where(ModelAliasMap.model_id == model_id)
    )
    alias_row = alias_q.scalar_one_or_none()
    snap["model_alias_map"] = (
        _row_to_dict(alias_row, exclude=("updated_at",)) if alias_row else None
    )

    # Refresh SLA config (single row per model; breach-episode tracking
    # columns are runtime state and are excluded)
    sla_q = await tenant_db.execute(
        select(RefreshSLAConfig).where(RefreshSLAConfig.model_id == model_id)
    )
    sla_row = sla_q.scalar_one_or_none()
    snap["refresh_sla_config"] = (
        _row_to_dict(
            sla_row,
            exclude=(
                "created_at", "updated_at",
                # Bug-8146: all three breach-episode markers are runtime state
                # written by the SLA monitor, never model configuration. They
                # are excluded so an export/import round-trip does not carry
                # one tenant's breach history into another, and — because this
                # normaliser is also what `shared.deployed_definition_drift`
                # compares live rows against — so an episode opening does not
                # register as deployed-definition drift.
                "last_breach_alerted_on",
                "last_breach_episode_opened_on",
                "last_breach_resolved_at",
            ),
        )
        if sla_row else None
    )

    # Data-quality rules (config only; violations are runtime telemetry and
    # are excluded, like refresh runs)
    dq_q = await tenant_db.execute(
        select(DataQualityRule)
        .where(DataQualityRule.model_id == model_id)
        .order_by(DataQualityRule.created_at, DataQualityRule.id)
    )
    snap["data_quality_rules"] = [
        _row_to_dict(
            r,
            exclude=(
                "created_at", "updated_at",
                "last_checked_at", "last_violation_count",
            ),
        )
        for r in dq_q.scalars().all()
    ]

    # Entity translations (per-model localized strings for glossary entries,
    # measures, dimensions, etc.). The translations *feature* is parked
    # (plan D4), but the rows are model-scoped config: walking them keeps
    # export/import/revert lossless. No feature work — pure table walk.
    trans_q = await tenant_db.execute(
        select(EntityTranslation)
        .where(EntityTranslation.model_id == model_id)
        .order_by(EntityTranslation.id)
    )
    snap["entity_translations"] = [
        _row_to_dict(t, exclude=("created_at", "updated_at"))
        for t in trans_q.scalars().all()
    ]
    # ----- end v3 additions ------------------------------------------------

    # AI scheduler config (per-model, single row)
    sched_q = await tenant_db.execute(
        select(ModelAISchedulerConfig)
        .where(ModelAISchedulerConfig.model_id == model_id)
    )
    sched = sched_q.scalar_one_or_none()
    snap["ai_scheduler_config"] = (
        _row_to_dict(sched, exclude=("created_at", "updated_at")) if sched else None
    )

    # Per-model settings
    settings_q = await tenant_db.execute(
        select(ModelSetting).where(ModelSetting.model_id == model_id)
    )
    snap["model_settings"] = {
        s.key: _j(s.value_json) for s in settings_q.scalars().all()
    }

    # Model versions + deployed pointer (project-level export only).
    # Bug-7623 (per-version fidelity — "correct restore from now on"): each
    # exported version now carries its OWN ``snapshot_json`` — the real shape
    # saved for that version — so a NEW-format bundle (PROJECT_BUNDLE_VERSION 2+)
    # can restore version N to version N's actual shape, not today's live shape.
    #
    # This reverses the earlier trim, which excluded ``snapshot_json`` for two
    # reasons: (a) bloat (potentially megabytes per model with many versions),
    # and (b) the importer could not use it anyway because a version's snapshot
    # carries foreign-tenant ids (Bug-5354), so H2 (Bug-6295) honest-degraded
    # every imported version to a non-servable placeholder. Correctness for a
    # restore feature outweighs size, and the importer now rebinds the portable
    # fields (connection ids) on the way in, so the payload IS usable.
    #
    # Versions whose shape is genuinely unrecoverable (already carrying
    # ``snapshot_unavailable=True`` with a ``{}`` placeholder — e.g. history
    # imported BEFORE this fix) export their placeholder verbatim: the
    # ``snapshot_unavailable`` column travels as a plain field, so the importer
    # keeps them honest-degrade. Old (v1) bundles have no per-version snapshots
    # at all; the importer degrades every version for them. Historical shapes
    # from before this fix are NOT reconstructed.
    if include_versions:
        snap["exported_deployed_version_id"] = _j(model.deployed_version_id)
        snap["model_versions"] = await _version_rows(model_id, tenant_db)

    return snap
