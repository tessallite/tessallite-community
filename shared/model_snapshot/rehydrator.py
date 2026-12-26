"""Snapshot rehydrator.

Pours a snapshot dict back into the live per-model tables. Used by model-version
restore and the clean-install model/project import paths. The current snapshot
contract rejects retracted declaration families rather than converting or
silently discarding them.

Strategy
--------
Inside one transaction:

  1. Truncate every per-model child table for this model.
  2. Insert snapshot rows in dependency order.
  3. Update model_settings rows.
  4. Update models.canvas_layout + scalar fields.

Aggregates are not part of the model: a preserved aggregate is never retired
because a snapshot does not list it. It is checked against the model as it now
is (``shared.semantic.model_validator``); the caller that changes the model
version retires the ones that no longer fit.
"""
from __future__ import annotations

import logging
import secrets
import uuid
from copy import deepcopy
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from enum import Enum
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy import delete, func, insert, select, update
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from shared.db.scoped_record import load_scoped_record
from shared.db.model_write_lock_guard import model_write_lock_exempt
from shared.artifact_table_name import new_artifact_table_name
from shared.artifact_version_gate import POCKET_DEFINITION_CHANGE_REASON
from shared.model_snapshot.slug_utils import validate_bi_safe_slug
from shared.named_list_compiler import CompilationError, missing_definition_error, validate_stored_expression
from shared.named_object_names import reference_key
from shared.semantic.calendar_types import DEFAULT_RETAIL_WEEK_PATTERN, validate_retail_week_pattern
from shared.semantic.model_alerts import reconcile_named_list_definition_alert, record_alert
from shared.importers.import_warnings import (
    ImportWarningResponse,
    extend_known_import_warnings,
    make_import_warning,
)
from shared.model_snapshot.named_query_runtime import (
    capture_named_query_runtime,
    restore_named_query_runtime,
)
from shared.schemas.measure_kinds import (
    UndeclaredMeasureTypeError,
    canonical_measure_type,
    canonicalise_measure_rows,
)
from shared.semantic.variant_date import VariantRowError, align_variant_rows
from shared.semantic.uda_expansion import uda_table_names

from shared.db.models import (
    AggregateColumn,
    AggregateDefinition,
    AggregateLifecycleEvent,
    AggregateRefreshPolicy,
    AggregateRefreshRun,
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
    ModelAlert,
    ModelAliasMap,
    ModelColumn,
    ModelParameter,
    ModelSetting,
    ModelTable,
    NamedQuery,
    NamedQueryArtifact,
    NamedQueryRefreshPolicy,
    NamedQueryRefreshRun,
    NamedSet,
    Persona,
    PersonaTagRestriction,
    PocketDefinition,
    PocketPredicate,
    PocketRefreshPolicy,
    PocketRefreshRun,
    ProjectCrossModelRecipe,
    QuantileCoverage,
    RefreshSLAConfig,
    RowSecurityRule,
    SourceColumnStatistics,
    SourceJoinStatistics,
    SourceStatistics,
    UserDefinedAttribute,
    UserDefinedAttributeColumnRef,
    data_tag_columns,
)
from shared.model_snapshot.serialiser import without_sampled_source_values
from shared.model_snapshot.preflight import (
    missing_destination_audiences,
    validate_destination_references,
    validate_snapshot_values,
    validate_snapshot_variant_eligibility,
)
from shared.model_snapshot.import_contracts import (
    IMPORT_PLACEHOLDER,
    SnapshotSchemaError,
    SnapshotVersionError as SnapshotVersionError,
    VERSION_GIT_FIELDS,
    _clamp_certification_status,
    _coerce_measure_additivity,
    _validate_measure_enums,
    named_set_revert_certification,
    normalize_retired_kpi_trend,
    sanitise_imported_config,
    validate_live_row_security,
    validate_snapshot_row_security,
    validate_snapshot_version,
)
from shared.semantic.graph_order import fact_anchor_violation
from shared.semantic.model_table_alias import (
    ModelTableAliasError,
    validate_alias_columns,
    validate_calendar_companion,
    normalize_legacy_alias_column_ids,
    validate_alias_identity,
)
from shared.recipes.schema import (
    SemanticProgramSchemaError,
    composite_program_name,
    validate_semantic_program,
)
from shared.schemas.domains.aggregates_security import persona_filter_value_is_valid
from shared.security.persona_resolver import (
    TECHNICAL_PERSONA_SLUG,
    PersonaAudienceNarrowingError,
    persona_allowed_ids,
    reject_empty_audience_narrowing,
    require_persona_for_model,
    reserved_technical_identity_error,
)

# Re-export the established private names for direct contract consumers.
from shared.model_snapshot.governance_fields import (
    KPI_GOVERNANCE_FIELDS as _KPI_GOVERNANCE_FIELDS,
    KPI_PUBLICATION_FIELDS,
    NAMED_SET_GOVERNANCE_FIELDS as _NAMED_SET_GOVERNANCE_FIELDS,
)

logger = logging.getLogger(__name__)

# Import shares the API's certification vocabulary and refuses invalid values.

class OneFactViolationError(SnapshotSchemaError):
    """Raised when a snapshot violates the model fact-population contract.

    A subclass of ``SnapshotSchemaError`` so every existing
    ``except SnapshotSchemaError`` caller already maps it to a clean 4xx; callers
    that must distinguish it (e.g. revert -> 409) catch this type first.
    """


# A clean-install 2.0 snapshot cannot carry declarations removed by the C3/C6
# audit. Keep this list at the boundary so an imported payload cannot smuggle a
# retired field into the generic ``insert(Model...)`` path. The names are
# scoped to their owning snapshot rows; similarly named fields in unrelated
# model definitions remain valid.
_RETIRED_SNAPSHOT_FIELDS: dict[str, frozenset[str]] = {
    "fact_groups": frozenset(
        {"anchor_table_id", "native_grain_json", "status", "measure_ids"}
    ),
    "fact_group_table_bindings": frozenset(
        {"role", "population_role", "join_path_hash"}
    ),
    "measures": frozenset({"fact_group_id"}),
    "conformed_dimensions": frozenset(
        {"semantic_key", "data_type", "hierarchy_contract_json"}
    ),
    "fact_group_dimension_bindings": frozenset(
        {
            "key_column_id",
            "grain_rank",
            "grain_descriptor",
            "compatibility",
            "allocation_rule_id",
        }
    ),
}


def _validate_alias_snapshot(snapshot: dict[str, Any]) -> None:
    """Validate direct alias identity and physical column inheritance.

    Deployment validates the snapshot without rehydrating it, so the checks
    performed by the table authoring endpoint and the rehydrator must also run
    at this shared boundary. A malformed alias is rejected before any deploy,
    import or restore consumer can treat an incomplete occurrence as a valid
    physical source.
    """
    snapshot = normalize_legacy_alias_column_ids(snapshot)
    table_rows = [
        row for row in snapshot.get("tables") or [] if isinstance(row, dict)
    ]
    table_by_id = {
        str(row.get("id")): row
        for row in table_rows
        if row.get("id") is not None
    }
    columns_by_table: dict[str, list[dict[str, Any]]] = {}
    for column in snapshot.get("columns") or []:
        if not isinstance(column, dict) or column.get("id") is None:
            raise SnapshotSchemaError("snapshot columns require stable ids")
        table_id = column.get("model_table_id")
        if table_id is None or str(table_id) not in table_by_id:
            raise SnapshotSchemaError("snapshot column table is outside the snapshot")
        columns_by_table.setdefault(str(table_id), []).append(column)

    columns_by_id = {
        str(column["id"]): column
        for columns in columns_by_table.values() for column in columns
    }
    for table_id, table in table_by_id.items():
        parent_id = table.get("alias_of_table_id")
        parent = table_by_id.get(str(parent_id))
        try:
            if parent_id is None:
                columns = columns_by_table.get(table_id, [])
                if table.get("table_type") == "dim_detail" and any(
                    column.get("alias_of_column_id") is not None for column in columns
                ):
                    validate_calendar_companion(table, columns, table_by_id, columns_by_id)
                else:
                    validate_alias_columns(columns)
            else:
                validate_alias_identity(table, parent)
                validate_alias_columns(
                    columns_by_table.get(str(parent_id), []),
                    columns_by_table.get(table_id, []),
                )
        except ModelTableAliasError as exc:
            raise SnapshotSchemaError(
                f"snapshot ModelTable {table_id} is invalid: {exc}"
            ) from exc


def _reject_alias_semantic_references(snapshot: dict[str, Any]) -> None:
    """Keep semantic and security definitions on canonical occurrences.

    Alias rows may carry occurrence columns for Join authoring, but no
    semantic/security definition may target those columns or the alias table
    itself. This runs before rehydrate/import writes, so a hand-edited
    snapshot cannot manufacture a second definition family that the live API
    would never create.
    """
    table_rows = [
        row for row in snapshot.get("tables") or [] if isinstance(row, dict)
    ]
    alias_table_ids = {
        str(row.get("id"))
        for row in table_rows
        if row.get("id") is not None and row.get("alias_of_table_id") is not None
    }
    if not alias_table_ids:
        return

    alias_column_ids = {
        str(row.get("id"))
        for row in snapshot.get("columns") or []
        if isinstance(row, dict)
        and row.get("id") is not None
        and str(row.get("model_table_id")) in alias_table_ids
    }
    alias_uda_ids = {
        str(row.get("id"))
        for row in snapshot.get("user_defined_attributes") or []
        if isinstance(row, dict)
        and row.get("id") is not None
        and str(row.get("table_id")) in alias_table_ids
    }

    def reject_row_reference(
        section: str,
        index: int,
        row: dict[str, Any],
        fields: tuple[str, ...],
        values: set[str],
        target: str,
    ) -> None:
        for field in fields:
            value = row.get(field)
            if value is not None and str(value) in values:
                raise SnapshotSchemaError(
                    f"snapshot {section}[{index}] places a {target} on an "
                    "explicit alias; semantic definitions must remain on "
                    "the canonical table"
                )

    for index, row in enumerate(snapshot.get("dimensions") or []):
        if isinstance(row, dict):
            reject_row_reference(
                "dimensions",
                index,
                row,
                (
                    "source_column_id",
                    "user_defined_attribute_id",
                ),
                alias_column_ids | alias_uda_ids,
                "dimension definition",
            )

    for index, row in enumerate(snapshot.get("measures") or []):
        if isinstance(row, dict):
            reject_row_reference(
                "measures",
                index,
                row,
                (
                    "source_column_id",
                    "semi_additive_account_column_id",
                    "resolved_date_col_id",
                    "date_dimension_column_id",
                    "date_dimension_uda_id",
                    "user_defined_attribute_id",
                ),
                alias_column_ids | alias_uda_ids,
                "measure definition",
            )
            reject_row_reference(
                "measures",
                index,
                row,
                ("calendar_model_table_id",),
                alias_table_ids,
                "measure calendar binding",
            )

    for index, row in enumerate(snapshot.get("user_defined_attributes") or []):
        if isinstance(row, dict):
            reject_row_reference(
                "user_defined_attributes",
                index,
                row,
                ("table_id",),
                alias_table_ids,
                "user-defined attribute",
            )

    for index, row in enumerate(snapshot.get("uda_column_refs") or []):
        if isinstance(row, dict):
            reject_row_reference(
                "uda_column_refs",
                index,
                row,
                ("attribute_id",),
                alias_uda_ids,
                "user-defined attribute reference",
            )
            reject_row_reference(
                "uda_column_refs",
                index,
                row,
                ("column_id",),
                alias_column_ids,
                "user-defined attribute column reference",
            )

    for hierarchy_index, hierarchy in enumerate(snapshot.get("hierarchies") or []):
        if not isinstance(hierarchy, dict):
            continue
        for level_index, level in enumerate(hierarchy.get("levels") or []):
            if not isinstance(level, dict):
                continue
            reject_row_reference(
                f"hierarchies[{hierarchy_index}].levels",
                level_index,
                level,
                ("key_attribute_id",),
                alias_column_ids | alias_uda_ids,
                "hierarchy level",
            )
            for attribute_index, attribute in enumerate(level.get("attributes") or []):
                if isinstance(attribute, dict):
                    reject_row_reference(
                        f"hierarchies[{hierarchy_index}].levels[{level_index}].attributes",
                        attribute_index,
                        attribute,
                        ("attribute_id",),
                        alias_column_ids | alias_uda_ids,
                        "hierarchy level attribute",
                    )

    for index, row in enumerate(snapshot.get("row_security_rules") or []):
        if isinstance(row, dict):
            reject_row_reference(
                "row_security_rules",
                index,
                row,
                ("mapping_table_id",),
                alias_table_ids,
                "row-security mapping",
            )

    for index, row in enumerate(snapshot.get("drill_through_sets") or []):
        if isinstance(row, dict):
            reject_row_reference(
                "drill_through_sets",
                index,
                row,
                ("source_table_id",),
                alias_table_ids,
                "drill-through source",
            )

    for index, tag in enumerate(snapshot.get("data_tags") or []):
        if not isinstance(tag, dict):
            continue
        if any(str(column_id) in alias_column_ids for column_id in tag.get("column_ids") or []):
            raise SnapshotSchemaError(
                f"snapshot data_tags[{index}] places a data tag on an explicit "
                "alias column; security definitions must remain on the "
                "canonical table"
            )

    for index, row in enumerate(snapshot.get("data_quality_rules") or []):
        if (
            isinstance(row, dict)
            and row.get("target_type") == "column"
            and str(row.get("target_id")) in alias_column_ids
        ):
            raise SnapshotSchemaError(
                f"snapshot data_quality_rules[{index}] targets an explicit "
                "alias column; validation definitions must remain canonical"
            )


def _validate_hierarchy_comparison_attributes(snapshot: dict[str, Any]) -> None:
    """Apply authoring's H3 comparison contract before import/restore/deploy."""
    from shared.schemas.domains.hierarchies import COMPARISON_ROLE, level_attributes_error

    attributes = {
        (source, str(row.get("id"))): row
        for source, family in (("physical_column", "columns"), ("user_defined_attribute", "user_defined_attributes"))
        for row in snapshot.get(family) or [] if isinstance(row, dict)
    }
    published = {
        (source, str(row.get(backing)))
        for source, backing in (("physical_column", "source_column_id"), ("user_defined_attribute", "user_defined_attribute_id"))
        for row in snapshot.get("dimensions") or [] if isinstance(row, dict) and row.get(backing)
    }
    table_ids = {str(row.get("id")) for row in snapshot.get("tables") or [] if isinstance(row, dict)}

    def table_id(source, identity):
        row = attributes.get((source, str(identity)), {})
        table = row.get("model_table_id" if source == "physical_column" else "table_id")
        return str(table) if table is not None and str(table) in table_ids else None

    for hierarchy in snapshot.get("hierarchies") or []:
        for level in hierarchy.get("levels") or []:
            level_attributes = level.get("attributes") or []
            if not any(attribute.get("role") == COMPARISON_ROLE for attribute in level_attributes):
                continue
            resolved = []
            for attribute in level_attributes:
                source, identity = attribute.get("attribute_source"), attribute.get("attribute_id")
                row = attributes.get((source, str(identity)), {})
                resolved.append({
                    "attribute_id": identity, "role": attribute.get("role"),
                    "name": row.get("column_name") or row.get("name") or str(identity),
                    "table_id": table_id(source, identity),
                    "published": (source, str(identity)) in published,
                })
            reason = level_attributes_error(
                resolved, key_table_id=table_id(level.get("key_attribute_source"), level.get("key_attribute_id")),
            )
            if reason:
                raise SnapshotSchemaError(
                    f"Hierarchy '{hierarchy.get('name')}' level '{level.get('name')}': {reason}"
                )


def validate_snapshot_attribute_namespace(snapshot: dict[str, Any]) -> None:
    """Refuse attributes that cannot resolve uniquely on their owning table."""
    attributes = snapshot.get("user_defined_attributes") or []
    if not attributes:
        return
    columns = snapshot.get("columns") or []
    tables = {str(row.get("id")): row for row in snapshot.get("tables") or []}
    conflicts = []
    for table_id in dict.fromkeys(str(row.get("table_id")) for row in attributes):
        physical, by_name = uda_table_names(table_id, attributes, columns)
        for key, rows in by_name.items():
            if key not in physical and len(rows) == 1:
                continue
            names = ", ".join(repr(row["name"]) for row in rows)
            table = tables.get(table_id, {})
            label = table.get("display_name") or table.get("physical_name") or table_id
            conflict = "a physical column" if key in physical else "each other"
            conflicts.append(f"{names} on table {label!r} conflict with {conflict}")
    if conflicts:
        raise SnapshotSchemaError(
            "Attribute names conflict when letter case is ignored: " + "; ".join(conflicts)
            + ". Rename the conflicting attributes and save again."
        )


def reject_retired_snapshot_fields(snapshot: dict[str, Any]) -> dict[str, Any]:
    """Refuse retired declarations and return the definition without null placeholders."""
    from shared.model_snapshot.preflight import validate_snapshot_structure

    validate_snapshot_structure(snapshot)
    snapshot = normalize_retired_kpi_trend(snapshot)

    if "allocation_rules" in snapshot:
        raise SnapshotSchemaError(
            "snapshot contains the retired allocation_rules declaration family"
        )

    for row in snapshot.get("fact_groups") or []:
        if not isinstance(row, dict):
            continue
        retired = _RETIRED_SNAPSHOT_FIELDS["fact_groups"] & row.keys()
        if retired:
            raise SnapshotSchemaError(
                "snapshot fact_group contains retired field(s): "
                + ", ".join(sorted(retired))
            )
        for binding in row.get("table_bindings") or []:
            if not isinstance(binding, dict):
                continue
            retired = _RETIRED_SNAPSHOT_FIELDS["fact_group_table_bindings"] & binding.keys()
            if retired:
                raise SnapshotSchemaError(
                    "snapshot fact_group table binding contains retired field(s): "
                    + ", ".join(sorted(retired))
                )

    for row in snapshot.get("measures") or []:
        if not isinstance(row, dict):
            continue
        retired = _RETIRED_SNAPSHOT_FIELDS["measures"] & row.keys()
        if retired:
            raise SnapshotSchemaError(
                "snapshot measure contains retired field(s): "
                + ", ".join(sorted(retired))
            )

    for row in snapshot.get("conformed_dimensions") or []:
        if not isinstance(row, dict):
            continue
        retired = _RETIRED_SNAPSHOT_FIELDS["conformed_dimensions"] & row.keys()
        if retired:
            raise SnapshotSchemaError(
                "snapshot conformed dimension contains retired field(s): "
                + ", ".join(sorted(retired))
            )
        for binding in row.get("bindings") or []:
            if not isinstance(binding, dict):
                continue
            retired = _RETIRED_SNAPSHOT_FIELDS["fact_group_dimension_bindings"] & binding.keys()
            if retired:
                raise SnapshotSchemaError(
                    "snapshot conformed dimension binding contains retired field(s): "
                    + ", ".join(sorted(retired))
                )

    _validate_alias_snapshot(snapshot)
    _reject_alias_semantic_references(snapshot)
    _validate_hierarchy_comparison_attributes(snapshot)
    return snapshot


def _validate_imported_append_only_policy(row: dict[str, Any]) -> None:
    """Keep snapshot refresh authority strict before ORM Boolean binding.

    Snapshot bundles bypass the Pydantic API models, so SQLAlchemy would accept
    values such as ``1`` or ``"true"`` for the Boolean column and turn them into
    append-only authority. Legacy snapshots omit the field and retain the
    historical fail-closed default of ``False``.
    """
    value = row.get("incremental_append_only", False)
    if type(value) is not bool:
        raise SnapshotSchemaError(
            "aggregate refresh policy incremental_append_only must be a JSON "
            f"boolean, got {value!r}"
        )


def _guard_date_intelligence_wipe(
    snapshot: dict, model_id: Any, *, has_existing_hierarchies: bool
) -> None:
    """Bug-5348 — abort rather than silently wipe date intelligence.

    A snapshot that OMITS the ``hierarchies`` key (a legacy v1 snapshot) would,
    under the rehydrator's delete-then-insert, drop a model's existing
    hierarchy/calendar levels with no error. We refuse loudly. An explicit empty
    ``hierarchies`` list is a deliberate clear and is allowed through.
    """
    if "hierarchies" not in snapshot and has_existing_hierarchies:
        raise SnapshotSchemaError(
            f"Refusing to rehydrate model {model_id}: the snapshot omits the "
            "'hierarchies' key but the model already has date intelligence. "
            "Rehydrating would silently drop its hierarchy/calendar levels. "
            "Re-export the snapshot from a current model version, or pass an "
            "explicit empty 'hierarchies' list to clear them deliberately."
        )


# F-013-07: the set of Model columns that are NOT rehydrated from a snapshot.
# Everything else on Model.__table__ travels. Deriving the field list from the
# ORM (rather than a hand-maintained inclusion tuple) means a newly-added Model
# column cannot silently fall out of the snapshot contract — the previous fixed
# tuple of 16 names dropped 8 newer columns (predictive_*, pocket_size_budget_*,
# glossary_max_distinct, expose_kpis_inline, fiscal_year_start_month) on every
# import and revert.
#
#   - id / project_id        — identity, set when the Model row is created
#   - deployed_version_id    — the deploy pointer, managed by deploy/undeploy
#   - last_deployed_at       — stamped by deploy, not part of model shape
#   - predictive_built_for_version_id / predictive_built_for_epoch — optimizer
#     artifact stamps, cleared on every rehydrate so import/revert cannot claim
#     a deployment was already built from a different definition
#   - created_at / updated_at — DB-managed timestamps
#
# ``seed`` IS rehydrated by default (revert must restore the model's own seed),
# but is skipped on import via the ``preserve_destination_seed`` flag so a clone
# keeps its fresh seed (F-013-05). The serialiser already excludes the deploy
# pointer + timestamps from the snapshot; this exclusion set is the rehydrate
# mirror so the contract stays symmetric.
_MODEL_SCALAR_EXCLUDE: frozenset[str] = frozenset(
    {
        "id",
        "project_id",
        "slug",
        "deployed_version_id",
        "last_published_version_id",
        "last_deployed_at",
        # A model snapshot cannot grant anonymous sharing or clear live access policy.
        "public_glossary_policy",
        "require_persona",
        # Bug-8708: predictive build stamps are runtime artifact state, not
        # semantic model definition. They are excluded symmetrically with the
        # serializer and explicitly reset below for both import and restore.
        "predictive_built_for_version_id",
        "predictive_built_for_epoch",
        # opus5 completion-round R2 (finding 3.5): ``deploy_epoch`` must NEVER be
        # rehydrated from a snapshot — it is a MONOTONIC counter (only ever
        # bumped by +1 in ``api/versions.py`` deploy/undeploy/revert), and the
        # KPILatest epoch-monotonicity guard (Bug-7982;
        # ``kpi_latest.py``/``sweep.py`` ``on_conflict_do_update(where=...)``)
        # depends structurally on that monotonicity: if a revert ever restored
        # an OLDER snapshot value here, the epoch would move BACKWARDS and the
        # guard's ``existing.evaluated_for_epoch <= eval_epoch`` condition would
        # then suppress EVERY subsequent kpi_latest write for that model
        # permanently (worse than pre-guard behaviour, which self-healed on the
        # next write) — see ``test_deploy_epoch_is_excluded_from_rehydration``
        # in this module's test suite, which pins this exclusion.
        "deploy_epoch",
        # Bug-7982 R7 (review round 3, B3): ``data_epoch`` has the IDENTICAL
        # contract to ``deploy_epoch`` above — ``shared/model_refresh_epoch.py``
        # and the column comment both document it as monotonically increasing,
        # and it is folded into the KPI evaluation cache key
        # (``model-service/src/kpi_cache.py``). It was excluded on NEITHER side,
        # so a revert restored the snapshot's older value and the counter moved
        # BACKWARDS: live-measured 9 -> 3 on a model whose epoch had advanced
        # through six refreshes since the snapshot. The next scorecard
        # evaluation then re-formed a cache key it had already used and served
        # the PRE-REFRESH value — a deterministic wrong number on every revert
        # of a refreshed model, no race required. Excluded on both sides now,
        # symmetric with deploy_epoch, and pinned by
        # ``test_a_revert_never_regresses_models_data_epoch``.
        "data_epoch",
        "security_epoch",
        "source_update_epoch",
        # Bug-9023: runtime data-freshness date, set by the refresh sweep; a
        # revert must never move it backwards. Symmetric with the serialiser.
        "data_refreshed_at",
        # Bug-7787 §6.3: dependency_revision is draft control metadata, not model
        # shape. Rehydrate/import must NOT clobber the destination's live counter
        # with a snapshot value (that would race the mutation lock); the
        # dependency_mutation helper bumps it once after the rehydrate/import
        # transaction instead. The serialiser also excludes it, keeping the
        # contract symmetric (mirrors deploy_epoch on both sides).
        "dependency_revision",
        "created_at",
        "updated_at",
    }
)


def _model_scalar_fields() -> tuple[str, ...]:
    """Every rehydratable Model scalar column, derived live from the ORM."""
    return tuple(
        c.name
        for c in Model.__table__.columns
        if c.name not in _MODEL_SCALAR_EXCLUDE
    )


# Columns that carry a UUID value and must be coerced from the snapshot's
# stringified form before the UPDATE. Derived from the ORM so a new FK column
# is handled without a code edit.
def _model_uuid_fields() -> frozenset[str]:
    from sqlalchemy.dialects.postgresql import UUID as PG_UUID

    return frozenset(
        c.name
        for c in Model.__table__.columns
        if c.name not in _MODEL_SCALAR_EXCLUDE
        and isinstance(c.type, PG_UUID)
    )


def _coerce_uuid(value: Any) -> UUID | None:
    if value is None or value == "":
        return None
    if isinstance(value, UUID):
        return value
    return UUID(str(value))


def _calendar_physical_key(table_name: str) -> str:
    parts = str(table_name or "").split(".")
    if len(parts) >= 3:
        return ".".join(parts[-2:])
    return str(table_name or "")


def _calendar_column_signature(row: dict[str, Any]) -> tuple[Any, ...]:
    calendar_type = row.get("calendar_type")
    pattern = (row.get("retail_week_pattern") or DEFAULT_RETAIL_WEEK_PATTERN) if calendar_type == "retail_445" else None
    return (
        calendar_type,
        pattern,
        row.get("date_column"),
        row.get("year_column"),
        row.get("half_column"),
        row.get("quarter_column"),
        row.get("month_column"),
        row.get("week_column"),
        row.get("day_column"),
        row.get("year_caption_column"),
    )


def _guard_conflicting_calendar_tables(snapshot: dict[str, Any]) -> None:
    """Reject invalid patterns and conflicting calendar maps before restore.

    BigQuery project-qualified and dataset-qualified names can refer to the
    same source table. A snapshot that stores both with different calendar
    column meanings is internally corrupt: date dimension aliases may point
    at generated columns that the physical source table does not have.
    """
    seen: dict[tuple[str, str], tuple[Any, ...]] = {}
    for index, row in enumerate(snapshot.get("calendar_tables", []) or []):
        try:
            validate_retail_week_pattern(row.get("calendar_type"), row.get("retail_week_pattern"))
        except ValueError as exc:
            raise SnapshotSchemaError(f"calendar_tables[{index}].retail_week_pattern: {exc}") from exc
        source_id = str(row.get("data_source_id") or "")
        table_key = _calendar_physical_key(row.get("table_name") or "")
        if not source_id or not table_key:
            continue
        key = (source_id, table_key)
        signature = _calendar_column_signature(row)
        previous = seen.get(key)
        if previous is not None and previous != signature:
            raise SnapshotSchemaError(
                "snapshot has conflicting calendar mappings for "
                f"source table {table_key!r}; re-export after fixing the "
                "calendar registration"
            )
        seen[key] = signature


async def _restore_semantic_programs(
    project_id: UUID,
    snapshot: dict[str, Any],
    db: AsyncSession,
    *,
    include_shared: bool,
) -> None:
    """Restore the project recipe rows pinned by a model version.

    A model version carries a copy because deployment must not consult mutable
    draft rows. The program of a composite measure belongs to that measure, so
    it is rebuilt with the measure. A calculation shared by several models is
    left alone unless ``include_shared``. Project-bundle import disables this
    helper and stages its top-level recipe section once after all models are
    rehydrated.
    """
    owned = {str(row.get("semantic_program_id")) for row in snapshot.get("measures") or []}
    declarations = snapshot.get("semantic_programs")
    if declarations is None:
        return
    if not isinstance(declarations, list):
        raise SnapshotSchemaError("semantic_programs must be a list")
    seen_ids: set[UUID] = set()
    seen_names: set[str] = set()
    for index, declaration in enumerate(declarations):
        prefix = f"semantic_programs[{index}]"
        if not isinstance(declaration, dict):
            raise SnapshotSchemaError(f"{prefix} must be an object")
        recipe_id = _coerce_uuid(declaration.get("id"))
        name = declaration.get("name")
        if recipe_id is None or not isinstance(name, str) or not name.strip():
            raise SnapshotSchemaError(f"{prefix} requires stable id and name")
        if recipe_id in seen_ids or name.casefold() in seen_names:
            raise SnapshotSchemaError(f"{prefix} repeats a recipe id or name")
        seen_ids.add(recipe_id)
        seen_names.add(name.casefold())
        if not include_shared and str(recipe_id) not in owned:
            continue
        program = declaration.get("semantic_program")
        try:
            validate_semantic_program(program, path=f"{prefix}.semantic_program")
        except SemanticProgramSchemaError as exc:
            raise SnapshotSchemaError(str(exc)) from exc

        record = await load_scoped_record(db, ProjectCrossModelRecipe, recipe_id, project_id=project_id)
        if record is None:
            conflict = (
                await db.execute(
                    select(ProjectCrossModelRecipe).where(
                        ProjectCrossModelRecipe.project_id == project_id,
                        ProjectCrossModelRecipe.name == name,
                    )
                )
            ).scalar_one_or_none()
            if conflict is not None and conflict.id != recipe_id:
                raise SnapshotSchemaError(
                    f"{prefix} name conflicts with another project declaration"
                )
            record = ProjectCrossModelRecipe(
                id=recipe_id,
                project_id=project_id,
                steps=[],
                combine=None,
            )
            db.add(record)
        record.name = name
        record.description = declaration.get("description")
        record.parameters = declaration.get("parameters") or []
        record.steps = []
        record.combine = None
        record.semantic_program = program
        record.notes = declaration.get("notes")
        try:
            await db.flush([record])
        except IntegrityError as exc:
            raise SnapshotSchemaError(f"{prefix} could not restore declaration") from exc


class RehydrationMode(str, Enum):
    """Why a snapshot is being rehydrated — the safety decision an import caller
    must never omit (Bug-8768, B8768-R1-05).

    ``IMPORT`` — the snapshot is being imported or cloned into a model that may
    point at a DIFFERENT data source (bundle/YAML/dbt/AtScale/Cube/catalog
    import, project import, demo re-seed). An operational correctness assertion
    like ``incremental_append_only`` describes ONE specific source and must NOT
    transfer: it is reset to false, disabling incremental until the target
    re-confirms the source is append-only.

    ``RESTORE`` — an in-place version restore/revert of the SAME model against
    the SAME source, so a still-valid source assertion is preserved.

    The default is ``IMPORT`` — the fail-SAFE direction. A caller that forgets to
    classify a genuine import still resets (safe); only the version-restore path
    must explicitly opt into preservation, and it is the single such caller.
    """

    IMPORT = "import"
    RESTORE = "restore"


class ModelImportError(ValueError):
    """A native model import refusal with the existing API response status."""

    def __init__(self, message: str, *, status_code: int = 400):
        super().__init__(message)
        self.status_code = status_code


def _clamp_imported_certification(snapshot: dict, *, is_admin: bool) -> None:
    """Deny unauthorized imported governance before installation."""
    problems = []
    for key in ("kpis", "named_sets"):
        for index, row in enumerate(snapshot.get(key) or []):
            _clamp_certification_status(row, object_kind=key, object_id=index)
            if not is_admin and row.get("certification_status", "draft") != "draft":
                problems.append(f"{key}[{index}].certification_status: administrator permission required")
    if problems:
        raise ModelImportError("; ".join(problems), status_code=403)


async def lock_destination_connectors(
    tenant_db: AsyncSession, project_id: UUID, target_ids: set[UUID],
) -> dict[str, str]:
    """Hold compatible readers together and exclude connector edits until commit."""
    from shared.db.models import ProjectConnection

    rows = await tenant_db.execute(
        select(ProjectConnection.id, ProjectConnection.connection_type)
        .where(
            ProjectConnection.project_id == project_id,
            ProjectConnection.id.in_(target_ids),
        )
        .order_by(ProjectConnection.id)
        .with_for_update(read=True)
    )
    return {str(row.id): row.connection_type for row in rows}


async def import_model_snapshot(
    snapshot: dict[str, Any],
    tenant_db: AsyncSession,
    *,
    project_id: UUID,
    target_slug: str,
    target_display_name: str,
    connection_mapping: dict[str, str] | None = None,
    original_connection_types: dict[str, str] | None = None,
    actor: str = "model-import",
    is_admin: bool = True,
    replace_model_id: UUID | None = None,
    import_warnings: list[ImportWarningResponse] | None = None,
) -> tuple[Model, list["AggregateNotImported"]]:
    """Import one native snapshot into a new or explicitly selected model.

    The API and seed adapters share this identity/rehydration owner. Callers
    retain authorization, licence gates, credential/bootstrap work and commit.
    An in-place caller must keep its existing physical-artifact cleanup guard.
    """
    from shared.db.model_lock import acquire_model_definition_lock
    from shared.model_snapshot.importer import prepare_snapshot_for_import
    from shared.model_snapshot.slug_utils import insert_model_with_slug_retry, slugify

    model = None
    if replace_model_id is not None:
        await acquire_model_definition_lock(tenant_db, replace_model_id)
        model = (await tenant_db.execute(
            select(Model).where(Model.id == replace_model_id, Model.project_id == project_id)
            .execution_options(populate_existing=True)
        )).scalar_one_or_none()
        if model is None:
            raise ModelImportError("Target model not found in this project", status_code=404)
    model_id = model.id if model is not None else uuid.uuid4()
    declarations = snapshot.get("conformed_dimensions")
    source_model = snapshot.get("model") if isinstance(snapshot.get("model"), dict) else {}
    source_model_id = _coerce_uuid(source_model.get("id"))
    # Bug-13238: a copy (new model id) replicates the shared dimensions its
    # source owns, so those re-key with the model and the copy owns them. The
    # others stay linked to their owner. Restoring into the source model, or a
    # snapshot without owner data, keeps the identity.
    project_references = {
        declaration["id"]: identity_id
        for declaration in (declarations if isinstance(declarations, list) else [])
        if isinstance(declaration, dict) and isinstance(declaration.get("id"), str)
        if (identity_id := _coerce_uuid(declaration["id"])) is not None
        if source_model_id is None
        or source_model_id == model_id
        or _coerce_uuid(declaration.get("owner_model_id")) != source_model_id
    }
    retained_ids: dict[str, str] = {}
    if project_references:
        owned = set((await tenant_db.execute(
            select(ConformedDimension.id).where(
                ConformedDimension.project_id == project_id,
                ConformedDimension.id.in_(set(project_references.values())),
            )
        )).scalars())
        # A same-project model copy retains existing project references, not
        # their names. Model-owned rows and participation bindings still rekey.
        retained_ids = {
            original: str(identity_id)
            for original, identity_id in project_references.items()
            if identity_id in owned
        }
    target_types: dict[str, str] = {}
    if connection_mapping:
        try:
            destinations = {key: UUID(value) for key, value in connection_mapping.items()}
            target_ids = set(destinations.values())
            connection_mapping = {key: str(value) for key, value in destinations.items()}
        except (ValueError, AttributeError) as exc:
            raise ModelImportError(
                "connection_mapping contains a malformed UUID: " + str(exc),
                status_code=422,
            ) from exc
        target_types = await lock_destination_connectors(tenant_db, project_id, target_ids)
        owned = {UUID(value) for value in target_types}
        unknown = target_ids - owned
        if unknown:
            raise ModelImportError(
                "connection_mapping points at connection ids that don't "
                "belong to this project: " + ", ".join(str(value) for value in unknown)
            )

    rewritten, missing = prepare_snapshot_for_import(
        snapshot, new_model_id=model_id, connection_mapping=connection_mapping,
        shared_pk_map=retained_ids,
    )
    if missing:
        raise ModelImportError(
            "Some sources/targets in the bundle have no connection "
            "mapping; supply connection_mapping entries for: " + ", ".join(missing)
        )
    refuse_connector_type_rebind(
        snapshot, target_types,
        connection_mapping=connection_mapping,
        original_connection_types=original_connection_types,
    )
    reject_retired_snapshot_fields(rewritten)
    validate_snapshot_values(rewritten)
    anchor_error = fact_anchor_violation(
        rewritten.get("tables") or [], fact_groups=rewritten.get("fact_groups") or [],
    )
    if anchor_error:
        names = [str(table.get("physical_name") or table.get("alias") or "?") for table in rewritten.get("tables") or []]
        raise ModelImportError(
            "Bundle violates the fact-population contract: "
            f"{anchor_error} Tables: {', '.join(names)}."
        )
    _clamp_imported_certification(rewritten, is_admin=is_admin)
    await validate_destination_references(rewritten, tenant_db, project_id=project_id)
    rewritten.setdefault("model", {})
    rewritten["model"]["display_name"] = target_display_name
    creating = model is None
    if creating:
        existing = (await tenant_db.execute(
            select(Model.slug).where(Model.project_id == project_id)
        )).all()
        model, final_slug = await insert_model_with_slug_retry(
            tenant_db, project_id=project_id,
            base_slug=slugify(target_slug, fallback="imported_model", separator="_"),
            existing_slugs={row[0] for row in existing},
            display_name=target_display_name, new_model_id=model_id,
        )
        rewritten["model"]["slug"] = final_slug
    else:
        rewritten["model"]["slug"] = model.slug
    _name_composite_programs(rewritten)
    context = (
        model_write_lock_exempt(tenant_db, "import: wholesale rebuild into a model created in this transaction")
        if creating else nullcontext()
    )
    async with context:
        losses = await rehydrate_into_live(
            model_id, rewritten, tenant_db, mode=RehydrationMode.IMPORT,
            force_aggregate_pending=True, force_pocket_stale=True,
            preserve_destination_seed=True, actor=actor,
            import_warnings=import_warnings,
        )
    return model, losses


def _name_composite_programs(snapshot: dict[str, Any]) -> None:
    """Name each composite measure's program after the model it now belongs to.

    The name holds the slug of the model. A copy in the same project would
    otherwise claim the name of the original.
    """
    measures = {row["id"]: row["name"] for row in snapshot.get("measures") or []}
    for declaration in snapshot.get("semantic_programs") or []:
        name = measures.get(declaration.get("home_measure_id"))
        if name is not None:
            declaration["name"] = composite_program_name(snapshot["model"]["slug"], name)


def refuse_connector_type_rebind(
    snapshot: dict[str, Any],
    destination_connection_types: dict[str, str],
    *,
    connection_mapping: dict[str, str] | None = None,
    original_connection_types: dict[str, str] | None = None,
) -> None:
    """Refuse binding a source to a connection of another connector type.

    The source's tables and SQL are written for the connector it was exported
    from; on another connector they name objects that do not exist there.
    Authoritative export connection records establish the original connector;
    only an older bundle without them falls back to the retained snapshot
    source_type under the documented legacy compatibility policy.
    """
    from shared.schemas.connection_type import (
        connector_type_conflicts,
        normalize_connection_type,
    )

    mapping = connection_mapping or {}
    authoritative = original_connection_types or {}
    conflicts = []
    for source in snapshot.get("data_sources") or []:
        if not isinstance(source, dict):
            continue
        original_id = str(source.get("project_connection_id") or "")
        destination_id = str(mapping.get(original_id, original_id))
        target = destination_connection_types.get(destination_id)
        if target is None:
            continue
        if original_id in authoritative:
            recorded = normalize_connection_type(authoritative.get(original_id))
        else:
            recorded = source.get("source_type")
        if connector_type_conflicts(recorded, target):
            conflicts.append(
                f"source '{source.get('display_name') or source.get('id')}' is "
                f"{recorded} but the chosen connection is {target}"
            )
    if conflicts:
        raise ModelImportError(
            "A source can only be bound to a connection of its own connector "
            "type: " + "; ".join(conflicts),
            status_code=422,
        )


def _validate_fact_population(snapshot: dict[str, Any]) -> None:
    anchor_error = fact_anchor_violation(
        snapshot.get("tables") or [],
        fact_groups=snapshot.get("fact_groups") or [],
    )
    if anchor_error:
        raise OneFactViolationError(
            f"snapshot violates fact-population contract: {anchor_error}"
        )


async def rehydrate_into_live(
    model_id: UUID,
    snapshot: dict[str, Any],
    tenant_db: AsyncSession,
    *,
    mode: RehydrationMode = RehydrationMode.IMPORT,
    actor: str = "rehydrator",
    connection_id_remap: dict[str, str] | None = None,
    llm_id_remap: dict[str, str] | None = None,
    force_aggregate_pending: bool = False,
    force_pocket_stale: bool = False,
    preserve_aggregates: bool = False,
    preserve_pockets: bool = False,
    preserve_destination_seed: bool = False,
    restore_governance: bool = True,
    restore_shared_calculations: bool = True,
    preserve_named_query_runtime: bool = False,
    keep_serving_artifacts: bool = False,
    publishing_restore: bool = False,
    import_warnings: list[ImportWarningResponse] | None = None,
    restore_warnings: list[ImportWarningResponse] | None = None,
) -> list["AggregateNotImported"]:
    """Replace the live state of ``model_id`` with the snapshot's contents.

    Returns the aggregates the snapshot carried that were not created because
    they do not fit the model as imported, each with the reason (always empty
    when ``preserve_aggregates`` is True).

    ``mode`` (Bug-8768) selects whether an imported ``incremental_append_only``
    declaration is reset (``IMPORT``, the default and fail-safe) or preserved
    (``RESTORE``, the in-place version restore path). See :class:`RehydrationMode`.


    Wraps the work in a single transaction (the caller's session); commit
    is the caller's responsibility.

    When ``preserve_aggregates`` is True, existing aggregates are kept, whether
    or not the snapshot lists them. Each is then checked against the restored
    model: one that no longer fits is disabled with its reason, and the rest
    are marked for a rebuild.

    When ``preserve_pockets`` is True, existing pocket tables are left
    untouched for the same reason.

    Named sets and KPIs are UPSERTED IN PLACE (Bug-7982 Codex residual 3): a
    surviving parent is UPDATEd with only its DEFINITION columns on a revert, so
    its live governance (certification/owner/replacement) is preserved by omission
    and its ondelete=CASCADE children are never deleted. See
    ``_upsert_definition_rows``.

    When ``preserve_named_query_runtime`` is True (Bug-10202, discard-draft:
    the deploy pointer does not move), Named Query refresh-run history is
    re-attached and each artifact whose identity and definition are unchanged
    keeps its runtime state. See ``named_query_runtime``.

    A publishing restore passes the preserved generations to the normal
    publication checks in this same transaction. Only that path can award
    reuse after a pointer change.

    When ``keep_serving_artifacts`` is True, the snapshot is the deployed
    version itself and the deploy pointer does not move (discard to the
    deployed version). The aggregates, pockets and predictive build stamps
    retain their current state. Missing KPIs are restored with the unpublished
    defaults. The caller must already have refused a restore that would change
    a source or target binding.

    When ``restore_governance`` is False (Bug-6205 — the revert path), the
    model's live GOVERNANCE state is left in place instead of being replaced
    from the snapshot: personas, data tags (+ their column assignments and
    persona tag restrictions), and row-security rules. Revert is contractually
    "definition only -- governance status is never reverted"
    (architecture_model-versioning-and-deploy.md, "Revert"). Deploy and import keep the default
    True (full restore). Because definition tables (model_tables / columns)
    are always rebuilt, two FK couplings are handled so the preserved
    governance survives the rebuild by id:
      * ``row_security_rules.mapping_table_id`` is RESTRICT to model_tables;
        the complete live mapping rule is captured and reinserted unchanged
        within this transaction, after its validated table is rebuilt.
      * ``data_tag_columns.model_column_id`` CASCADE-deletes on the column
        rebuild; the assignments are captured and re-inserted afterwards for
        columns that still exist.
    """
    validate_snapshot_version(snapshot)
    snapshot = normalize_legacy_alias_column_ids(snapshot)
    snapshot = reject_retired_snapshot_fields(snapshot)
    validate_snapshot_attribute_namespace(snapshot)
    if llm_id_remap:
        snapshot = deepcopy(snapshot)
        _rebind_scheduler_llm_configs(snapshot, llm_id_remap)

    _validate_fact_population(snapshot)
    validate_snapshot_values(snapshot)
    if mode == RehydrationMode.IMPORT:
        await validate_snapshot_variant_eligibility(snapshot, action="imported")

    model_row = await tenant_db.get(Model, model_id)
    if model_row is None:
        raise SnapshotSchemaError(f"model {model_id} not found in tenant DB")
    unresolved_identities = await validate_destination_references(
        snapshot, tenant_db, project_id=getattr(model_row, "project_id", None),
        restoring=mode == RehydrationMode.RESTORE, connection_id_remap=connection_id_remap,
    )
    project_id = getattr(model_row, "project_id", None)
    if restore_governance:
        # Constitution 7.15: personas and row rules are installed as written;
        # an audience the destination does not carry is reported, not changed.
        unresolved_identities += await missing_destination_audiences(snapshot, tenant_db)
        await validate_snapshot_row_security(
            snapshot, tenant_db, project_id=project_id, connection_id_remap=connection_id_remap,
        )
    # Older snapshots do not carry the project-scoped declaration section and
    # therefore do not require the model's project identity at all.  Avoid
    # reading it on that unchanged path: this keeps the rehydrator compatible
    # with the lightweight model doubles used by legacy snapshot tests while
    # still validating every snapshot that actually carries declarations.
    # F006: a model-version restore is a single-model definition operation.
    # ``semantic_programs`` is an immutable copy pinned in that version, while
    # the editable ProjectCrossModelRecipe row is project authority shared by
    # every participating model. Rehydrating that row from one model would
    # silently roll back another model's current project definition. (The
    # program of a composite measure is no such row: it belongs to one measure
    # of this model and is restored with it.) The
    # explicit project-bundle import path restores/remaps that authority once
    # from its top-level section, so RESTORE must never write it here even if a
    # legacy caller still passes the old default flag.
    if mode == RehydrationMode.RESTORE:
        restore_shared_calculations = False
    # Capture the destination model's seed before any scalar overwrite so the
    # aggregate/pocket physical-name reseed (F-013-05) always uses the fresh
    # destination value, regardless of statement ordering.
    destination_seed = model_row.seed

    # F-013-02: when aggregates or pockets are preserved, the surviving
    # aggregate_definitions / pocket_definitions rows carry NOT-NULL FKs to
    # data_targets (and data_sources) with no ondelete action. Deleting those
    # parents in the truncate raises an FK violation at statement time → the
    # revert request 500s and rolls back. So in the preserve case we keep
    # data_targets / data_sources in place and UPSERT them from the snapshot
    # (same PKs travel) rather than delete+reinsert.
    preserve_targets = preserve_aggregates or preserve_pockets

    # Capture source bindings before the truncate/upsert. A borrowed source can
    # serve artifacts in another model, even when this model has none to keep.
    snapshot_source_ids = [
        source_id
        for source in snapshot.get("data_sources") or []
        if (source_id := _coerce_uuid(source.get("id"))) is not None
    ]
    pre_revert_source_connection_ids: dict[str, str] = {}
    if snapshot_source_ids:
        source_rows = (
            await tenant_db.execute(
                select(DataSource.id, DataSource.project_connection_id).where(
                    DataSource.id.in_(snapshot_source_ids)
                )
            )
        ).all()
        pre_revert_source_connection_ids = {
            str(source_id): str(connection_id)
            for source_id, connection_id in source_rows
        }

    # Bug-5348 — a legacy snapshot that OMITS the date-intelligence keys (key
    # absent, not an explicit empty list) must not silently wipe a model's
    # existing hierarchies. Fail loud so the operator re-exports from a current
    # version (which always carries 'hierarchies') instead of losing month/year
    # levels with no error. An explicit empty list still clears deliberately.
    if "hierarchies" not in snapshot:
        existing = await tenant_db.execute(
            select(HierarchyDefinition.id)
            .where(HierarchyDefinition.model_id == model_id)
            .limit(1)
        )
        _guard_date_intelligence_wipe(
            snapshot, model_id, has_existing_hierarchies=existing.first() is not None
        )
    _guard_conflicting_calendar_tables(snapshot)

    # Bug-6205: when governance is preserved (revert) the governance rows are
    # NOT deleted/reinserted, but the definition tables/columns they reference
    # ARE rebuilt. Capture the two FK couplings before truncate so they can be
    # restored by id after the rebuild:
    #   * row_security_rules.mapping_table_id -> model_tables (RESTRICT): keep
    #     the complete row; clearing its required mapping violates its shape.
    #   * data_tag_columns.model_column_id -> model_columns (CASCADE): the
    #     assignment rows vanish when columns are rebuilt; capture to re-add.
    preserved_rs_mapping: dict[UUID, UUID] = {}
    preserved_mapping_rules: list[dict[str, Any]] = []
    preserved_data_tag_columns: list[tuple[UUID, UUID]] = []
    # Bug-7982 (Codex residual 3): named-set and KPI governance + their
    # CASCADE children are NO LONGER captured here. Those parents are upserted
    # IN PLACE (``_upsert_definition_rows``), so their governance is preserved by
    # omission (the revert UPDATE writes only definition columns) and their
    # children (version history, usage, KPI snapshot/latest) are never deleted —
    # nothing to capture or reinsert. Only the row-security / data-tag FK
    # couplings still need capture, because model_tables / model_columns ARE
    # rebuilt below.
    if not restore_governance:
        rs_map_q = await tenant_db.execute(
            select(RowSecurityRule.__table__).where(
                RowSecurityRule.model_id == model_id,
                RowSecurityRule.mapping_table_id.isnot(None),
            )
        )
        preserved_mapping_rules = [dict(row) for row in rs_map_q.mappings().all()]
        preserved_rs_mapping = {
            row["id"]: row["mapping_table_id"] for row in preserved_mapping_rules
        }
        dtc_q = await tenant_db.execute(
            select(
                data_tag_columns.c.tag_id,
                data_tag_columns.c.model_column_id,
            )
            .select_from(data_tag_columns)
            .join(DataTag, DataTag.id == data_tag_columns.c.tag_id)
            .where(DataTag.model_id == model_id)
        )
        preserved_data_tag_columns = [(r[0], r[1]) for r in dtc_q.all()]

        table_ids = {str(row["id"]) for row in snapshot.get("tables", [])}
        column_ids = {str(row["id"]) for row in snapshot.get("columns", [])}
        problems = [
            f"row_security_rules[{rule_id}].mapping_table_id: target {table_id} absent from selected snapshot"
            for rule_id, table_id in preserved_rs_mapping.items() if str(table_id) not in table_ids
        ]
        problems.extend(
            f"data_tag_columns[{tag_id}].model_column_id: target {column_id} absent from selected snapshot"
            for tag_id, column_id in preserved_data_tag_columns if str(column_id) not in column_ids
        )
        personas = (await tenant_db.execute(
            select(Persona.id, Persona.default_filters).where(
                Persona.model_id == model_id,
                Persona.default_filters != {},
            )
        )).all()
        snapshot_dimension_ids = {str(row["id"]) for row in snapshot.get("dimensions") or []}
        problems.extend(
            f"personas[{persona_id}].default_filters: dimension {key!r} absent from selected snapshot"
            for persona_id, filters in personas for key in filters
            if not key.startswith("@") and key not in snapshot_dimension_ids
        )
        if problems:
            raise SnapshotSchemaError("Revert would detach preserved governance: " + "; ".join(problems))

        # The selected definition will serve the current policies. Read them
        # under the same model lock that serializes restore with policy edits.
        await validate_live_row_security(
            snapshot, tenant_db, model_id=model_id, project_id=project_id,
            enabled_predicates_only=False, connection_id_remap=connection_id_remap,
        )

    if preserved_rs_mapping:
        # No committed security gap: readers see the old rules until this
        # transaction installs the same rows and commits. A failure rolls back.
        await tenant_db.execute(
            delete(RowSecurityRule)
            .where(RowSecurityRule.id.in_(list(preserved_rs_mapping)))
        )

    for path, reference in unresolved_identities:
        detail = f"{path}: imported identity {reference} is absent from the destination tenant; the reference was preserved."
        if import_warnings is not None:
            import_warnings.append(make_import_warning(
                code="model_import.destination_identity_missing",
                params={"field": path, "reference": reference}, detail=detail,
            ))
        await record_alert(
            tenant_db, model_id=model_id, severity="warning", category="import",
            title="Imported identity needs review", detail=detail,
        )

    # Transfer storage before truncate removes Named Query manifests and before
    # any artifact locks can invert the connection writer's lock order.
    repointed_targets = (
        await _detach_repointed_targets(model_id, snapshot, tenant_db, connection_id_remap)
        if preserve_targets else set()
    )

    # F-013-02: on a revert, a Named Query REMOVED in the reverted-to version is
    # about to be truncated below. Schedule a DROP of its orphan physical table
    # FIRST (while target/connection metadata still exists) so reverting away a
    # NQ does not leak its materialised table. Surviving NQs keep their table
    # if the restored snapshot still names it; a newer displaced generation
    # is cleaned up as well. Discard-draft reconciles surviving runtime below.
    if mode == RehydrationMode.RESTORE:
        await _schedule_removed_named_query_cleanup(
            model_id, snapshot, tenant_db, requested_by=actor,
            remove_displaced_generations=not preserve_named_query_runtime,
        )

    nq_runtime = (
        await capture_named_query_runtime(model_id, tenant_db)
        if preserve_named_query_runtime else {}
    )

    # 2. Truncate every per-model child table for this model.
    await _truncate_model_children(
        model_id, tenant_db,
        preserve_aggregates=preserve_aggregates,
        preserve_pockets=preserve_pockets,
        preserve_targets=preserve_targets,
        restore_governance=restore_governance,
    )
    if "semantic_programs" in snapshot and (restore_shared_calculations or mode == RehydrationMode.RESTORE):
        await _restore_semantic_programs(
            model_row.project_id, snapshot, tenant_db, include_shared=restore_shared_calculations,
        )

    # 3. Insert snapshot rows in dependency order. Sources / targets
    #    must precede calendar_tables (FK data_source_id). Calendar
    #    tables must precede model_tables (FK calendar_table_id). UDAs
    #    reference columns, so they come after tables_and_columns.
    rehydration_warnings = restore_warnings if mode == RehydrationMode.RESTORE else import_warnings
    await _insert_data_sources_and_targets(
        model_id, snapshot, tenant_db, connection_id_remap,
        upsert=preserve_targets, restore_warnings=rehydration_warnings,
    )
    await _insert_calendar_tables(model_id, snapshot, tenant_db)
    await _insert_tables_and_columns(model_id, snapshot, tenant_db)

    # Preflight proved these targets belong to the selected definition. A
    # missing installed target is an installation failure, never permission to
    # detach live governance and report success.
    if not restore_governance:
        if preserved_rs_mapping:
            live_table_ids = set((await tenant_db.execute(
                select(ModelTable.id).where(ModelTable.model_id == model_id)
            )).scalars().all())
            for rule_id, table_id in preserved_rs_mapping.items():
                if table_id not in live_table_ids:
                    raise SnapshotSchemaError(f"row_security_rules[{rule_id}].mapping_table_id: target was not restored")
            # Core INSERT preserves SQL NULLs, ids and timestamps exactly;
            # ORM JSON defaults must not turn applies_to_roles into JSON null.
            await tenant_db.execute(
                insert(RowSecurityRule.__table__), preserved_mapping_rules,
            )
        if preserved_data_tag_columns:
            live_col_ids = set((await tenant_db.execute(
                select(ModelColumn.id).join(ModelTable, ModelColumn.model_table_id == ModelTable.id)
                .where(ModelTable.model_id == model_id)
            )).scalars().all())
            live_tag_ids = set((await tenant_db.execute(
                select(DataTag.id).where(DataTag.model_id == model_id)
            )).scalars().all())
            for tag_id, column_id in preserved_data_tag_columns:
                if tag_id not in live_tag_ids or column_id not in live_col_ids:
                    raise SnapshotSchemaError(f"data_tag_columns[{tag_id}].model_column_id: target was not restored")
                await tenant_db.execute(insert(data_tag_columns).values(
                    tag_id=tag_id, model_column_id=column_id,
                ))

    await _insert_udas(model_id, snapshot, tenant_db)
    await _insert_joins(model_id, snapshot, tenant_db)
    await _insert_hierarchies(model_id, snapshot, tenant_db)
    _warn_retired_snapshot_content(snapshot, rehydration_warnings)
    await _insert_dimensions(model_id, snapshot, tenant_db)
    await _insert_fact_groups(model_id, snapshot, tenant_db)
    await _insert_measures(
        model_id, snapshot, tenant_db,
        # A revert restores a stored version of this model: a time comparison
        # its base measure's aggregation no longer allows comes back with it
        # and is listed by model health; an import refuses it.
        refuse_disallowed_kind=mode != RehydrationMode.RESTORE, restore_warnings=rehydration_warnings,
    )
    await _insert_conformed_dimension_bindings(model_id, snapshot, tenant_db)

    # Bug-7982 (Codex residual 3): named sets and KPIs are UPSERTED IN PLACE.
    # On a revert (restore_governance False) the upsert writes only DEFINITION
    # columns for a surviving row, so its live governance (certification, owner,
    # replacement) is preserved by omission, and its CASCADE children (version
    # history, usage, KPI snapshot/latest) are never deleted/reinserted — no
    # separate governance-restore or child-reinsert step is needed.
    await _insert_named_sets(
        model_id, snapshot, tenant_db, restore_governance=restore_governance,
        mode=mode,
    )
    await _insert_kpis(
        model_id, snapshot, tenant_db, restore_governance=restore_governance,
        restore_missing_publication=not keep_serving_artifacts,
    )
    # The snapshot records a connection ID, not its mutable endpoint. An
    # earlier connection edit may already have transferred this generation.
    detached_names: set[tuple[UUID, str]] = set()
    if mode == RehydrationMode.RESTORE and snapshot.get("named_queries"):
        from shared.db.models import PhysicalCleanupTask
        from shared.physical_cleanup import TARGET_REPOINT

        transfers = await tenant_db.execute(
            select(PhysicalCleanupTask.artifact_id, PhysicalCleanupTask.qualified_table_name)
            .where(
                PhysicalCleanupTask.model_id == model_id,
                PhysicalCleanupTask.artifact_kind == "named_query",
                PhysicalCleanupTask.requested_by == TARGET_REPOINT,
                PhysicalCleanupTask.status != "succeeded",
            )
        )
        detached_names = {(qid, name.rsplit(".", 1)[-1]) for qid, name in transfers}
    await _insert_named_queries(
        model_id, snapshot, tenant_db, mode=mode, reseed=destination_seed,
        repointed_targets=repointed_targets, detached_names=detached_names,
    )
    await restore_named_query_runtime(
        model_id, nq_runtime, tenant_db, requested_by=actor, publishing_restore=publishing_restore,
    )
    await _insert_drill_through_sets(model_id, snapshot, tenant_db)
    # Bug-11135: materialisations reference personas through immediate foreign
    # keys. Restore their validated governance before inserting aggregates or
    # pockets, retaining the existing preservation flags for definition revert.
    if not preserve_pockets and restore_governance:
        await _insert_personas(model_id, snapshot, tenant_db)
    not_imported: list[AggregateNotImported] = []
    if not preserve_aggregates:
        # F-013-05: on an import (force_aggregate_pending), the snapshot's
        # aggregate rows carry the SOURCE model's physical table names
        # (agg_<source_seed>_<suffix>). Rebind them to the destination model's
        # seed so a clone's refresh never writes onto the source's physical
        # table — the seed segment is the destination model row's fresh seed.
        forced_pending = await _insert_aggregates(
            model_id, snapshot, tenant_db,
            force_pending=force_aggregate_pending,
            reseed=destination_seed if force_aggregate_pending else None,
            # Bug-8768 (B8768-R1-05): the append-only reset is keyed on the
            # rehydration MODE, not on force_pending — an import caller cannot
            # transfer a source assertion by omitting a physical-rebind flag.
            reset_incremental_authority=(mode == RehydrationMode.IMPORT),
        )
        await _insert_aggregate_lifecycle(model_id, snapshot, tenant_db)
        # Only the aggregates that fit the model as imported are created.
        not_imported = await _keep_only_the_imported_aggregates_that_fit(
            model_id, tenant_db
        )
        _dropped = {a.aggregate_id for a in not_imported}
        forced_pending = [f for f in forced_pending or [] if f[0] not in _dropped]
        # Bug-5346: import/reseed forces healthy aggregates to ``pending``
        # (F-013-05 — their snapshot points at the source model's tables, so
        # they must be rebuilt against this destination before serving).
        # Previously this was silent, so the active set appeared to vanish.
        # Record one lifecycle event per forced aggregate AND one summary
        # alert so the transition is auditable and the operator knows a
        # rebuild is pending (the scheduler refresh sweep promotes pending →
        # active on its next run; see execution_aggregate-health-and-import-recovery).
        if forced_pending:
            now = datetime.now(timezone.utc)
            for agg_id, prior_status in forced_pending:
                tenant_db.add(
                    AggregateLifecycleEvent(
                        model_id=model_id,
                        aggregate_id=agg_id,
                        event_type="pending_on_import",
                        reason="forced pending on import; awaiting rebuild",
                        payload={"prior_status": prior_status},
                    )
                )
            tenant_db.add(
                ModelAlert(
                    model_id=model_id,
                    severity="info",
                    category="aggregate_lifecycle",
                    title=(
                        f"{len(forced_pending)} aggregate(s) set pending after import"
                    ),
                    detail=(
                        f"{len(forced_pending)} aggregate(s) were set to 'pending' "
                        "because their materialised tables must be rebuilt against "
                        "this model's target before they can serve queries. They "
                        "are not lost — the scheduled refresh sweep rebuilds them "
                        "(pending → active) on its next run, or trigger a refresh "
                        "from the Aggregates panel."
                    ),
                    related_object_type="aggregate_import",
                    # Fresh id per import so the partial-unique dedup index
                    # (model_id, category, related_object_type, related_object_id)
                    # never collides across repeated imports/reseeds.
                    related_object_id=uuid.uuid4(),
                    first_seen_at=now,
                    last_seen_at=now,
                )
            )
    if not preserve_pockets:
        await _insert_pockets(
            model_id, snapshot, tenant_db,
            force_stale=force_pocket_stale,
            reseed=destination_seed if force_pocket_stale else None,
        )
    # Bug-6205: data tags (+ persona tag restrictions) and row-security rules
    # are governance — skipped on revert so live governance is not clobbered.
    if restore_governance:
        await _insert_data_tags(model_id, snapshot, tenant_db)
        await _insert_row_security(model_id, snapshot, tenant_db)
    await _insert_glossary(model_id, snapshot, tenant_db)
    await _insert_source_statistics(model_id, snapshot, tenant_db)
    await _insert_source_join_statistics(model_id, snapshot, tenant_db)
    await _insert_ai_scheduler(model_id, snapshot, tenant_db, llm_id_remap=llm_id_remap)
    await _insert_lineage(model_id, snapshot, tenant_db)
    # v3 model-scoped config families (F-013-06). Translations land last:
    # their entity_id may reference a measure/dimension/glossary entry that was
    # reinserted above, but EntityTranslation has no DB FK on entity_id (it is
    # a soft reference), so order is not load-bearing — kept here for clarity.
    await _insert_model_parameters(model_id, snapshot, tenant_db)
    await _insert_model_alias_map(model_id, snapshot, tenant_db)
    await _insert_refresh_sla_config(model_id, snapshot, tenant_db)
    await _insert_data_quality_rules(model_id, snapshot, tenant_db)
    await _insert_entity_translations(model_id, snapshot, tenant_db)

    # 4. Replace model_settings rows.
    valid_target_ids = {
        str(t["id"]) for t in (snapshot.get("data_targets") or []) if t.get("id")
    }
    settings = dict(snapshot.get("model_settings") or {})
    # The legacy threshold controlled both admission and served-hit retention.
    previous_threshold = settings.pop("pocket.min_hits_24h", None)
    if previous_threshold is not None:
        settings.setdefault("pocket.min_demand", previous_threshold)
        settings.setdefault("pocket.min_served_hits_24h", previous_threshold)
    if settings.get("pocket.target_id") and str(settings["pocket.target_id"]) not in valid_target_ids:
        raise SnapshotSchemaError("model_settings.pocket.target_id: target absent from snapshot")
    await tenant_db.execute(
        delete(ModelSetting).where(ModelSetting.model_id == model_id)
    )
    for key, value in settings.items():
        tenant_db.add(
            ModelSetting(
                model_id=model_id,
                key=key,
                value_json=value,
                updated_by=actor,
            )
        )

    # 5. Update Model scalar fields + canvas_layout. Excludes id, project_id,
    #    slug, deployed_version_id, last_deployed_at and optimizer artifact stamps —
    #    those are stable / managed elsewhere. The predictive stamps are
    #    explicitly cleared because a restore updates an existing model row;
    #    omission alone would retain the pre-restore artifact claim.
    snap_model = snapshot.get("model") or {}
    update_kwargs: dict[str, Any] = {}
    uuid_fields = _model_uuid_fields()
    # Bug-8950: ``models.target_id`` is a tenant-schema-wide FK to a DataTarget
    # and is restored by the generic model-scalar copy below. A hand-edited or
    # cross-project bundle can re-point the model's DEFAULT materialisation
    # destination — and thus the project_connection_id credentials future
    # aggregates/pockets inherit — at another project's DataTarget (the API
    # guard refuses this on the write path). Only THIS snapshot's targets are
    # (re)inserted, so a target_id outside snap["data_targets"] is refused.
    for field in _model_scalar_fields():
        # F-013-05: on import the destination model carries a fresh seed and
        # its aggregate/pocket physical names were rebound to it. Overwriting
        # `seed` with the source model's value (it IS in the snapshot) would
        # make future optimizer-created aggregates collide with the source's
        # `agg_<source_seed>_*` namespace again. Keep the destination seed.
        if field == "seed" and preserve_destination_seed:
            continue
        if field in snap_model:
            val = snap_model[field]
            if field in uuid_fields:
                val = _coerce_uuid(val)
            if (
                field == "target_id"
                and val is not None
                and str(val) not in valid_target_ids
            ):
                raise SnapshotSchemaError("model.target_id: target absent from snapshot")
            update_kwargs[field] = val
    if not keep_serving_artifacts:
        update_kwargs.update({
            "predictive_built_for_version_id": None,
            "predictive_built_for_epoch": None,
        })
    if update_kwargs:
        await tenant_db.execute(
            _typed_values(update(Model).where(Model.id == model_id), update_kwargs)
        )

    # 6. A revert can re-point a shared source. Invalidate every model that
    # reads it before its artifact can serve rows built from the former source.
    await _invalidate_borrowing_models_on_source_repoint(
        snapshot,
        tenant_db,
        pre_revert_source_connection_ids,
        project_id=project_id,
    )

    # 7. Check the preserved materializations against the restored model.
    # Bug-7146: pass the snapshot so the validator can stale-mark
    # aggregates whose materialised content may not match the reverted-to
    # definitions.
    if publishing_restore:
        from shared.semantic.model_validator import revalidate_aggregates

        await revalidate_aggregates(model_id, tenant_db)
        await tenant_db.execute(
            update(NamedQueryArtifact)
            .where(
                NamedQueryArtifact.named_query_id.in_(
                    select(NamedQuery.id).where(NamedQuery.model_id == model_id)
                ),
                NamedQueryArtifact.status == "stale",
                NamedQueryArtifact.retired_at.is_(None),
            )
            .values(publication_rebuild=True)
        )
    elif preserve_aggregates and not keep_serving_artifacts:
        await _validate_preserved_aggregates(
            model_id, tenant_db, snapshot=snapshot,
        )
    if preserve_pockets and not keep_serving_artifacts and not publishing_restore:
        await _validate_preserved_pockets(model_id, tenant_db)
    if restore_shared_calculations and snapshot.get("semantic_programs"):
        from shared.semantic.model_validator import SHARED_CALCULATION, shared_calculation_reason

        for declaration in snapshot["semantic_programs"]:
            reason = await shared_calculation_reason(
                tenant_db, model_row.project_id, declaration["semantic_program"],
                kind=SHARED_CALCULATION,
            )
            if reason:
                raise SnapshotSchemaError(f"Calculation '{declaration['name']}': {reason}")
    return not_imported


# ---------------------------------------------------------------------------
# Validation for preserved materializations
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class AggregateNotImported:
    """An aggregate of an import bundle that does not fit the imported model."""

    aggregate_id: UUID
    physical_table_name: str
    grain: tuple[str, ...]
    reason: str


async def _keep_only_the_imported_aggregates_that_fit(
    model_id: UUID, db: AsyncSession
) -> list[AggregateNotImported]:
    """Check the bundle's aggregates against the model as imported.

    The model was replaced and its aggregates came with the bundle. The one
    shared rule (``model_validator.validate_aggregate``) decides each:

    - One that does not fit is not created: its rows are removed again before
      the import commits, and it is returned with the reason so the import
      result can name it. Nothing was built for it here.
    - One that fits waits for its first build and answers no query until
      then. That includes one the exporting model held disabled because it
      did not fit there: the reason belonged to the other model. One a
      modeller switched off (disabled, no reason) stays switched off.
    """
    from shared.materialization.status import DISABLED, PENDING
    from shared.semantic.model_validator import aggregate_verdicts

    await db.flush()
    not_imported: list[AggregateNotImported] = []
    for agg, reason in await aggregate_verdicts(model_id, db):
        if reason is None:
            if agg.status == DISABLED and agg.invalid_reason:
                agg.status = PENDING
                agg.invalid_reason = None
            continue
        not_imported.append(
            AggregateNotImported(
                aggregate_id=agg.id,
                physical_table_name=agg.physical_table_name,
                grain=tuple(str(g) for g in (agg.grain or [])),
                reason=reason,
            )
        )
    unfit_ids = [n.aggregate_id for n in not_imported]
    if unfit_ids:
        # Statement-form deletes that name the mapped class, written in this
        # function: the model write-lock guard derives the snapshot-owned
        # tables from this module's writes. It cannot resolve an ORM instance
        # delete, and it follows a call one level only, so these stay here
        # (this function is called only when aggregates are not preserved).
        # Children first, explicitly, as in the wholesale removal.
        await db.execute(
            delete(QuantileCoverage).where(
                QuantileCoverage.aggregate_definition_id.in_(unfit_ids)
            )
        )
        await db.execute(
            delete(AggregateColumn).where(
                AggregateColumn.aggregate_definition_id.in_(unfit_ids)
            )
        )
        await db.execute(
            delete(AggregateRefreshPolicy).where(
                AggregateRefreshPolicy.aggregate_definition_id.in_(unfit_ids)
            )
        )
        await db.execute(
            delete(AggregateRefreshRun).where(
                AggregateRefreshRun.aggregate_definition_id.in_(unfit_ids)
            )
        )
        await db.execute(
            delete(AggregateLifecycleEvent).where(
                AggregateLifecycleEvent.aggregate_id.in_(unfit_ids)
            )
        )
        await db.execute(
            delete(AggregateDefinition).where(AggregateDefinition.id.in_(unfit_ids))
        )
    await db.flush()
    return not_imported


async def _validate_preserved_aggregates(
    model_id: UUID,
    db: AsyncSession,
    *,
    snapshot: dict[str, Any] | None = None,
) -> None:
    """Disable or stale-mark the preserved aggregates after a rehydration.

    Two steps:
    1. Validity: every aggregate is checked against the restored model with
       the one shared rule (``model_validator.revalidate_aggregates``). One
       that no longer fits is disabled with its reason; one that fits again
       returns to service.
    2. Bug-7146: definition drift — mark ``is_stale=True`` any surviving
       ``active`` aggregate so its materialised content is rebuilt against
       the current (reverted-to) measure/dimension definitions. The
       aggregate's physical table was built against the *pre-revert*
       definitions; the serving contract is the *deployed snapshot*, and
       nothing else detects that the two have diverged. Stale-marking
       triggers the scheduler refresh sweep to rebuild the aggregate from
       the now-current definitions, closing the draft-leak-via-refresh
       and stale-content-after-revert windows documented in the finding.

       When ``snapshot`` is provided (the revert/import path), the
       validator compares each aggregate column's linked measure
       definition against the snapshot's measure definition. If ANY
       value-defining field differs (expression, default_agg,
       source_column_id, semi_additive_behavior), the aggregate is
       stale. When ``snapshot`` is None (legacy callers), all non-
       invalid/non-retired aggregates are stale-marked conservatively.
    """
    from shared.semantic.model_validator import revalidate_aggregates

    await revalidate_aggregates(model_id, db)
    await db.flush()

    agg_q = await db.execute(
        select(AggregateDefinition).where(
            AggregateDefinition.model_id == model_id,
            AggregateDefinition.status.notin_(["retired", "invalid"]),
        )
    )
    aggregates = list(agg_q.scalars().all())

    # Build a lookup of snapshot measure definitions by id for drift
    # comparison. The value-defining fields are those that change the
    # materialised aggregate content: expression, default_agg,
    # source_column_id, and semi_additive_behavior.
    _DEFINITION_FIELDS = (
        "expression", "default_agg", "source_column_id",
        "semi_additive_behavior",
    )
    snap_measures_by_id: dict[str, dict[str, Any]] = {}
    if snapshot:
        for m in snapshot.get("measures") or []:
            mid = m.get("id")
            if mid:
                snap_measures_by_id[str(mid)] = m

    for agg in aggregates:
        # Bug-7146: stale-mark surviving aggregates whose measure
        # definitions may have drifted from what the aggregate's
        # physical table contains.
        if agg.is_stale:
            continue  # already stale

        should_stale = False
        if snap_measures_by_id:
            # Compare each aggregate column's linked measure against
            # the snapshot's definition of that measure.
            agg_cols_q = await db.execute(
                select(AggregateColumn).where(
                    AggregateColumn.aggregate_definition_id == agg.id
                )
            )
            for ac in agg_cols_q.scalars().all():
                if ac.measure_id is None:
                    # No versioned measure to compare (including row count).
                    should_stale = True
                    break
                snap_m = snap_measures_by_id.get(str(ac.measure_id))
                if snap_m is None:
                    # Measure id not present in snapshot — it was
                    # dropped in the reverted-to version.
                    should_stale = True
                    break
                # Compare live measure (just rehydrated from snapshot)
                # against the snapshot. If definitions match, the
                # aggregate MIGHT still be valid — but it was built
                # against pre-revert definitions which are unknown.
                # Conservative: always stale-mark on revert.
                should_stale = True
                break
        else:
            # No snapshot provided — conservative stale-mark.
            should_stale = True

        if should_stale:
            await db.execute(
                update(AggregateDefinition)
                .where(AggregateDefinition.id == agg.id)
                .values(is_stale=True)
            )


async def _validate_preserved_pockets(model_id: UUID, db: AsyncSession) -> None:
    """Mark preserved pockets non-serving after a revert/rehydration.

    Two reasons, and the second is unconditional:

    1. a predicate dimension the pocket filters on no longer exists in the
       reverted-to model;
    2. Bug-8602: the revert UPSERTS every column of ``data_sources`` from the
       snapshot, including ``project_connection_id``. Reverting past a source
       re-point therefore silently changes WHICH database the model reads,
       while the preserved pocket still holds rows materialised from the other
       one. Nothing else catches that for a pocket: the control-plane
       invalidator is not on this path (the rehydrator writes the column
       directly), and a pocket carries no source build binding for the
       serve-time guard to refuse (Bug-8780).

    Reason 2 is deliberately not narrowed to "the connection actually changed".
    A revert can also move measures, dimensions and joins under a preserved
    pocket, and ``_validate_preserved_aggregates`` already stale-marks every
    surviving aggregate for exactly that reason (Bug-7146). Matching that
    policy keeps one rule for both artifact kinds; over-invalidation costs a
    refresh, under-invalidation serves rows from the wrong database.
    """
    # Get current dimension names for this model
    dim_q = await db.execute(
        select(Dimension.name).where(Dimension.model_id == model_id)
    )
    valid_dims = {r[0] for r in dim_q.all()}

    # Check each pocket's predicates
    pocket_q = await db.execute(
        select(PocketDefinition).where(PocketDefinition.model_id == model_id)
    )
    for pocket in pocket_q.scalars().all():
        # Bug-7299 (cont.): PocketPredicate stores the dimension column
        # name in ``column_name``, not ``dimension_name`` (which doesn't
        # exist on the model).
        pred_q = await db.execute(
            select(PocketPredicate.column_name).where(
                PocketPredicate.pocket_definition_id == pocket.id
            )
        )
        pred_dims = {r[0] for r in pred_q.all()}
        missing = pred_dims - valid_dims
        # Bug-7299: PocketDefinition has no ``is_stale`` column — the freshness
        # field is ``status`` (matcher keys on status=="fresh"). Writing
        # ``is_stale=True`` crashed with "Unconsumed column names", breaking
        # every revert where a preserved pocket referenced a dropped dimension.
        # Aligned with the aggregate validator's pattern: mark the pocket
        # ``stale`` so the matcher ignores it until it is rebuilt.
        #
        # Bug-8602: applied to EVERY preserved pocket, not only one whose
        # predicate dimension vanished — see this function's docstring. A
        # retired pocket is left alone, matching the invalidators elsewhere.
        if pocket.retired_at is not None:
            continue
        # Rehydration changes the model definition/source regardless of the
        # prior population verdict. Always withdraw the physical generation
        # and clear proof/trust; preserving an old ineligible label would let a
        # later matcher proof reactivate rows built for the reverted definition.
        await db.execute(
            update(PocketDefinition)
            .where(PocketDefinition.id == pocket.id)
            .values(
                status="stale",
                # Keep a more specific live reason and any separate refresh failure.
                invalidation_reason=func.coalesce(
                    func.nullif(PocketDefinition.invalidation_reason, ""),
                    POCKET_DEFINITION_CHANGE_REASON,
                ),
                population_eligibility="unknown",
                population_eligibility_reason=None,
                population_proof_fingerprint=None,
                row_manifest=None,
                active_refresh_run_id=None,
                built_for_version_id=None,
                built_for_epoch=None,
            )
        )


# ---------------------------------------------------------------------------
# Bug-8836: source repoint widening for revert
# ---------------------------------------------------------------------------


async def _invalidate_borrowing_models_on_source_repoint(
    snapshot: dict[str, Any],
    db: AsyncSession,
    pre_revert_connection_ids: dict[str, str],
    *,
    project_id: UUID,
) -> None:
    """Invalidate artifacts on models borrowing DataSources changed by revert.

    Bug-8836: a revert upserts every column of ``data_sources`` from the
    snapshot, including ``project_connection_id``. Reverting past a source
    re-point silently changes which database the reverted model reads, while
    another model borrowing the SAME DataSource continues serving rows
    materialised from the previous database.

    ``update_source`` already widens its invalidation via
    ``model_ids_reading_source``. The revert path does not — the rehydrator
    writes ``project_connection_id`` directly with no invalidator at all.

    This function compares every snapshot binding with the value captured
    before the rehydrator changed it, and for each changed source calls
    ``invalidate_artifacts_for_model`` on EVERY
    model whose tables read through it (via ``model_ids_reading_source``),
    not only the reverted model. A model whose deployed version still reads the
    source counts even when its draft no longer does.
    """
    from shared.aggregate_connection import deployed_model_ids_reading_source, model_ids_reading_source
    from shared.artifact_target_binding import invalidate_artifacts_for_model

    snapshot_sources = snapshot.get("data_sources") or []
    if not snapshot_sources or not pre_revert_connection_ids:
        return

    changed_models: dict[UUID, list[str]] = {}
    for s in snapshot_sources:
        sid = _coerce_uuid(s.get("id"))
        if sid is None:
            continue
        sid_str = str(sid)
        snap_conn_id = str(s.get("project_connection_id", ""))
        live_conn_id = pre_revert_connection_ids.get(sid_str, "")
        if snap_conn_id and live_conn_id and snap_conn_id != live_conn_id:
            models = {
                *await model_ids_reading_source(sid, db),
                *await deployed_model_ids_reading_source(sid, db, project_id=project_id),
            }
            for mid in models:
                if mid not in changed_models:
                    changed_models[mid] = []
                changed_models[mid].append(sid_str)

    for mid, source_refs in changed_models.items():
        await invalidate_artifacts_for_model(
            db, mid,
            reason=(
                f"Model revert changed project_connection_id on "
                f"DataSource(s) {', '.join(source_refs)}, which this "
                f"model's tables read from."
            ),
        )


# ---------------------------------------------------------------------------
# Truncate
# ---------------------------------------------------------------------------

async def _truncate_model_children(
    model_id: UUID,
    db: AsyncSession,
    *,
    preserve_aggregates: bool = False,
    preserve_pockets: bool = False,
    preserve_targets: bool = False,
    restore_governance: bool = True,
) -> None:
    """Delete every per-model child row in dependency-safe order.

    When ``preserve_aggregates`` is True, aggregate definitions and their
    children (columns, policies, runs) are left untouched. They will be
    validated after rehydration and marked invalid if dependencies are
    missing.

    When ``preserve_pockets`` is True, pocket definitions and their
    children are left untouched.

    When ``restore_governance`` is False (revert), the governance tables
    (data_tags, personas, row_security_rules) are left untouched so the
    caller can preserve live governance across a definition-only rebuild
    (Bug-6205). Their FK links into the rebuilt tables/columns are re-attached
    by the caller after reinsert.
    """

    # Aggregate columns + refresh policies + refresh runs are children of
    # aggregate_definitions. Skip if preserving aggregates.
    if not preserve_aggregates:
        agg_ids_q = await db.execute(
            select(AggregateDefinition.id).where(AggregateDefinition.model_id == model_id)
        )
        agg_ids = [r[0] for r in agg_ids_q.all()]
        if agg_ids:
            # Bug-7852: delete QuantileCoverage rows before their parent
            # AggregateColumn rows (defence-in-depth; CASCADE would also
            # handle this, but explicit delete is deterministic across DBs).
            await db.execute(
                delete(QuantileCoverage).where(
                    QuantileCoverage.aggregate_definition_id.in_(agg_ids)
                )
            )
            await db.execute(
                delete(AggregateColumn).where(AggregateColumn.aggregate_definition_id.in_(agg_ids))
            )
            await db.execute(
                delete(AggregateRefreshPolicy).where(
                    AggregateRefreshPolicy.aggregate_definition_id.in_(agg_ids)
                )
            )
            await db.execute(
                delete(AggregateRefreshRun).where(
                    AggregateRefreshRun.aggregate_definition_id.in_(agg_ids)
                )
            )
        # Aggregate lifecycle events: FK to model_id (CASCADE) + aggregate_id
        # (SET NULL). Delete by model_id so we don't leave stale rows.
        await db.execute(
            delete(AggregateLifecycleEvent).where(
                AggregateLifecycleEvent.model_id == model_id
            )
        )
        await db.execute(
            delete(AggregateDefinition).where(AggregateDefinition.model_id == model_id)
        )

    # Hierarchy children
    hier_ids_q = await db.execute(
        select(HierarchyDefinition.id).where(HierarchyDefinition.model_id == model_id)
    )
    hier_ids = [r[0] for r in hier_ids_q.all()]
    if hier_ids:
        level_ids_q = await db.execute(
            select(HierarchyLevel.id).where(HierarchyLevel.hierarchy_id.in_(hier_ids))
        )
        level_ids = [r[0] for r in level_ids_q.all()]
        if level_ids:
            await db.execute(
                delete(HierarchyLevelAttribute).where(
                    HierarchyLevelAttribute.level_id.in_(level_ids)
                )
            )
        await db.execute(
            delete(HierarchyLevel).where(HierarchyLevel.hierarchy_id.in_(hier_ids))
        )
    await db.execute(
        delete(HierarchyDefinition).where(HierarchyDefinition.model_id == model_id)
    )

    # Drill-through sets (per-measure; CASCADE from measures, but delete
    # explicitly so the order is deterministic).
    measure_ids_q = await db.execute(
        select(Measure.id).where(Measure.model_id == model_id)
    )
    measure_ids = [r[0] for r in measure_ids_q.all()]
    if measure_ids:
        await db.execute(
            delete(DrillThroughSet).where(
                DrillThroughSet.measure_id.in_(measure_ids)
            )
        )

    # Fact groups own only declaration/binding rows. Delete the declaration
    # children before rebuilding tables and measures so the existing
    # model-table RESTRICT FKs remain safe.
    fact_group_ids_q = await db.execute(
        select(FactGroup.id).where(FactGroup.model_id == model_id)
    )
    fact_group_ids = [r[0] for r in fact_group_ids_q.all()]
    # Conformed bindings point at fact groups and dimensions. They are
    # model-definition rows and must be removed before either parent is
    # rebuilt; the project-scoped ConformedDimension identities remain.
    await db.execute(
        delete(FactGroupDimensionBinding).where(
            FactGroupDimensionBinding.model_id == model_id
        )
    )
    if fact_group_ids:
        await db.execute(
            delete(FactGroupTableBinding).where(
                FactGroupTableBinding.fact_group_id.in_(fact_group_ids)
            )
        )
        await db.execute(
            delete(FactGroup).where(FactGroup.id.in_(fact_group_ids))
        )

    # Named sets + KPIs are NOT truncated here. Bug-7982 (Codex residual 3): they
    # are UPSERTED IN PLACE by ``_upsert_definition_rows`` so their
    # ondelete=CASCADE children (version history, usage, KPI snapshot/latest) are
    # never cascade-deleted — which is what races a concurrent lock-less child
    # writer. A KPI's measure/dimension self-references are ``ondelete=SET NULL``,
    # so the measure/dimension deletes below simply NULL them and the KPI upsert
    # (after measures/dimensions are reinserted) restores them from the snapshot.

    # Measures + dimensions
    program_ids = (await db.scalars(select(Measure.semantic_program_id).where(
        Measure.model_id == model_id, Measure.semantic_program_id.is_not(None),
    ))).all()
    await db.execute(delete(Measure).where(Measure.model_id == model_id))
    if program_ids:
        # The program of a composite measure belongs to that measure alone.
        await db.execute(delete(ProjectCrossModelRecipe).where(ProjectCrossModelRecipe.id.in_(program_ids)))
    await db.execute(delete(Dimension).where(Dimension.model_id == model_id))

    # Source-join statistics depend on Join.id (CASCADE). Delete before joins.
    join_ids_q = await db.execute(
        select(Join.id).where(Join.model_id == model_id)
    )
    join_ids = [r[0] for r in join_ids_q.all()]
    if join_ids:
        await db.execute(
            delete(SourceJoinStatistics).where(
                SourceJoinStatistics.join_id.in_(join_ids)
            )
        )

    # Joins
    await db.execute(delete(Join).where(Join.model_id == model_id))

    # Personas (referenced by pockets via SET NULL — order doesn't strictly
    # matter, but we delete pockets-and-friends after personas elsewhere).
    # Glossary (CASCADE on entry_id from synonyms/attachments)
    glossary_ids_q = await db.execute(
        select(GlossaryEntry.id).where(GlossaryEntry.model_id == model_id)
    )
    glossary_ids = [r[0] for r in glossary_ids_q.all()]
    if glossary_ids:
        await db.execute(
            delete(GlossaryAttachment).where(
                GlossaryAttachment.entry_id.in_(glossary_ids)
            )
        )
        await db.execute(
            delete(GlossarySynonym).where(
                GlossarySynonym.entry_id.in_(glossary_ids)
            )
        )
    await db.execute(
        delete(GlossaryEntry).where(GlossaryEntry.model_id == model_id)
    )

    # Data tags (F-008-09): column-assignment rows and persona tag
    # restrictions cascade from the tag side. Tags hang off model columns,
    # which are always rebuilt, so tags are always rebuilt too.
    # Bug-6205: on revert governance is preserved — keep the tag rows; their
    # data_tag_columns links (CASCADE off the column rebuild) are re-attached
    # by the caller.
    if restore_governance:
        await db.execute(delete(DataTag).where(DataTag.model_id == model_id))

    # Pocket children + pockets, then personas.
    # Personas are preserved alongside pockets since pockets reference them.
    if not preserve_pockets:
        pocket_ids_q = await db.execute(
            select(PocketDefinition.id).where(PocketDefinition.model_id == model_id)
        )
        pocket_ids = [r[0] for r in pocket_ids_q.all()]
        if pocket_ids:
            await db.execute(
                delete(PocketPredicate).where(
                    PocketPredicate.pocket_definition_id.in_(pocket_ids)
                )
            )
            await db.execute(
                delete(PocketRefreshPolicy).where(
                    PocketRefreshPolicy.pocket_definition_id.in_(pocket_ids)
                )
            )
            await db.execute(
                delete(PocketRefreshRun).where(
                    PocketRefreshRun.pocket_definition_id.in_(pocket_ids)
                )
            )
        await db.execute(
            delete(PocketDefinition).where(PocketDefinition.model_id == model_id)
        )
    # Named Query children + definitions are always rebuilt from the snapshot.
    # Unlike pockets, ``preserve_pockets=True`` is not a Named Query preserve
    # flag: RESTORE must reinsert the surviving definition/artifact with the
    # same ids and physical name while clearing live run/manifest state. Delete
    # order matters because the artifact points at refresh runs (SET NULL), so
    # artifacts go first. This also keeps IMPORT and RESTORE on one funnel.
    # Discard-draft keeps run history and compatible runtime state through
    # ``preserve_named_query_runtime`` (captured before, restored after).
    nq_ids_q = await db.execute(
        select(NamedQuery.id).where(NamedQuery.model_id == model_id)
    )
    nq_ids = [r[0] for r in nq_ids_q.all()]
    if nq_ids:
        await db.execute(
            delete(NamedQueryArtifact).where(
                NamedQueryArtifact.named_query_id.in_(nq_ids)
            )
        )
        await db.execute(
            delete(NamedQueryRefreshPolicy).where(
                NamedQueryRefreshPolicy.named_query_id.in_(nq_ids)
            )
        )
        await db.execute(
            delete(NamedQueryRefreshRun).where(
                NamedQueryRefreshRun.named_query_id.in_(nq_ids)
            )
        )
    await db.execute(
        delete(NamedQuery).where(NamedQuery.model_id == model_id)
    )
    if not preserve_pockets:
        # Bug-6205: personas are governance — keep them on revert.
        if restore_governance:
            await db.execute(delete(Persona).where(Persona.model_id == model_id))

    # Row-security rules: FK to model_tables.mapping_table_id is RESTRICT, so
    # this MUST come before model_tables are deleted.
    # Bug-6205: on revert governance is preserved — keep the rules. The caller
    # detached mapping_table_id before this truncate so the RESTRICT FK does
    # not block the model_tables delete, then re-points it after the rebuild.
    if restore_governance:
        await db.execute(
            delete(RowSecurityRule).where(RowSecurityRule.model_id == model_id)
        )

    # AI scheduler config
    await db.execute(
        delete(ModelAISchedulerConfig).where(ModelAISchedulerConfig.model_id == model_id)
    )

    # v3 model-scoped config families (F-013-06). Each cascades on model_id;
    # DataQualityViolation children cascade off DataQualityRule, so deleting
    # the rules is enough. Replaced wholesale from the snapshot below.
    await db.execute(
        delete(ModelParameter).where(ModelParameter.model_id == model_id)
    )
    await db.execute(
        delete(ModelAliasMap).where(ModelAliasMap.model_id == model_id)
    )
    await db.execute(
        delete(RefreshSLAConfig).where(RefreshSLAConfig.model_id == model_id)
    )
    await db.execute(
        delete(DataQualityRule).where(DataQualityRule.model_id == model_id)
    )
    await db.execute(
        delete(EntityTranslation).where(EntityTranslation.model_id == model_id)
    )

    # Lineage mappings
    await db.execute(delete(LineageMapping).where(LineageMapping.model_id == model_id))

    # UDAs (must come before columns because UDAs reference columns by id)
    uda_ids_q = await db.execute(
        select(UserDefinedAttribute.id).where(UserDefinedAttribute.model_id == model_id)
    )
    uda_ids = [r[0] for r in uda_ids_q.all()]
    if uda_ids:
        await db.execute(
            delete(UserDefinedAttributeColumnRef).where(
                UserDefinedAttributeColumnRef.attribute_id.in_(uda_ids)
            )
        )
    await db.execute(
        delete(UserDefinedAttribute).where(UserDefinedAttribute.model_id == model_id)
    )

    # Columns + tables. Source statistics first (FK to model_table_id and
    # data_source_id, both CASCADE — but delete explicitly so a v1 snapshot
    # rehydrate doesn't surprise us with leftover rows).
    table_ids_q = await db.execute(
        select(ModelTable.id).where(ModelTable.model_id == model_id)
    )
    table_ids = [r[0] for r in table_ids_q.all()]
    source_ids_q = await db.execute(
        select(DataSource.id).where(DataSource.model_id == model_id)
    )
    source_ids = [r[0] for r in source_ids_q.all()]
    if source_ids:
        # Column stats are children of source_statistics; delete first.
        stat_ids_q = await db.execute(
            select(SourceStatistics.id).where(
                SourceStatistics.data_source_id.in_(source_ids)
            )
        )
        stat_ids = [r[0] for r in stat_ids_q.all()]
        if stat_ids:
            await db.execute(
                delete(SourceColumnStatistics).where(
                    SourceColumnStatistics.source_statistics_id.in_(stat_ids)
                )
            )
        await db.execute(
            delete(SourceStatistics).where(
                SourceStatistics.data_source_id.in_(source_ids)
            )
        )
        await db.execute(
            delete(CalendarTable).where(CalendarTable.data_source_id.in_(source_ids))
        )
    if table_ids:
        await db.execute(
            delete(ModelColumn).where(ModelColumn.model_table_id.in_(table_ids))
        )
    # The direct alias relationship is RESTRICT. Rebuild all occurrences only
    # after removing dependent aliases; the snapshot inserter recreates
    # canonical rows before aliases and validates the self-FK deterministically.
    await db.execute(
        delete(ModelTable).where(
            ModelTable.model_id == model_id,
            ModelTable.alias_of_table_id.is_not(None),
        )
    )
    await db.execute(delete(ModelTable).where(ModelTable.model_id == model_id))

    # Sources + targets (last because tables reference sources).
    # F-013-02: when aggregates/pockets are preserved, their surviving rows
    # FK-reference data_targets (NOT NULL, no ondelete), so deleting the
    # targets here raises an FK violation. Keep them in place; they are
    # upserted from the snapshot by _insert_data_sources_and_targets instead.
    if not preserve_targets:
        await db.execute(delete(DataTarget).where(DataTarget.model_id == model_id))
        await db.execute(delete(DataSource).where(DataSource.model_id == model_id))


# ---------------------------------------------------------------------------
# Inserters
# ---------------------------------------------------------------------------

def _strip_pk_and_uuids(row: dict[str, Any]) -> dict[str, Any]:
    """A mutable copy of one snapshot row; values are typed at the write.

    Bug-6960: values are typed by the TARGET column's declared type when the
    statement is built (``_typed_values``), never by guessing from a string's
    shape, and NULL stays NULL instead of being dropped so a column default
    could replace it.
    """
    return dict(row)


def _typed_row(table: Any, row: dict[str, Any]) -> dict[str, Any]:
    """``row`` with every value converted to its column's declared type.

    A value that does not fit its column raises ``SnapshotSchemaError`` naming
    the column (owner ruling 21 Oct: incompatible data is reported, never
    changed silently). NULL is written as SQL NULL, including for JSON columns,
    whose driver would otherwise store the JSON ``null`` literal. A key that is
    not a column is passed on, so the statement itself refuses it.
    """
    from sqlalchemy import JSON, null

    from shared.deploy_resolver_core import SnapshotValueError, coerce_snapshot_column

    out: dict[str, Any] = {}
    for key, value in row.items():
        column = table.columns.get(key)
        if column is None:
            out[key] = value
        elif value is None:
            out[key] = null() if isinstance(column.type, JSON) else None
        else:
            try:
                out[key] = coerce_snapshot_column(value, column)
            except SnapshotValueError as exc:
                raise SnapshotSchemaError(str(exc)) from exc
    return out


def _typed_values(stmt: Any, row: dict[str, Any]) -> Any:
    """``stmt.values(**row)`` with the values typed for ``stmt``'s own table."""
    return stmt.values(**_typed_row(stmt.table, row))


def _snapshot_target_row(
    target: dict[str, Any], model_id: UUID, connection_id_remap: dict[str, str] | None,
) -> dict[str, Any]:
    row = _strip_pk_and_uuids(target)
    row["model_id"] = model_id
    if connection_id_remap:
        mapped = connection_id_remap.get(str(row.get("project_connection_id")))
        if mapped is not None:
            row["project_connection_id"] = UUID(mapped)
    config = sanitise_imported_config(
        row.get("config", {}), label="data target", name=row.get("display_name"),
    )
    # The connection is authoritative for the BigQuery project.
    config.pop("project_id", None)
    row["config"] = config
    return row


async def _detach_repointed_targets(
    model_id: UUID, snapshot: dict[str, Any], db: AsyncSession,
    connection_id_remap: dict[str, str] | None,
) -> set[UUID]:
    """Transfer old table ownership while the restore holds the model lock."""
    from shared.artifact_target_binding import (
        invalidate_artifacts_for_target, lock_artifact_storage_rows, target_routing_state,
    )
    from shared.physical_cleanup import PhysicalCleanupIdentityError

    moved_targets: set[UUID] = set()
    connection_ids: set[UUID | str | None] = set()
    for saved_target in snapshot.get("data_targets", []):
        row = _snapshot_target_row(saved_target, model_id, connection_id_remap)
        tid = _coerce_uuid(row.get("id"))
        if tid is None:
            continue
        target = await db.get(DataTarget, tid)
        if (
            target is not None
            and target.model_id == model_id
            and target_routing_state(target, row) != target_routing_state(target, {})
        ):
            moved_targets.add(tid)
            connection_ids.update((target.project_connection_id, row.get("project_connection_id")))
    if moved_targets:
        await lock_artifact_storage_rows(db, connection_ids=connection_ids, target_ids=moved_targets)
        for tid in sorted(moved_targets):
            try:
                await invalidate_artifacts_for_target(
                    db, tid, reason="Storage changed when restoring the model.", storage_edit=True,
                )
            except PhysicalCleanupIdentityError as exc:
                raise SnapshotSchemaError(str(exc)) from exc
    return moved_targets


async def _insert_data_sources_and_targets(
    model_id: UUID, snap: dict[str, Any], db: AsyncSession,
    connection_id_remap: dict[str, str] | None = None,
    *,
    upsert: bool = False,
    restore_warnings: list[ImportWarningResponse] | None = None,
) -> None:
    """Insert (or, when ``upsert`` is True, upsert) data sources and targets.

    F-013-02: revert preserves aggregates/pockets, whose rows FK-reference
    data_targets / data_sources. Those parents are therefore NOT truncated;
    they are upserted by id here so any snapshot-level change to a source /
    target is applied without breaking the surviving FK references.

    Bug-7147 [CORRECTNESS]: the upsert path previously only INSERTED/UPDATED the
    snapshot's rows — it never removed live sources/targets that the
    reverted-to snapshot did not contain. A model that gained a data source or
    target AFTER the reverted-to version therefore kept those "ghost" rows on
    revert, so the live model no longer matched the version it claimed to be.
    A revert must reconcile the live set to EXACTLY the snapshot's set. After
    the upserts, live rows whose id is absent from the snapshot are deleted,
    FK-safely: a target still referenced by a PRESERVED aggregate/pocket is a
    RESTRICT FK (no ondelete) and is skipped rather than deleted (the same FK
    chain that motivated preserve_targets in the first place) — that is not a
    ghost, it is an in-use target the revert cannot drop without also dropping
    the preserved materialisation. A source's children (model_tables etc.) were
    already truncated and are reinserted from the snapshot below, so a ghost
    source carries no live dependant and deletes cleanly.
    """
    # Bug-9285: import bypasses the DataSourceCreate / DataTargetCreate write
    # schemas entirely, so the ``_validate_non_sensitive_config`` gate that keeps
    # secrets out of these plaintext JSONB columns never runs on a bundle. A
    # hand-crafted or legacy bundle could therefore reintroduce a plaintext
    # secret that persists at rest and duplicates into every deployed snapshot.
    from shared.db.models import ProjectConnection
    from shared.schemas.connection_type import normalize_connection_type

    # Prepare the complete batch before the first INSERT/UPSERT.
    for family in ("data_sources", "data_targets"):
        for row in snap.get(family, []):
            sanitise_imported_config(row.get("config", {}), label=family)

    async def _write(model_cls: type, row: dict[str, Any]) -> None:
        if not upsert:
            await db.execute(_typed_values(insert(model_cls), row))
            return
        from sqlalchemy.dialects.postgresql import insert as pg_insert
        pk = row.get("id")
        if pk is None:
            await db.execute(_typed_values(insert(model_cls), row))
            return
        stmt = pg_insert(model_cls)
        typed = _typed_row(stmt.table, row)
        update_cols = {k: v for k, v in typed.items() if k != "id"}
        stmt = stmt.values(**typed).on_conflict_do_update(index_elements=["id"], set_=update_cols)
        await db.execute(stmt)

    snapshot_source_ids: set[UUID] = set()
    snapshot_target_ids: set[UUID] = set()
    remapped_source_connection_ids: set[UUID] = set()
    for s in snap.get("data_sources", []):
        connection_id = str(s.get("project_connection_id") or "")
        if connection_id_remap:
            connection_id = str(connection_id_remap.get(connection_id, connection_id))
        try:
            remapped_source_connection_ids.add(UUID(connection_id))
        except ValueError:
            pass
    source_connection_types: dict[str, str] = {}
    unconfigured_connections: set[str] = set()
    if remapped_source_connection_ids:
        for connection in (
            await db.execute(
                select(
                    ProjectConnection.id, ProjectConnection.connection_type, ProjectConnection.config,
                ).where(ProjectConnection.id.in_(remapped_source_connection_ids))
            )
        ).all():
            source_connection_types[str(connection.id)] = connection.connection_type
            if (connection.config or {}).get("import_placeholder"):
                unconfigured_connections.add(str(connection.id))

    # Bug-8602: TARGETS BEFORE SOURCES, and the order is load-bearing — do not
    # swap these two loops back.
    #
    # A revert holds both tables' row locks in ONE transaction (the upserts
    # below, then the artifact staling, then a single commit). An aggregate
    # build's finalisation ALSO takes both, via
    # ``shared/artifact_target_binding.lock_finalization_rows``, which fixes the
    # canonical order as ``project_connections -> data_targets -> data_sources``.
    # Upserting sources first made this the one writer that takes two of those
    # families in the opposite order, so a revert concurrent with a refresh or
    # an optimizer create on the same model deadlocked — reproduced against real
    # PostgreSQL. Whichever side Postgres aborts is bad: a 500 on a user-facing
    # revert, or a poisoned build session that cannot clean up its orphaned
    # physical table.
    #
    # Nothing else constrains the order (DataSource and DataTarget are siblings
    # under Model with no FK between them), and ``_reconcile_sources_and_targets``
    # below already deletes targets before sources, so this also makes the whole
    # revert transaction internally consistent.
    for t in snap.get("data_targets", []):
        row = _snapshot_target_row(t, model_id, connection_id_remap)
        tid = _coerce_uuid(row.get("id"))
        if tid is not None:
            snapshot_target_ids.add(tid)
        await _write(DataTarget, row)
    for s in snap.get("data_sources", []):
        row = _strip_pk_and_uuids(s)
        row["model_id"] = model_id
        # Pre-RA-1 snapshots may carry the dropped column data_sources.calendar_table_id;
        # the column no longer exists on DataSource. Drop defensively.
        row.pop("calendar_table_id", None)
        # Bug-9285: secret-like keys never reach the plaintext JSONB column.
        row["config"] = sanitise_imported_config(
            row.get("config", {}),
            label="data source",
            name=row.get("display_name"),
        )
        if connection_id_remap:
            old_cid = str(row.get("project_connection_id", ""))
            if old_cid in connection_id_remap:
                row["project_connection_id"] = UUID(connection_id_remap[old_cid])
        # The connection is the connector authority; the retained snapshot field
        # is written from the validated destination binding. An import keeps the
        # import label only while its connection is still an unconfigured
        # placeholder; a restore keeps the label its own model carries.
        destination_id = str(row.get("project_connection_id") or "")
        destination_type = source_connection_types.get(destination_id)
        keeps_label = row.get("source_type") == IMPORT_PLACEHOLDER and (
            upsert or destination_id in unconfigured_connections
        )
        if destination_type and not keeps_label:
            row["source_type"] = normalize_connection_type(destination_type)
        sid = _coerce_uuid(row.get("id"))
        if sid is not None:
            snapshot_source_ids.add(sid)
        await _write(DataSource, row)

    if not upsert:
        # Non-upsert callers truncate sources/targets wholesale before this
        # inserter runs, so there is nothing to reconcile — the live set is
        # exactly the snapshot's set already.
        return

    await _reconcile_sources_and_targets(
        model_id, db,
        snapshot_source_ids=snapshot_source_ids,
        snapshot_target_ids=snapshot_target_ids,
        restore_warnings=restore_warnings,
    )


async def _reconcile_sources_and_targets(
    model_id: UUID,
    db: AsyncSession,
    *,
    snapshot_source_ids: set[UUID],
    snapshot_target_ids: set[UUID],
    restore_warnings: list[ImportWarningResponse] | None = None,
) -> None:
    """Bug-7147: delete live data_sources/data_targets absent from the snapshot.

    Only runs on the preserve/upsert (revert) path, where sources/targets were
    NOT truncated. Reconciles the live set to exactly the snapshot's set so no
    ghost row survives a revert. A target still referenced by a preserved
    aggregate or pocket (RESTRICT FK) is retained: deleting it would violate the
    FK and 500 the revert, and it is genuinely in use by a surviving
    materialisation, so it is not a ghost the revert may drop.
    """
    # Live targets for this model.
    live_target_ids = {
        r[0] for r in (
            await db.execute(
                select(DataTarget.id).where(DataTarget.model_id == model_id)
            )
        ).all()
    }
    ghost_target_ids = live_target_ids - snapshot_target_ids
    if ghost_target_ids:
        # Targets referenced by a preserved aggregate/pocket are protected —
        # their RESTRICT FK forbids deletion and they are still serving.
        referenced_target_ids: set[UUID] = set()
        referenced_target_ids.update(
            r[0] for r in (
                await db.execute(
                    select(AggregateDefinition.target_id).where(
                        AggregateDefinition.model_id == model_id,
                        AggregateDefinition.target_id.in_(list(ghost_target_ids)),
                    )
                )
            ).all()
        )
        referenced_target_ids.update(
            r[0] for r in (
                await db.execute(
                    select(PocketDefinition.target_id).where(
                        PocketDefinition.model_id == model_id,
                        PocketDefinition.target_id.in_(list(ghost_target_ids)),
                    )
                )
            ).all()
        )
        deletable_targets = ghost_target_ids - referenced_target_ids
        if deletable_targets:
            await db.execute(
                delete(DataTarget).where(DataTarget.id.in_(list(deletable_targets)))
            )
        if referenced_target_ids:
            target_ids = [str(target) for target in sorted(referenced_target_ids)]
            _report_restore_warning(
                restore_warnings,
                make_import_warning(
                    code="snapshot_restore.targets_retained",
                    params={"targets": target_ids},
                    detail=f"Kept targets {', '.join(target_ids)} because existing aggregates or pockets still use them.",
                ),
            )

    # Live sources for this model. A ghost source's children (model_tables,
    # calendar_tables, source_statistics) were already truncated and are
    # reinserted from the snapshot below, so a source absent from the snapshot
    # has no live dependant and deletes cleanly (ModelTable is CASCADE anyway).
    live_source_ids = {
        r[0] for r in (
            await db.execute(
                select(DataSource.id).where(DataSource.model_id == model_id)
            )
        ).all()
    }
    ghost_source_ids = live_source_ids - snapshot_source_ids
    if ghost_source_ids:
        await db.execute(
            delete(DataSource).where(DataSource.id.in_(list(ghost_source_ids)))
        )


async def _insert_tables_and_columns(
    model_id: UUID, snap: dict[str, Any], db: AsyncSession
) -> None:
    # Bug-9980: project/model exports contain the governed profiler rows in
    # ``source_statistics`` as well as the denormalised estimates on tables and
    # columns. Older bundles (including the canonical demo bundle) have the
    # profiler rows populated but the denormalised fields unset. Rehydrating
    # those fields verbatim discards information already present in the same
    # snapshot, so every consumer reports cardinality as unknown after import.
    # Fill only missing estimates: an explicit table/column estimate remains
    # authoritative, while older exports recover their existing profiler data
    # without querying the source during import.
    table_estimates: dict[str, int] = {}
    column_estimates: dict[str, int] = {}
    for stats in snap.get("source_statistics", []) or []:
        table_id = stats.get("model_table_id")
        row_count = stats.get("row_count")
        if (
            table_id is not None
            and not stats.get("last_error")
            and isinstance(row_count, int)
            and not isinstance(row_count, bool)
        ):
            table_estimates[str(table_id)] = row_count
        for column_stats in stats.get("columns", []) or []:
            column_id = column_stats.get("model_column_id")
            distinct_count = column_stats.get("distinct_count")
            if (
                column_id is not None
                and not column_stats.get("last_error")
                and column_stats.get("sample_covers_table") is not False
                and isinstance(distinct_count, int)
                and not isinstance(distinct_count, bool)
            ):
                column_estimates[str(column_id)] = distinct_count

    table_rows = [row for row in snap.get("tables", []) if isinstance(row, dict)]
    _validate_alias_snapshot(snap)
    table_by_id = {
        _coerce_uuid(row.get("id")): row
        for row in table_rows
        if _coerce_uuid(row.get("id")) is not None
    }
    columns_by_table: dict[UUID, list[dict[str, Any]]] = {}
    for column in snap.get("columns", []) or []:
        if not isinstance(column, dict):
            continue
        table_id = _coerce_uuid(column.get("model_table_id"))
        if table_id is not None:
            columns_by_table.setdefault(table_id, []).append(column)

    # PostgreSQL checks the self-FK on insert. Canonical rows therefore precede
    # explicit aliases deterministically; both partitions retain snapshot id
    # order for reproducible imports.
    ordered_table_rows = sorted(
        table_rows,
        key=lambda row: (
            _coerce_uuid(row.get("alias_of_table_id")) is not None,
            str(row.get("id") or ""),
        ),
    )
    for t in ordered_table_rows:
        row = _strip_pk_and_uuids(t)
        row["model_id"] = model_id
        if row.get("row_count_estimate") is None:
            estimate = table_estimates.get(str(t.get("id")))
            if estimate is not None:
                row["row_count_estimate"] = estimate
        await db.execute(_typed_values(insert(ModelTable), row))
    canonical_columns = {
        (table_id, column["column_name"]): column["id"]
        for table_id, columns in columns_by_table.items()
        for column in columns
    }
    # Restore canonical columns before their aliases: the direct identity is
    # also a cascading self-FK. Older snapshots omit it, but their validated
    # table identity and exact column set determine the same qualified link.
    ordered_columns = sorted(
        snap.get("columns", []),
        key=lambda column: (
            column.get("alias_of_column_id") is not None
            or table_by_id.get(_coerce_uuid(column.get("model_table_id")), {}).get("alias_of_table_id") is not None,
            str(column.get("id") or ""),
        ),
    )
    for c in ordered_columns:
        row = _strip_pk_and_uuids(c)
        parent_id = _coerce_uuid(
            table_by_id.get(_coerce_uuid(c.get("model_table_id")), {}).get("alias_of_table_id")
        )
        if parent_id is not None:
            row["alias_of_column_id"] = _coerce_uuid(canonical_columns[(parent_id, c["column_name"])])
        if row.get("cardinality_estimate") is None:
            estimate = column_estimates.get(str(c.get("id")))
            if estimate is not None:
                row["cardinality_estimate"] = estimate
        await db.execute(_typed_values(insert(ModelColumn), row))


async def _insert_fact_groups(
    model_id: UUID, snap: dict[str, Any], db: AsyncSession
) -> None:
    """Restore explicit fact-group declarations after model tables exist.

    Groups carry only their existing table membership. Publication-level
    completeness is checked by ``fact_anchor_violation`` before this inserter
    runs; draft authoring is allowed to remain incomplete.
    """
    groups = snap.get("fact_groups") or []
    if not groups:
        return
    table_ids = {
        _coerce_uuid(row.get("id"))
        for row in snap.get("tables") or []
        if row.get("id")
    }
    seen_binding_ids: set[UUID] = set()
    for group in groups:
        group_id = _coerce_uuid(group.get("id"))
        if group_id is None:
            raise SnapshotSchemaError(
                "fact_groups require stable id values"
            )
        row = _strip_pk_and_uuids(
            {key: value for key, value in group.items()
             if key not in {"table_bindings"}}
        )
        row["model_id"] = model_id
        await db.execute(_typed_values(insert(FactGroup), row))
        bindings = group.get("table_bindings") or []
        bound_table_ids: set[UUID] = set()
        for binding in bindings:
            if not isinstance(binding, dict):
                raise SnapshotSchemaError(
                    f"fact group {group_id} table binding must be an object"
                )
            bound_id = _coerce_uuid(binding.get("model_table_id"))
            if bound_id is None or bound_id not in table_ids:
                raise SnapshotSchemaError(
                    f"fact group {group_id} has a table binding outside the snapshot"
                )
            if bound_id in bound_table_ids:
                raise SnapshotSchemaError(
                    f"fact group {group_id} repeats model_table_id {bound_id}"
                )
            bound_table_ids.add(bound_id)
            declared_group_id = _coerce_uuid(binding.get("fact_group_id"))
            if declared_group_id is not None and declared_group_id != group_id:
                raise SnapshotSchemaError(
                    f"fact group {group_id} has a binding with the wrong group id"
                )
            binding_row = {
                "id": _coerce_uuid(binding.get("id")),
                "fact_group_id": group_id,
                "model_table_id": bound_id,
            }
            if binding_row["id"] is None:
                raise SnapshotSchemaError(
                    f"fact group {group_id} table bindings require stable id values"
                )
            if binding_row["id"] in seen_binding_ids:
                raise SnapshotSchemaError(
                    "fact group table bindings require unique stable id values"
                )
            seen_binding_ids.add(binding_row["id"])
            await db.execute(_typed_values(insert(FactGroupTableBinding), binding_row))


async def _insert_conformed_dimension_bindings(
    model_id: UUID, snap: dict[str, Any], db: AsyncSession
) -> None:
    """Restore project identities and explicit model participation bindings.

    A model snapshot carries a pinned copy of each project identity used by
    this model.  The live project row is reused when it already exists (draft
    identity metadata must not be overwritten by a version restore); an
    imported identity that is absent is created from the pinned declaration.
    Binding references are checked against this model's snapshot rows before
    insertion. This keeps a malformed or cross-model bundle from turning a
    display-name match into a semantic join declaration.
    """
    from shared.db.conformed_dimension_keys import peer_conformed_key_kinds
    from shared.semantic.conformed_binding import conformed_key_kind

    declarations = snap.get("conformed_dimensions") or []
    if not declarations:
        return

    model_project = (
        await db.execute(select(Model.project_id).where(Model.id == model_id))
    ).scalar_one_or_none()
    if model_project is None:
        raise SnapshotSchemaError(f"model {model_id} not found while restoring conformed dimensions")

    seen_identity_ids: set[UUID] = set()
    seen_binding_ids: set[UUID] = set()
    group_ids = {
        _coerce_uuid(group.get("id"))
        for group in snap.get("fact_groups") or []
        if isinstance(group, dict) and group.get("id")
    }
    dimension_ids = {
        _coerce_uuid(dimension.get("id"))
        for dimension in snap.get("dimensions") or []
        if isinstance(dimension, dict) and dimension.get("id")
    }
    column_types = {
        _coerce_uuid(col.get("id")): col.get("data_type")
        for col in snap.get("columns") or [] if isinstance(col, dict)
    }
    incoming_key_kinds = {
        _coerce_uuid(dim.get("id")): conformed_key_kind(
            column_types.get(_coerce_uuid(dim.get("source_column_id")))
        )
        for dim in snap.get("dimensions") or [] if isinstance(dim, dict)
    }
    identities_to_add: list[ConformedDimension] = []
    for declaration in declarations:
        if not isinstance(declaration, dict):
            raise SnapshotSchemaError("conformed_dimensions entries must be objects")
        identity_id = _coerce_uuid(declaration.get("id"))
        if identity_id is None or identity_id in seen_identity_ids:
            raise SnapshotSchemaError(
                "conformed_dimensions require unique stable id values"
        )
        seen_identity_ids.add(identity_id)
        name = declaration.get("name")
        if not isinstance(name, str) or not name.strip():
            raise SnapshotSchemaError(
                f"conformed dimension {identity_id} has invalid identity metadata"
            )

        # Match the authoring lock on this declaration. An import can restore
        # several declarations, so refuse contention instead of waiting while
        # holding another declaration's lock.
        try:
            existing = (
                await db.execute(
                    select(ConformedDimension).where(
                        ConformedDimension.id == identity_id,
                        ConformedDimension.project_id == model_project,
                    ).with_for_update(nowait=True)
                )
            ).scalar_one_or_none()
        except DBAPIError as exc:
            # PostgreSQL lock_not_available. Other database errors keep their cause.
            if getattr(exc.orig, "sqlstate", None) != "55P03":
                raise
            raise SnapshotSchemaError(
                f"Shared dimension {name!r} is being edited. Retry the import or restore."
            ) from exc
        if existing is None:
            # The scoped lookup intentionally hides rows in another project.
            # Probe only the identity key so a same-tenant collision fails
            # closed with a generic schema error instead of surfacing a raw
            # primary-key violation or disclosing the foreign project.
            foreign_identity = (
                await db.execute(
                    select(ConformedDimension.id).where(
                        ConformedDimension.id == identity_id
                    )
                )
            ).scalar_one_or_none()
            if foreign_identity is not None:
                raise SnapshotSchemaError(
                    "conformed dimension identity is unavailable in the destination project"
                )
            # Bug-13238: the owner is kept when that model is in this project
            # (the copy itself, or the source of a linked dimension); otherwise
            # the identity is ownerless.
            owner_model_id = _coerce_uuid(declaration.get("owner_model_id"))
            if owner_model_id is not None and owner_model_id != model_id:
                owner_model_id = (
                    await db.execute(
                        select(Model.id).where(
                            Model.id == owner_model_id, Model.project_id == model_project,
                        )
                    )
                ).scalar_one_or_none()
            # Bug-10481: a different identity of the same owner already holds
            # this name; fail with a schema error instead of a raw unique violation.
            same_name = (
                await db.execute(
                    select(ConformedDimension.id).where(
                        ConformedDimension.project_id == model_project,
                        ConformedDimension.name == name,
                        ConformedDimension.owner_model_id == owner_model_id
                        if owner_model_id is not None
                        else ConformedDimension.owner_model_id.is_(None),
                    )
                )
            ).scalar_one_or_none()
            if same_name is not None:
                raise SnapshotSchemaError(
                    f"conformed dimension name {name!r} is already used by another "
                    "shared dimension of the same owner in the destination project"
                )
            identity = ConformedDimension(
                id=identity_id,
                project_id=model_project,
                owner_model_id=owner_model_id,
                name=name,
                display_name=declaration.get("display_name"),
            )
            db.add(identity)
            identities_to_add.append(identity)

        bindings = declaration.get("bindings") or []
        if not isinstance(bindings, list):
            raise SnapshotSchemaError(
                f"conformed dimension {identity_id} bindings must be a list"
            )
        if existing is not None and bindings:
            peers = await peer_conformed_key_kinds(
                db, project_id=model_project, identity_id=identity_id, replaced_model_id=model_id,
            )
            if peers:
                kinds = peers | {
                    incoming_key_kinds.get(_coerce_uuid(binding.get("dimension_id")))
                    for binding in bindings if isinstance(binding, dict)
                }
                if len(kinds) != 1 or None in kinds:
                    raise SnapshotSchemaError(f"Shared dimension {name!r} has incompatible key types.")
        for binding in bindings:
            if not isinstance(binding, dict):
                raise SnapshotSchemaError(
                    f"conformed dimension {identity_id} binding must be an object"
                )
            binding_id = _coerce_uuid(binding.get("id"))
            bound_model_id = _coerce_uuid(binding.get("model_id"))
            group_id = _coerce_uuid(binding.get("fact_group_id"))
            dimension_id = _coerce_uuid(binding.get("dimension_id"))
            if (
                binding_id is None
                or binding_id in seen_binding_ids
                or bound_model_id != model_id
                or group_id not in group_ids
                or dimension_id not in dimension_ids
            ):
                raise SnapshotSchemaError(
                    f"conformed dimension {identity_id} binding references an "
                    "unknown or foreign model object"
                )
            seen_binding_ids.add(binding_id)
            if _coerce_uuid(binding.get("conformed_dimension_id")) != identity_id:
                raise SnapshotSchemaError(
                    f"conformed dimension {identity_id} binding has a mismatched identity reference"
                )
            db.add(
                FactGroupDimensionBinding(
                    id=binding_id,
                    model_id=model_id,
                    fact_group_id=group_id,
                    dimension_id=dimension_id,
                    conformed_dimension_id=identity_id,
                )
            )

    # Flush identities before bindings so PostgreSQL enforces the project FK
    # against rows created from this same snapshot in a deterministic order.
    if identities_to_add:
        await db.flush()


async def _insert_udas(
    model_id: UUID, snap: dict[str, Any], db: AsyncSession
) -> None:
    for u in snap.get("user_defined_attributes", []):
        row = _strip_pk_and_uuids(u)
        row["model_id"] = model_id
        await db.execute(_typed_values(insert(UserDefinedAttribute), row))
    for r in snap.get("uda_column_refs", []):
        row = _strip_pk_and_uuids(r)
        await db.execute(_typed_values(insert(UserDefinedAttributeColumnRef), row))


async def _insert_joins(
    model_id: UUID, snap: dict[str, Any], db: AsyncSession
) -> None:
    for j in snap.get("joins") or []:
        row = _strip_pk_and_uuids(j)
        row["model_id"] = model_id
        await db.execute(_typed_values(insert(Join), row))
async def _insert_hierarchies(
    model_id: UUID, snap: dict[str, Any], db: AsyncSession
) -> None:
    """Insert the hierarchy graph already checked by snapshot preflight."""
    _HIER_NESTED = {"levels"}
    _LEVEL_NESTED = {"attributes"}

    for h in snap.get("hierarchies") or []:
        levels = h.get("levels", [])
        h_flat = {k: v for k, v in h.items() if k not in _HIER_NESTED}
        row = _strip_pk_and_uuids(h_flat)
        row["model_id"] = model_id
        await db.execute(_typed_values(insert(HierarchyDefinition), row))
        for lvl in levels:
            attrs = lvl.get("attributes", [])
            l_flat = {k: v for k, v in lvl.items() if k not in _LEVEL_NESTED}
            l_row = _strip_pk_and_uuids(l_flat)
            await db.execute(_typed_values(insert(HierarchyLevel), l_row))
            for a in attrs:
                a_row = _strip_pk_and_uuids(a)
                await db.execute(_typed_values(insert(HierarchyLevelAttribute), a_row))


#: Dimension fields an older snapshot may still carry after their columns were
#: dropped (Bug-10630 flat display column; Bug-10631 "detail of" provenance).
#: They are ignored on rehydrate so an old export still imports and deploys.
_RETIRED_DIMENSION_FIELDS: tuple[str, ...] = (
    "display_column_id",
    "detail_of_relationship_id",
    "detail_of_dimension_id",
)


def _report_restore_warning(
    warnings: list[ImportWarningResponse] | None, warning: ImportWarningResponse,
) -> None:
    logger.warning("%s", warning.detail)
    if warnings is not None:
        extend_known_import_warnings(warnings, (warning,))


def _warn_retired_snapshot_content(
    snap: dict[str, Any], warnings: list[ImportWarningResponse] | None,
) -> None:
    """Older definitions remain readable and callers can see what was retired."""
    relationships = snap.get("attribute_relationships") or []
    if relationships:
        _report_restore_warning(
            warnings,
            make_import_warning(
                code="snapshot_restore.attribute_relationships_retired",
                params={"count": len(relationships)},
                detail=f"Ignored {len(relationships)} retired attribute relationships. Their dimensions were kept.",
            ),
        )
    carrying = sorted({
        field
        for dimension in snap.get("dimensions") or []
        for field in _RETIRED_DIMENSION_FIELDS
        if dimension.get(field) is not None
    })
    if carrying:
        _report_restore_warning(
            warnings,
            make_import_warning(
                code="snapshot_restore.dimension_fields_retired",
                params={"fields": carrying},
                detail=f"Ignored retired dimension fields: {', '.join(carrying)}.",
            ),
        )
    retired_source_calendars = [
        str(source.get("display_name") or source.get("id"))
        for source in snap.get("data_sources") or [] if source.get("calendar_table_id") is not None
    ]
    if retired_source_calendars:
        _report_restore_warning(
            warnings,
            make_import_warning(
                code="snapshot_restore.source_calendars_retired",
                params={"sources": retired_source_calendars},
                detail=f"Ignored retired source calendar bindings for {', '.join(retired_source_calendars)}.",
            ),
        )


def _in_snapshot_order(position: int) -> Any:
    """``created_at`` for the row at *position* of a snapshot list.

    The serialiser lists dimensions and measures by ``(created_at, id)``, and a
    ``SELECT *`` Named Query exposes its columns in that order. Rows rehydrated
    in one transaction would all share ``now()``, leaving the order to the ids,
    which an import regenerates at random. One microsecond per position keeps
    the snapshot's order (Bug-11612)."""
    return func.now() + timedelta(microseconds=position)


async def _insert_dimensions(
    model_id: UUID, snap: dict[str, Any], db: AsyncSession
) -> None:
    for position, d in enumerate(snap.get("dimensions", [])):
        row = _strip_pk_and_uuids(d)
        row["model_id"] = model_id
        for retired in _RETIRED_DIMENSION_FIELDS:
            row.pop(retired, None)
        # Snapshot-only catalogue projection (Bug-7959/Bug-8502), not a live
        # Dimension column. Glossary rows are restored separately and the next
        # deployment snapshot recomputes this pinned effective value.
        row.pop("effective_description", None)
        # Validate snapshot scalars before adding the internal SQL expression.
        await db.execute(
            _typed_values(insert(Dimension), row).values(created_at=_in_snapshot_order(position))
        )


def _canonicalise_measure_type(row: dict[str, Any]) -> None:
    """Store only a declared ``measure_type``; refuse what cannot be classified.

    The one rule is ``shared.schemas.measure_kinds.canonical_measure_type``.
    Every import (project or model bundle, YAML, dbt, Cube, AtScale, catalogue
    import, reseed) and every revert writes measures through here.
    """
    try:
        row["measure_type"] = canonical_measure_type(row, accept_backing_token=True)
    except UndeclaredMeasureTypeError as exc:
        raise SnapshotSchemaError(str(exc)) from exc


def _align_time_variants(
    rows: Any, label: str, *, refuse_disallowed_kind: bool = True,
    restore_warnings: list[ImportWarningResponse] | None = None,
) -> None:
    """Give every time variant its base measure's source reference and date.

    The one rule is ``shared.semantic.variant_date.align_variant_rows``. Every
    import (project or model bundle, YAML, dbt, Cube, AtScale, catalogue
    import, reseed) and every revert passes
    through here. A variant-level date that conflicts with its base's default
    date is refused; one whose base has no default date is dropped with a
    warning and then listed by model health.

    ``refuse_disallowed_kind``: True for a definition that comes in new (an
    import's live rows); False for a restored version, whose refused time comparison
    is accepted and reported by model health instead.
    """
    try:
        _changed, messages = align_variant_rows(
            rows, refuse_date_conflict=True,
            refuse_disallowed_kind=refuse_disallowed_kind,
        )
    except VariantRowError as exc:
        raise SnapshotSchemaError(f"{label}: {exc}") from exc
    for message in messages:
        _report_restore_warning(
            restore_warnings,
            make_import_warning(
                code="snapshot_restore.time_variant_warning",
                params={"family": label, "reason": message},
                detail=f"{label}: {message}",
            ),
        )


async def _insert_measures(
    model_id: UUID, snap: dict[str, Any], db: AsyncSession,
    *, refuse_disallowed_kind: bool = True,
    restore_warnings: list[ImportWarningResponse] | None = None,
) -> None:
    """Insert measures with variants AFTER their base measures.

    ``measures.variant_of_measure_id`` is a self-FK; raw snapshot order
    can place a variant before its base. We topologically order by
    inserting bases first, then iteratively any rows whose parent is
    already inserted, until none remain.
    """
    pending = list(snap.get("measures", []))
    _align_time_variants(
        pending, "model", refuse_disallowed_kind=refuse_disallowed_kind,
        restore_warnings=restore_warnings,
    )
    # Insertion runs bases first; created_at keeps the snapshot's list order.
    position_by_id = {str(m.get("id")): i for i, m in enumerate(pending)}
    inserted_ids: set[str] = set()

    def _ready(row: dict[str, Any]) -> bool:
        parent = row.get("variant_of_measure_id")
        if not parent:
            return True
        return str(parent) in inserted_ids

    while pending:
        next_round = [m for m in pending if _ready(m)]
        if not next_round:
            unresolved = [m.get("id") for m in pending]
            raise SnapshotSchemaError(
                f"measure variant_of_measure_id chain unresolvable: {unresolved}"
            )
        for m in next_round:
            row = _strip_pk_and_uuids(m)
            row["model_id"] = model_id
            # Snapshot-only catalogue projection; see _insert_dimensions.
            row.pop("effective_description", None)
            _canonicalise_measure_type(row)
            _validate_measure_enums(row)
            _coerce_measure_additivity(row)
            await db.execute(
                _typed_values(insert(Measure), row).values(
                    created_at=_in_snapshot_order(position_by_id[str(m.get("id"))]),
                )
            )
            inserted_ids.add(str(m["id"]))
        pending = [m for m in pending if str(m.get("id")) not in inserted_ids]


async def _upsert_definition_rows(
    model: Any,
    rows: list[dict[str, Any]],
    model_id: UUID,
    db: AsyncSession,
    *,
    self_fk_definition_cols: tuple[str, ...] = (),
    self_fk_governance_cols: tuple[str, ...] = (),
    governance_cols: tuple[str, ...] = (),
    clamp_kind: str | None = None,
    restore_governance: bool = True,
    insert_certification: dict[str, str] | None = None,
    insert_excluded_cols: tuple[str, ...] = (),
) -> None:
    """In-place UPSERT of a definition parent (NamedSet / KPI) — Bug-7982 Codex
    re-gate residual 3.

    The parent is NEVER truncate-deleted, so its ``ondelete=CASCADE`` children
    (version history, usage telemetry, KPI snapshot history + the KPILatest
    ``$KPIs`` cache) are never cascaded away and then reinserted — which closes the
    lost-update race where a concurrent, lock-less child writer (evaluate-batch,
    scheduler sweep, usage report) commits a value between the old capture and the
    reinsert. Instead:

    - live parents ABSENT from the snapshot are DELETEd (their children correctly
      cascade — the parent is gone);
    - a snapshot parent that exists live is UPDATEd in place (on a revert only its
      DEFINITION columns, so live GOVERNANCE is preserved by omission);
    - a snapshot parent with no live row is INSERTed, leaving any excluded
      insert columns to their defaults.

    Self-FKs are wired in a SECOND pass so valid cyclic/self graphs survive
    (the Codex-verified two-pass logic). A DEFINITION self-FK (``parent_kpi_id``)
    is always restored from the snapshot; a GOVERNANCE self-FK (``replacement_id``)
    is restored only on import or for a newly-inserted row — a revert leaves a
    surviving row's live replacement pointer untouched.
    """
    live_ids = {
        r[0] for r in (
            await db.execute(select(model.id).where(model.model_id == model_id))
        ).all()
    }
    all_self_fks = (*self_fk_definition_cols, *self_fk_governance_cols)
    supplied_ids = {_coerce_uuid(row.get("id")) for row in rows}
    for row in rows:
        row_id = _coerce_uuid(row.get("id"))
        if clamp_kind is not None:
            _clamp_certification_status(row, object_kind=clamp_kind, object_id=row_id)
        checked_fks = self_fk_definition_cols + (
            self_fk_governance_cols if restore_governance or row_id not in live_ids else ()
        )
        for field in checked_fks:
            reference = _coerce_uuid(row.get(field))
            if reference is not None and reference not in supplied_ids:
                raise SnapshotSchemaError(
                    f"{model.__tablename__}[{row_id}].{field}: reference {reference} absent from snapshot"
                )

    def _strip_row(r: dict[str, Any]) -> dict[str, Any]:
        row = _strip_pk_and_uuids(r)
        row["model_id"] = model_id
        if clamp_kind is not None:
            _clamp_certification_status(row, object_kind=clamp_kind, object_id=r.get("id"))
        for c in all_self_fks:
            row.pop(c, None)
        return row

    async def _insert_row(r: dict[str, Any], row_id: UUID | None) -> None:
        row = _strip_row(r)
        for col in insert_excluded_cols:
            row.pop(col, None)
        if row_id is not None and insert_certification is not None:
            row["certification_status"] = insert_certification[str(row_id)]
        await db.execute(_typed_values(insert(model), row))

    snap_by_id: dict[UUID, dict[str, Any]] = {}
    for r in rows:
        rid = _coerce_uuid(r.get("id"))
        if rid is None:
            # An id-less snapshot row cannot be matched; insert it fresh.
            await _insert_row(r, rid)
            continue
        snap_by_id[rid] = r
    valid_ids = set(snap_by_id)

    absent = live_ids - valid_ids
    if absent:
        await db.execute(delete(model).where(model.id.in_(absent)))

    # Columns to write on an UPDATE. opus5 R3 finding 1: build the UPDATE from the
    # FULL definition column set — not only the keys the snapshot row carries — so a column
    # that is NULL in the reverted-to snapshot is set back to NULL. (Under the old
    # delete+reinsert the row was recreated, so a v2-added field naturally
    # vanished on revert; the in-place UPDATE must clear it explicitly or the
    # reverted KPI/named set keeps the newer field — a wrong number / stale
    # governed value on $KPIs.)
    # Server-managed timestamps are excluded from snapshots and must never be
    # forced to NULL by the full-column UPDATE.
    _SERVER_MANAGED = {"created_at", "updated_at"}
    _model_cols = {c.name for c in model.__table__.columns}
    _update_cols = [
        c for c in _model_cols
        if c not in ("id", "model_id")
        and c not in _SERVER_MANAGED
        and c not in all_self_fks  # self-FKs are wired in pass 2
        and not (not restore_governance and c in governance_cols)  # preserve live gov
    ]

    _cols_by_name = {c.name: c for c in model.__table__.columns}

    # Pass 1: update existing / insert new (self-FKs detached).
    for rid, r in snap_by_id.items():
        if rid in live_ids:
            row = _strip_row(r)
            # Build the UPDATE across every definition column so a value that is
            # NULL in the reverted-to snapshot is restored to NULL (finding 1).
            # A column PRESENT in the row is written, NULL included; a column
            # ABSENT is set NULL only if it is nullable — a NOT-NULL column absent
            # from the snapshot is left as-is (a complete serialiser snapshot
            # always carries it; skipping avoids a spurious NOT-NULL violation on
            # a partial/hand-built snapshot).
            values: dict[str, Any] = {}
            for col in _update_cols:
                if col in row:
                    values[col] = row[col]
                elif _cols_by_name[col].nullable:
                    values[col] = None
            if values:
                await db.execute(_typed_values(update(model).where(model.id == rid), values))
        else:
            await _insert_row(r, rid)

    # Pass 2: wire self-FKs (cyclic-safe).
    for rid, r in snap_by_id.items():
        was_new = rid not in live_ids
        values: dict[str, Any] = {}

        def _resolve(col: str) -> Any:
            ref = _coerce_uuid(r.get(col))
            if ref is not None and ref not in valid_ids:
                raise SnapshotSchemaError(
                    f"{model.__tablename__}[{rid}].{col}: reference {ref} absent from snapshot"
                )
            return ref

        for col in self_fk_definition_cols:
            ref = _resolve(col)
            # A surviving row must have its DEFINITION self-FK restored even to
            # NULL (a revert can drop a parent link). A freshly-inserted row was
            # already created with the column detached (NULL), so only wire a
            # real link — skip a redundant None UPDATE.
            if ref is not None or rid in live_ids:
                values[col] = ref
        if restore_governance or was_new:
            for col in self_fk_governance_cols:
                ref = _resolve(col)
                # Governance self-FK: only wire a real link. A None was already
                # left NULL by the insert; a surviving revert row keeps its live
                # value (this branch is skipped on a revert of an existing row).
                if ref is not None:
                    values[col] = ref
        if values:
            await db.execute(update(model).where(model.id == rid).values(**values))


def _validate_imported_named_sets(rows: list[dict[str, Any]]) -> None:
    held: dict[str, str] = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        name = row.get("name")
        if isinstance(name, str):
            key = reference_key(name)
            if key in held:
                raise SnapshotSchemaError(
                    f"Named sets {held[key]!r} and {name!r} have the same name. Letter case and a "
                    f"leading @ do not make a name different. Rename one of them and export again."
                )
            held[key] = name
        definition = row.get("builder_definition")
        list_type = row.get("list_type")
        missing = missing_definition_error(row.get("name"), list_type, definition)
        if missing:
            raise SnapshotSchemaError(missing)
        if definition and list_type != "sql_fixed":
            try:
                validate_stored_expression(definition, row.get("expression"))
            except (CompilationError, AttributeError, TypeError) as exc:
                raise SnapshotSchemaError(
                    f"Named set {row.get('name')!r}: {exc}",
                ) from exc


async def _insert_named_sets(
    model_id: UUID, snap: dict[str, Any], db: AsyncSession,
    restore_governance: bool = True,
    mode: "RehydrationMode" = RehydrationMode.IMPORT,
) -> None:
    rows = list(snap.get("named_sets", []) or [])
    # A reverted version retains the original definition row and records its
    # effective certification separately. Only a missing row needs that baseline.
    certification = named_set_revert_certification(snap) if mode == RehydrationMode.RESTORE else None
    # An import is a save: a list of a structured kind without its definition
    # is refused with the same rule and message as the list API. An in-place
    # RESTORE puts back a version this model already stored, which the user
    # cannot edit: it succeeds, and such a list is reported in Model Health
    # (below) with its name and how to repair it.
    if mode == RehydrationMode.IMPORT:
        _validate_imported_named_sets(rows)
    await _upsert_definition_rows(
        NamedSet, rows, model_id, db,
        self_fk_governance_cols=("replacement_id",),
        governance_cols=_NAMED_SET_GOVERNANCE_FIELDS,
        clamp_kind="named_set", restore_governance=restore_governance,
        insert_certification=certification,
    )
    if mode == RehydrationMode.RESTORE:
        for row in rows:
            list_id = _coerce_uuid(row.get("id")) if isinstance(row, dict) else None
            if list_id is None:
                continue
            await reconcile_named_list_definition_alert(
                db, model_id=model_id, named_set_id=list_id,
                name=row.get("name"), list_type=row.get("list_type"),
                builder_definition=row.get("builder_definition"),
            )


async def _insert_kpis(
    model_id: UUID, snap: dict[str, Any], db: AsyncSession,
    restore_governance: bool = True,
    *,
    restore_missing_publication: bool = True,
) -> None:
    # Preflight checks snapshot-local references. In-place upsert preserves
    # the KPI identity and its history, usage and evaluations.
    kpi_rows: list[dict[str, Any]] = []
    for k in snap.get("kpis") or []:
        if k.get("target_value") is not None:
            k = {**k, "target_value": Decimal(str(k["target_value"]))}
        kpi_rows.append(k)
    await _upsert_definition_rows(
        KPI, kpi_rows, model_id, db,
        self_fk_definition_cols=("parent_kpi_id",),
        self_fk_governance_cols=("replacement_id",),
        governance_cols=_KPI_GOVERNANCE_FIELDS,
        clamp_kind="kpi", restore_governance=restore_governance,
        insert_excluded_cols=() if restore_missing_publication else KPI_PUBLICATION_FIELDS,
    )


def _reseed_physical_table_name(
    name: Any, prefix: str, new_seed: str | None
) -> Any:
    """Rebind the seed segment of a ``<prefix>_<seed>_<suffix>`` physical
    table name to ``new_seed`` (F-013-05).

    On import the destination model gets a fresh seed, but snapshot aggregate
    / pocket rows still carry the SOURCE model's seed embedded in their
    physical name. Routing/refresh keys off ``physical_table_name``, so an
    un-rebound clone would read and rewrite the source model's physical
    tables. We replace only the middle (seed) segment and keep the trailing
    suffix so the name stays unique within the destination model. Seeds are
    hex tokens or UUIDs (neither contains ``_``), so splitting on ``_`` is
    safe.

    Bug-7298: names that don't match the expected 3-part shape (e.g.
    optimizer-created bare hex names from ``secrets.token_hex(6)``) MUST NOT
    pass through unchanged — an unmodified name still points at the SOURCE
    model's live aggregate table, so a post-import rebuild would DROP and
    CTAS the source's table (DATA-LOSS).  Such names are now replaced with a
    freshly generated ``<prefix>_<new_seed>_<short_suffix>`` name so they are
    scoped to the destination model and will never collide with the source.
    """
    if not new_seed or not isinstance(name, str):
        return name
    parts = name.split("_")
    if len(parts) == 3 and parts[0] == prefix:
        # Standard 3-part shape — rebind the seed.
        return new_artifact_table_name(prefix, new_seed, parts[2])
    # Non-standard shape (bare hex, single-part, 4+-part, wrong prefix):
    # generate a destination-namespaced name to prevent source collision.
    return new_artifact_table_name(prefix, new_seed)


_SOURCE_UPDATE_RUNTIME_FIELDS = {
    "built_from_source_tables", "built_from_source_connection_id", "source_update_epoch",
    "source_invalidated_at", "source_update_retry_at", "source_update_build", "source_update_was_servable",
    "source_update_previous_manifest",
}


async def _insert_aggregates(
    model_id: UUID, snap: dict[str, Any], db: AsyncSession,
    force_pending: bool = False,
    reseed: str | None = None,
    reset_incremental_authority: bool = False,
) -> list[tuple[UUID, str]]:
    """Insert aggregate definitions from a snapshot.

    Returns the list of ``(aggregate_id, prior_status)`` for aggregates that
    were FORCED from a healthy status (active/disabled) to ``pending`` by
    ``force_pending`` — i.e. the ones that "disappear" from the active set on
    import (F-013-05) and must be rebuilt. The caller uses this to emit a
    lifecycle event + alert so the transition is observable, not silent.
    """
    _AGG_NESTED = {"columns", "refresh_policy", "quantile_coverage"} | _SOURCE_UPDATE_RUNTIME_FIELDS
    forced_pending: list[tuple[UUID, str]] = []
    # Bug-8768 (Adjustment 4): count imported policies whose append-only
    # declaration we reset to false so one explanatory alert can be raised.
    _append_only_reset_count = 0
    # Validate every nested policy before the first aggregate statement is
    # emitted, so a malformed authority cannot leave partial import writes in
    # the caller's transaction even when a bundle contains multiple aggregates.
    for aggregate in snap.get("aggregates", []):
        policy = aggregate.get("refresh_policy")
        if policy:
            _validate_imported_append_only_policy(policy)

    for a in snap.get("aggregates", []):
        cols = a.get("columns", [])
        policy = a.get("refresh_policy", None)
        qc_rows = a.get("quantile_coverage", [])
        a_flat = {k: v for k, v in a.items() if k not in _AGG_NESTED}
        row = _strip_pk_and_uuids(a_flat)
        row["model_id"] = model_id
        row.pop("retired_at", None)
        # Aggregates are model objects (migration 0313 dropped the column).
        # Bundles exported before it carry aggregates[].persona_id; the persona
        # only shaped the create lock and same-grain dedupe, so dropping the key
        # loses nothing.
        row.pop("persona_id", None)
        # Derived-grain (Bug-7359, §5.3, I8): a rehydrated definition has no
        # physical run, so any active-run trust pointer MUST be cleared — the
        # manifest may travel as descriptive metadata but cannot be trusted until
        # a rebuild re-earns it. Defense-in-depth (the serialiser already excludes
        # this); a hand-edited/older bundle could still carry it.
        row["active_refresh_run_id"] = None
        # F-013-02 (Bug-8250): a rehydrated aggregate has no physical build for the
        # current deployed version, so its artifact-to-version binding MUST be
        # cleared — it re-earns the binding on its first rebuild. Defense in depth
        # (the serialiser already excludes these); a hand-edited/older bundle could
        # carry them. NULL built_for fails the matcher gate closed.
        row["built_for_version_id"] = None
        row["built_for_epoch"] = None
        row.update(reuse_version_id=None, reuse_epoch=None, build_select_sql=None)
        # Bug-8481: never trust a bundle-supplied physical storage identity. The
        # imported aggregate has no built table and re-earns this binding only
        # when its first target build completes safely.
        row["built_for_storage_binding"] = None
        # Bug-8602: likewise never trust a bundle-supplied SOURCE identity. The
        # imported aggregate holds no rows read from that database and re-earns
        # this binding only when its first build completes safely.
        row["built_for_source_binding"] = None
        row["built_for_population_fingerprint"] = None
        # BA-06: a snapshot older than v13 (v7 on 1.x main) has no ``protected``
        # key. Apply the rule migration 0229 applied to existing rows and the
        # create API applies to new ones: manual aggregates are protected, others
        # are not. An explicit value (true or false) in the snapshot is preserved.
        if a.get("protected") is None:
            row["protected"] = (a.get("creation_reason") or "manual") == "manual"
        # Bug-7903 (Fable R2 #5): refresh_prior_status is LIVE refresh state the
        # rehydrator OWNS — never trust a bundle-supplied value. Strip any inbound
        # key first (defence against a tampered/hand-edited bundle), then compute
        # the EFFECTIVE settled status: a bundle exported mid-refresh by a pre-fix
        # build can carry the transient status "pending"/"invalid" while its true
        # settled status lives in the (now-stripped) refresh_prior_status; recover
        # it so an export→import chain never launders a "disabled" aggregate into
        # "fresh" (nor a mid-refresh "fresh" into a stuck pending with no prior).
        _inbound_prior = str(a.get("refresh_prior_status") or "")
        row.pop("refresh_prior_status", None)
        _raw_status = str(a.get("status") or "")
        if _raw_status in ("pending", "invalid") and _inbound_prior in ("fresh", "disabled"):
            prior_status = _inbound_prior
        else:
            prior_status = _raw_status
        if force_pending:
            # A DISABLED aggregate is NON-SERVING with or without a physical table,
            # so keep it DISABLED rather than forcing it to pending. Forcing it to
            # pending would (a) leave it stuck "pending" forever when its imported
            # policy is disabled (never swept) — a UI lie — and (b) risk an
            # export→import chain laundering it to active. When the user later
            # re-enables it, the enable path marks it stale and schedules its first
            # build. Every OTHER status is forced to pending as before (F-013-05):
            # the materialised table does not exist post-import, so the aggregate
            # must not serve until a rebuild. An ACTIVE aggregate also records a
            # durable prior snapshot so the sweep restores it to ACTIVE after the
            # rebuild.
            from shared.materialization.status import AWAITING_REVIEW, DISABLED

            if prior_status in (AWAITING_REVIEW, DISABLED):
                row["status"] = prior_status
            else:
                row["status"] = "pending"
                if prior_status == "fresh":
                    row["refresh_prior_status"] = "fresh"
                    agg_id = _coerce_uuid(row.get("id"))
                    if agg_id is not None:
                        forced_pending.append((agg_id, prior_status))
        else:
            # Not force_pending: still recover the effective settled status so a
            # mid-refresh bundle does not import as a transient "pending"/"invalid".
            row["status"] = prior_status or _raw_status
        if reseed:
            row["physical_table_name"] = _reseed_physical_table_name(
                row.get("physical_table_name"), "agg", reseed
            )
        await db.execute(_typed_values(insert(AggregateDefinition), row))
        for c in cols:
            c_row = _strip_pk_and_uuids(c)
            await db.execute(_typed_values(insert(AggregateColumn), c_row))
        if policy:
            p_row = _strip_pk_and_uuids(policy)
            # Older bundles predate the append-only declaration and periodic
            # correction cadence. Missing declarations must fail closed.
            p_row.setdefault("incremental_append_only", False)
            p_row.setdefault("full_rebuild_interval_days", None)
            # Bug-8768 (Adjustment 4): ``incremental_append_only=true`` is an
            # assertion about how one specific data SOURCE behaves — existing
            # rows never change, no late rows beyond the lookback. A bundle
            # imported or cloned into another model/tenant/environment may point
            # at data with different update and deletion behaviour, so carrying
            # the assertion across would silently authorise a windowed
            # DELETE+INSERT against an unvetted source (a wrong number until a
            # full rebuild). On import/clone (RehydrationMode.IMPORT) the
            # declaration is therefore RESET to false regardless of the bundle
            # value; the target re-enables it deliberately after confirming the
            # source is append-only. A same-model version restore/revert
            # (RehydrationMode.RESTORE) points at the SAME source and preserves it.
            #
            # B8768-R1-05: keyed on ``reset_incremental_authority`` (derived from
            # the rehydration MODE by the caller), NOT on ``force_pending``. A
            # source-authority reset must not depend on a physical-rebind flag
            # that an import caller could omit — the demo re-seed import did
            # exactly that and transferred a true declaration onto a new source.
            if reset_incremental_authority and p_row.get("incremental_append_only"):
                p_row["incremental_append_only"] = False
                _append_only_reset_count += 1
            await db.execute(_typed_values(insert(AggregateRefreshPolicy), p_row))
        # Bug-7852 / Bug-6969: rehydrate QuantileCoverage rows so the
        # consumer's proof gate can find coverage after import/restore.
        # Fail-closed-by-default: force exactness='unknown' on every
        # rehydrated row so an old/imported snapshot carrying exactness=
        # 'exact' cannot re-enable exact serving (wrong pNN risk until
        # Bug-7901 guarantees physical/coverage atomicity).
        for qc in qc_rows:
            qc_row = _strip_pk_and_uuids(qc)
            qc_row["exactness"] = "unknown"
            await db.execute(_typed_values(insert(QuantileCoverage), qc_row))
    # Bug-8768 (Adjustment 4): if any imported append-only declaration was reset,
    # tell the operator so the disabling is visible, not silent. The scheduler
    # will full-rebuild these aggregates until the declaration is re-enabled from
    # the aggregate's refresh policy against the confirmed target source.
    if _append_only_reset_count:
        _now = datetime.now(timezone.utc)
        db.add(
            ModelAlert(
                model_id=model_id,
                severity="info",
                category="aggregate_lifecycle",
                title=(
                    f"Incremental (append-only) refresh disabled on "
                    f"{_append_only_reset_count} aggregate(s) after import"
                ),
                detail=(
                    f"{_append_only_reset_count} imported aggregate(s) declared "
                    "their source append-only for 'Only new rows' incremental "
                    "refresh. That declaration describes one specific data "
                    "source; the source this model now points at may update or "
                    "delete existing rows. Incremental refresh has been disabled "
                    "pending review — the Scheduler runs a full rebuild for these "
                    "aggregates until you re-enable 'Only new rows' from the "
                    "aggregate's refresh policy after confirming this source is "
                    "append-only."
                ),
                related_object_type="aggregate_import",
                # Fresh id per import so the partial-unique dedup index never
                # collides across repeated imports/reseeds (same rule as the
                # forced-pending import alert above).
                related_object_id=uuid.uuid4(),
                first_seen_at=_now,
                last_seen_at=_now,
            )
        )
    return forced_pending


async def _insert_ai_scheduler(
    model_id: UUID, snap: dict[str, Any], db: AsyncSession,
    llm_id_remap: dict[str, str] | None = None,
) -> None:
    sched = snap.get("ai_scheduler_config")
    if sched:
        row = _strip_pk_and_uuids(sched)
        row["model_id"] = model_id
        if llm_id_remap:
            for fk in ("llm_config_id", "glossary_llm_config_id"):
                if row.get(fk) is not None:
                    old_llm = str(row[fk])
                    row[fk] = UUID(llm_id_remap.get(old_llm, old_llm))
        await db.execute(_typed_values(insert(ModelAISchedulerConfig), row))


async def _insert_lineage(
    model_id: UUID, snap: dict[str, Any], db: AsyncSession
) -> None:
    for l in snap.get("lineage_mappings", []):
        row = _strip_pk_and_uuids(l)
        row["model_id"] = model_id
        await db.execute(_typed_values(insert(LineageMapping), row))


# ---------------------------------------------------------------------------
# v2 inserters (Bug-106): personas, pockets, row-security, glossary,
# aggregate lifecycle, source statistics, drill-through, calendar tables.
# Missing keys are treated as empty so v1 snapshots still rehydrate cleanly.
# ---------------------------------------------------------------------------


async def _insert_calendar_tables(
    model_id: UUID, snap: dict[str, Any], db: AsyncSession
) -> None:
    for c in snap.get("calendar_tables", []) or []:
        row = _strip_pk_and_uuids(c)
        await db.execute(_typed_values(insert(CalendarTable), row))


async def _insert_drill_through_sets(
    model_id: UUID, snap: dict[str, Any], db: AsyncSession
) -> None:
    for d in snap.get("drill_through_sets", []) or []:
        row = _strip_pk_and_uuids(d)
        await db.execute(_typed_values(insert(DrillThroughSet), row))


def _restricted_tag_ids_for_persona(
    snap: dict[str, Any], persona_id: Any,
) -> list[Any]:
    """Bug-9268: CLS tag restrictions live in a sibling snapshot array.

    ``_validate_imported_persona`` must see them the same way REST CRUD
    passes ``restricted_tag_ids``, or a tag-only empty-audience persona
    imports and the restriction never applies.
    """
    if persona_id is None or persona_id == "":
        return []
    want = str(persona_id)
    out: list[Any] = []
    for r in snap.get("persona_tag_restrictions") or []:
        if str(r.get("persona_id") or "") != want:
            continue
        tid = r.get("data_tag_id")
        if tid is not None and tid != "":
            out.append(tid)
    return out


async def _insert_personas(
    model_id: UUID, snap: dict[str, Any], db: AsyncSession
) -> None:
    from shared.security.persona_filter_keys import normalise_snapshot_persona_filter_keys

    snap = normalise_snapshot_persona_filter_keys(snap)
    parameter_types = {
        "@" + row["name"].lstrip("@").lower(): row.get("param_type", "string")
        for row in snap.get("model_parameters") or [] if row.get("name")
    }
    has_custom_persona = False
    for p in snap.get("personas", []) or []:
        row = _strip_pk_and_uuids(p)
        row["model_id"] = model_id
        # Bug-6291: validate persona slugs at the insertion chokepoint
        # so that YAML, JSON bundle, and project import paths all
        # inherit the BI-safe contract.  Hyphenated persona slugs break
        # JDBC/XMLA catalogue names (model_slug + persona_slug).
        # Always validate, including empty/missing slugs.
        validate_bi_safe_slug(
            row.get("slug") or "", label="Persona slug"
        )
        # Bug-10649: the built-in Technical persona's name and slug are
        # locked; an imported row may carry the built-in pair, never a
        # renamed built-in or another persona using either.
        _reserved = reserved_technical_identity_error(
            slug=row.get("slug"), name=row.get("name"), allow_builtin_row=True,
            includes_hidden_columns=row.get("includes_hidden_columns"),
            is_builtin_technical=row.get("is_builtin_technical"),
        )
        if _reserved:
            raise SnapshotSchemaError(
                f"Persona {row.get('name') or row.get('slug')!r}: {_reserved}"
            )
        # Older formats expressed the built-in identity with the reserved pair.
        row.setdefault("is_builtin_technical", row["slug"] == TECHNICAL_PERSONA_SLUG)
        await _validate_imported_persona(
            db, model_id, row, parameter_types=parameter_types,
            restricted_tag_ids=_restricted_tag_ids_for_persona(
                snap, p.get("id") or row.get("id"),
            ),
        )
        await db.execute(_typed_values(insert(Persona), row))
        has_custom_persona = has_custom_persona or not row["is_builtin_technical"]
    if has_custom_persona:
        await require_persona_for_model(db, model_id)


async def _validate_imported_persona(
    db: AsyncSession, model_id: UUID, row: dict[str, Any],
    *,
    restricted_tag_ids=None, parameter_types: dict[str, str] | None = None,
) -> None:
    """Bug-9266 / Bug-9268: YAML/snapshot import must run the same
    audience-narrowing and scope checks as REST create/update, including
    CLS tag restrictions. Filter-only empty everything (no allow-lists,
    no default filters, no tag restrictions) with empty audience still
    passes.
    """
    label = row.get("slug") or row.get("name") or "<unnamed persona>"
    try:
        reject_empty_audience_narrowing(
            row.get("audience_roles") or [],
            **{f"included_{kind}_ids": persona_allowed_ids(row, kind)
               for kind in ("measure", "dimension", "hierarchy")},
            default_filters=row.get("default_filters"),
            restricted_tag_ids=restricted_tag_ids or [],
        )
    except PersonaAudienceNarrowingError as exc:
        raise SnapshotSchemaError(f"Persona {label!r}: {exc}") from exc

    default_filters = row.get("default_filters")
    if default_filters is None:
        default_filters = row["default_filters"] = {}
    if not isinstance(default_filters, dict) or any(not isinstance(key, str) for key in default_filters):
        raise SnapshotSchemaError(f"Persona {label!r}: default_filters must be a mapping with text keys")
    if default_filters:
        bad_vals = [
            k for k, v in default_filters.items()
            if not k.startswith("@") and not persona_filter_value_is_valid(v)
        ]
        if bad_vals:
            raise SnapshotSchemaError(
                f"Persona {label!r}: invalid default-filter operators or "
                f"shapes for: {', '.join(str(k) for k in bad_vals)}"
            )
        from shared.schemas.domains.aggregates_security import persona_parameter_value_is_valid

        invalid_parameters = [
            key for key, value in default_filters.items() if key.startswith("@")
            and not persona_parameter_value_is_valid(value, (parameter_types or {}).get(key.lower(), ""))
        ]
        if invalid_parameters:
            raise SnapshotSchemaError(
                f"Persona {label!r}: unknown parameter or invalid override for: {', '.join(invalid_parameters)}"
            )
        dimension_ids = {str(value) for value in (await db.execute(
            select(Dimension.id).where(Dimension.model_id == model_id)
        )).scalars().all()}
        bad_keys = [k for k in default_filters if not k.startswith("@") and k not in dimension_ids]
        if bad_keys:
            raise SnapshotSchemaError(
                f"Persona {label!r}: these default-filter keys are not "
                f"dimensions on this model: {', '.join(str(k) for k in bad_keys)}"
            )

    for ids, table, kind in (
        (row.get("included_measure_ids"), Measure, "measure"),
        (row.get("included_dimension_ids"), Dimension, "dimension"),
        (row.get("included_hierarchy_ids"), HierarchyDefinition, "hierarchy"),
    ):
        wanted = [_coerce_uuid(i) for i in (ids or [])]
        wanted = [u for u in wanted if u is not None]
        if not wanted:
            continue
        found = {
            r for r in (
                await db.execute(
                    select(table.id).where(
                        table.model_id == model_id, table.id.in_(wanted)
                    )
                )
            ).scalars().all()
        }
        missing = [str(u) for u in wanted if u not in found]
        if missing:
            raise SnapshotSchemaError(
                f"Persona {label!r}: these {kind} ids do not belong to this "
                f"model: {', '.join(missing)}"
            )


async def _insert_data_tags(
    model_id: UUID, snap: dict[str, Any], db: AsyncSession
) -> None:
    """Data tags, their column assignments, and persona tag restrictions
    (F-008-09).

    Column links are filtered to columns that exist after the
    table/column re-insert; restrictions are filtered to personas present
    in the live model — this also covers the ``preserve_pockets`` branch,
    where personas are preserved in place rather than re-inserted.
    """
    tags = snap.get("data_tags", []) or []
    if not tags:
        return

    col_rows = await db.execute(
        select(ModelColumn.id)
        .join(ModelTable, ModelColumn.model_table_id == ModelTable.id)
        .where(ModelTable.model_id == model_id)
    )
    live_column_ids = {r[0] for r in col_rows.all()}

    inserted_tag_ids: set[UUID] = set()
    for t in tags:
        column_ids = [_coerce_uuid(c) for c in (t.get("column_ids") or [])]
        t_flat = {k: v for k, v in t.items() if k != "column_ids"}
        row = _strip_pk_and_uuids(t_flat)
        row["model_id"] = model_id
        await db.execute(_typed_values(insert(DataTag), row))
        tag_id = _coerce_uuid(t.get("id"))
        if tag_id is None:
            continue
        inserted_tag_ids.add(tag_id)
        for cid in column_ids:
            if cid in live_column_ids:
                await db.execute(
                    insert(data_tag_columns).values(
                        tag_id=tag_id, model_column_id=cid,
                    )
                )

    persona_rows = await db.execute(
        select(Persona.id).where(Persona.model_id == model_id)
    )
    live_persona_ids = {r[0] for r in persona_rows.all()}
    for r in snap.get("persona_tag_restrictions", []) or []:
        pid = _coerce_uuid(r.get("persona_id"))
        tid = _coerce_uuid(r.get("data_tag_id"))
        if pid in live_persona_ids and tid in inserted_tag_ids:
            await db.execute(
                insert(PersonaTagRestriction).values(
                    persona_id=pid, data_tag_id=tid,
                )
            )


def validate_pocket_import_fields(snap: dict[str, Any]) -> list[dict[str, Any]]:
    """Validate portable pocket settings through their existing write schemas.

    Called by preview and by the shared insertion boundary. Revert keeps live
    pockets in place and never passes their historical policies through here.
    """
    from pydantic import ValidationError
    from shared.schemas.domains.aggregates_security import (
        PocketDefinitionUpdate,
        PocketRefreshPolicyUpsert,
    )

    pockets = snap.get("pockets", [])
    if not isinstance(pockets, list):
        raise SnapshotSchemaError("pockets must be a list")
    validated = []
    for index, pocket in enumerate(pockets):
        if not isinstance(pocket, dict):
            raise SnapshotSchemaError(f"Pocket at position {index} must be an object")
        label = pocket.get("name") or pocket.get("physical_table_name") or index
        row = dict(pocket)
        try:
            if row.get("fact_group_id") is not None:
                group_id = PocketDefinitionUpdate.model_validate(
                    {"fact_group_id": row["fact_group_id"]}
                ).fact_group_id
                groups = snap.get("fact_groups", [])
                if not isinstance(groups, list) or sum(
                    isinstance(group, dict) and str(group.get("id")) == str(group_id)
                    for group in groups
                ) != 1:
                    raise ValueError("fact_group_id must reference one fact group in this model")
                row["fact_group_id"] = group_id
            if row.get("creation_origin", "unknown") not in {"unknown", "manual", "auto"}:
                raise ValueError("creation_origin must be unknown, manual or auto")
            if "ttl_days" in row:
                row["ttl_days"] = PocketDefinitionUpdate.model_validate(
                    {"ttl_days": row["ttl_days"]}
                ).ttl_days
            policy = row.get("refresh_policy")
            if policy is not None:
                if not isinstance(policy, dict):
                    raise ValueError("refresh_policy must be an object")
                unknown = set(policy) - set(PocketRefreshPolicy.__table__.columns.keys())
                if unknown:
                    raise ValueError(
                        "refresh_policy has unsupported fields: " + ", ".join(sorted(unknown))
                    )
                settings = PocketRefreshPolicyUpsert.model_validate(policy)
                row["refresh_policy"] = {**policy, **settings.model_dump()} if policy else None
        except (ValidationError, ValueError) as exc:
            raise SnapshotSchemaError(f"Pocket {label!r}: {exc}") from exc
        validated.append(row)
    return validated


async def _insert_pockets(
    model_id: UUID, snap: dict[str, Any], db: AsyncSession,
    force_stale: bool = False,
    reseed: str | None = None,
) -> None:
    _POCKET_NESTED = {"predicates", "refresh_policy"} | _SOURCE_UPDATE_RUNTIME_FIELDS
    for p in validate_pocket_import_fields(snap):
        preds = p.get("predicates", []) or []
        policy = p.get("refresh_policy", None)
        p_flat = {k: v for k, v in p.items() if k not in _POCKET_NESTED}
        row = _strip_pk_and_uuids(p_flat)
        row["model_id"] = model_id
        # Derived-grain (Bug-7359, §5.3, I8): clear the live active-run pointer on
        # rehydrate — a rehydrated pocket has no physical run and must re-earn
        # trust via a refresh. A travelled row_manifest is security-load-bearing
        # at serve time (Bug-8018/Bug-8393) but is UNTRUSTED without this pointer:
        # the query-router requires manifest.build_refresh_run_id ==
        # active_refresh_run_id, so clearing it here is what stops an imported
        # manifest from admitting a pocket under row security. Do not preserve it.
        row["active_refresh_run_id"] = None
        # F-013-03 (Bug-8250): a rehydrated pocket has no build for the current
        # version, so clear its artifact-to-version binding (defense in depth; the
        # serialiser excludes it). NULL built_for fails the matcher gate closed.
        row["built_for_version_id"] = None
        row["built_for_epoch"] = None
        row.update(reuse_version_id=None, reuse_epoch=None, build_select_sql=None, publication_rebuild=False)
        row["built_for_storage_binding"] = None
        # Live diagnostics belong to the installation that ran the refresh.
        # Explain a withdrawn build locally, even for older snapshots.
        row["invalidation_reason"] = (
            POCKET_DEFINITION_CHANGE_REASON
            if force_stale or reseed or row.get("status", "stale") == "stale" else None
        )
        if force_stale:
            row["status"] = "stale"
        if reseed:
            row["physical_table_name"] = _reseed_physical_table_name(
                row.get("physical_table_name"), "pocket", reseed
            )
            # The new table has never been built. Carry authored target and
            # refresh configuration, not the source table's runtime location
            # or measurements (including unknown live storage under a budget).
            row.update(
                target_schema=None, storage_bytes=None, row_count=None,
                last_refresh_at=None, proven_as_of_watermark=None, status="stale",
                row_manifest=None, built_for_storage_binding={}, failure_reason=None,
            )
        await db.execute(_typed_values(insert(PocketDefinition), row))
        for pr in preds:
            pr_row = _strip_pk_and_uuids(pr)
            await db.execute(_typed_values(insert(PocketPredicate), pr_row))
        if policy:
            pol_row = _strip_pk_and_uuids(policy)
            await db.execute(_typed_values(insert(PocketRefreshPolicy), pol_row))


async def _schedule_removed_named_query_cleanup(
    model_id: UUID,
    snapshot: dict[str, Any],
    db: AsyncSession,
    *,
    requested_by: str,
    remove_displaced_generations: bool = False,
) -> None:
    """Schedule storage cleanup before a restore removes its live owner."""
    saved = {
        str(nq["id"]): nq.get("artifact") or {}
        for nq in (snapshot.get("named_queries") or [])
        if nq.get("id") is not None
    }
    live = (
        await db.execute(
            select(NamedQueryArtifact, NamedQuery.id)
            .join(NamedQuery, NamedQueryArtifact.named_query_id == NamedQuery.id)
            .where(NamedQuery.model_id == model_id)
        )
    ).all()
    removed = [
        art for art, nq_id in live
        if str(nq_id) not in saved or (
            remove_displaced_generations and isinstance(art.row_manifest, dict)
            and art.row_manifest.get("physical_table_name") == art.physical_table_name
            and art.physical_table_name != saved[str(nq_id)].get("physical_table_name")
        )
    ]
    if not removed:
        return
    from shared.physical_cleanup import schedule_model_physical_cleanup

    await schedule_model_physical_cleanup(
        db,
        model_id=model_id,
        aggregate_definitions=(),
        pocket_definitions=(),
        named_query_artifacts=removed,
        requested_by=requested_by,
    )


async def _insert_named_queries(
    model_id: UUID,
    snap: dict[str, Any],
    db: AsyncSession,
    *,
    mode: "RehydrationMode" = RehydrationMode.IMPORT,
    reseed: str | None = None,
    repointed_targets: set[UUID] | None = None,
    detached_names: set[tuple[UUID, str]] | None = None,
) -> None:
    """Rehydrate Named Query definitions, artifacts and refresh policies.

    The DEFINITION + refresh policy travel (governed model content). The
    artifact is re-created with ``status='stale'`` and its row manifest and
    liveness pointer CLEARED — a rehydrated artifact has no physical table on
    this database and must re-earn trust via a refresh. A travelled manifest
    is security-load-bearing at serve time, and clearing the pointer (the
    query-router requires ``manifest.build_refresh_run_id ==
    active_refresh_run_id``) is what stops an imported manifest from ever
    admitting a rehydrated artifact under row security. The version binding
    is cleared too (NULL built_for fails the version gate closed). On IMPORT
    the physical table name is always rebound to a destination-scoped identity
    before the first refresh; RESTORE preserves the historical identity
    unless its storage has been transferred to cleanup.

    F-013-02: identity handling depends on ``mode``.

    * ``RESTORE`` (revert of the SAME model): PRESERVE the Named Query and
      artifact IDs from the snapshot — they ARE this model's own historical
      ids. Minting fresh UUIDs here churned every NQ id on revert, breaking
      saved views / health chips / any stored reference. ``_strip_pk_and_uuids``
      already keeps the snapshot ``id``, so simply not overriding it preserves
      identity, exactly as measures/dimensions/named-sets already do on revert.
    * ``IMPORT`` (clone / cross-model import): MINT fresh ids. The importer
      rewrites nested Named Query ids for normal bundles, while this boundary
      remains defensive for catalog/YAML/direct rehydration callers that hand
      us a raw snapshot; source rows may still hold those ids in the same
      tenant (a collision).
    """
    preserve_identity = mode == RehydrationMode.RESTORE
    _NQ_NESTED = {"artifact", "refresh_policy"}
    for nq in snap.get("named_queries", []) or []:
        artifact = nq.get("artifact")
        policy = nq.get("refresh_policy")
        nq_flat = {k: v for k, v in nq.items() if k not in _NQ_NESTED}
        row = _strip_pk_and_uuids(nq_flat)
        row["model_id"] = model_id
        if preserve_identity and row.get("id") is not None:
            nq_id = _coerce_uuid(row["id"])  # own historical id
        else:
            nq_id = uuid.uuid4()
            row["id"] = nq_id
        await db.execute(_typed_values(insert(NamedQuery), row))
        if isinstance(artifact, dict):
            art_row = _strip_pk_and_uuids({k: v for k, v in artifact.items() if k not in _SOURCE_UPDATE_RUNTIME_FIELDS})
            if not (preserve_identity and art_row.get("id") is not None):
                art_row["id"] = uuid.uuid4()
            # F-020-01 / Bug-9222 (CRITICAL): on IMPORT (clone / cross-model), the artifact
            # still carries the SOURCE model's physical table name
            # (nq_<srcseed>_<sfx>). A same-tenant clone shares the tenant
            # aggregates schema, so the first refresh of the clone's NQ would
            # DROP/CTAS the SOURCE model's physical table — data loss on a
            # production path. Rebind the seed to the destination model, exactly
            # as aggregates/pockets already do. On RESTORE (revert of the same
            # model) keep the name only if it has not been detached.
            if mode == RehydrationMode.IMPORT:
                # A direct rehydrator caller may omit ``reseed``. Passing the
                # source name through in that case is still a data-loss path:
                # the first refresh would DROP/CTAS the source table. Use a
                # destination-only fallback so every IMPORT funnel is isolated
                # even when it bypasses ``prepare_snapshot_for_import``.
                import_seed = reseed or secrets.token_hex(6)
                art_row["physical_table_name"] = _reseed_physical_table_name(
                    art_row.get("physical_table_name"), "nq", import_seed,
                )
            elif (
                repointed_targets and _coerce_uuid(art_row.get("target_id")) in repointed_targets
            ) or (
                detached_names and (nq_id, art_row.get("physical_table_name")) in detached_names
            ):
                # An old cleanup task still owns the previous generation.
                art_row["physical_table_name"] = new_artifact_table_name("nq", reseed)
                art_row["target_schema"] = None
            art_row["named_query_id"] = nq_id
            art_row["status"] = "stale"
            art_row["row_manifest"] = None
            art_row["active_refresh_run_id"] = None
            art_row["built_for_version_id"] = None
            art_row["built_for_epoch"] = None
            art_row.update(reuse_version_id=None, reuse_epoch=None, build_select_sql=None, publication_rebuild=False)
            art_row["row_count"] = None
            art_row["last_refresh_at"] = None
            art_row["retired_at"] = None
            art_row["failure_reason"] = None
            await db.execute(_typed_values(insert(NamedQueryArtifact), art_row))
        if isinstance(policy, dict):
            pol_row = _strip_pk_and_uuids(policy)
            # Policy rows are model-owned identity too. ``_collect_pks`` now
            # rewrites them for normal import bundles, but mint here as a
            # second boundary guarantee for catalog/YAML/direct rehydration
            # callers that hand us a raw snapshot (Bug-9222).
            if mode == RehydrationMode.IMPORT or pol_row.get("id") is None:
                pol_row["id"] = uuid.uuid4()
            pol_row["named_query_id"] = nq_id
            await db.execute(_typed_values(insert(NamedQueryRefreshPolicy), pol_row))




async def _insert_row_security(
    model_id: UUID, snap: dict[str, Any], db: AsyncSession
) -> None:
    for rule in snap.get("row_security_rules", []) or []:
        row = _strip_pk_and_uuids(rule)
        row["model_id"] = model_id
        await db.execute(_typed_values(insert(RowSecurityRule), row))


async def _insert_glossary(
    model_id: UUID, snap: dict[str, Any], db: AsyncSession
) -> None:
    _GLOSSARY_NESTED = {"synonyms", "attachments"}
    for g in snap.get("glossary_entries", []) or []:
        synonyms = g.get("synonyms", []) or []
        attachments = g.get("attachments", []) or []
        g_flat = {k: v for k, v in g.items() if k not in _GLOSSARY_NESTED}
        row = _strip_pk_and_uuids(g_flat)
        row["model_id"] = model_id
        await db.execute(_typed_values(insert(GlossaryEntry), row))
        for s in synonyms:
            s_row = _strip_pk_and_uuids(s)
            await db.execute(_typed_values(insert(GlossarySynonym), s_row))
        for a in attachments:
            a_row = _strip_pk_and_uuids(a)
            await db.execute(_typed_values(insert(GlossaryAttachment), a_row))


async def _insert_aggregate_lifecycle(
    model_id: UUID, snap: dict[str, Any], db: AsyncSession
) -> None:
    for e in snap.get("aggregate_lifecycle_events", []) or []:
        row = _strip_pk_and_uuids(e)
        row["model_id"] = model_id
        await db.execute(_typed_values(insert(AggregateLifecycleEvent), row))


async def _insert_source_statistics(
    model_id: UUID, snap: dict[str, Any], db: AsyncSession
) -> None:
    for st in snap.get("source_statistics", []) or []:
        cols = st.get("columns", []) or []
        st_flat = {k: v for k, v in st.items() if k != "columns"}
        row = _strip_pk_and_uuids(st_flat)
        await db.execute(_typed_values(insert(SourceStatistics), row))
        for c in cols:
            c_row = _strip_pk_and_uuids(c)
            c_row.setdefault("computed_at", None)
            await db.execute(_typed_values(insert(SourceColumnStatistics), c_row))


async def _insert_source_join_statistics(
    model_id: UUID, snap: dict[str, Any], db: AsyncSession
) -> None:
    for j in snap.get("source_join_statistics", []) or []:
        row = _strip_pk_and_uuids(j)
        row.setdefault("computed_at", None)
        await db.execute(_typed_values(insert(SourceJoinStatistics), row))


# ---------------------------------------------------------------------------
# v3 inserters (F-013-06): model parameters, alias map, refresh SLA config,
# data-quality rules, entity translations. Missing keys are treated as empty
# so v1/v2 snapshots still rehydrate cleanly.
# ---------------------------------------------------------------------------


async def _insert_model_parameters(
    model_id: UUID, snap: dict[str, Any], db: AsyncSession
) -> None:
    for p in snap.get("model_parameters", []) or []:
        row = _strip_pk_and_uuids(p)
        row["model_id"] = model_id
        await db.execute(_typed_values(insert(ModelParameter), row))


async def _insert_model_alias_map(
    model_id: UUID, snap: dict[str, Any], db: AsyncSession
) -> None:
    alias = snap.get("model_alias_map")
    if not alias:
        return
    row = _strip_pk_and_uuids(alias)
    row["model_id"] = model_id
    await db.execute(_typed_values(insert(ModelAliasMap), row))


async def _insert_refresh_sla_config(
    model_id: UUID, snap: dict[str, Any], db: AsyncSession
) -> None:
    sla = snap.get("refresh_sla_config")
    if not sla:
        return
    row = _strip_pk_and_uuids(sla)
    row["model_id"] = model_id
    await db.execute(_typed_values(insert(RefreshSLAConfig), row))


async def _insert_data_quality_rules(
    model_id: UUID, snap: dict[str, Any], db: AsyncSession
) -> None:
    for r in snap.get("data_quality_rules") or []:
        row = _strip_pk_and_uuids(r)
        row["model_id"] = model_id
        await db.execute(_typed_values(insert(DataQualityRule), row))


async def _insert_entity_translations(
    model_id: UUID, snap: dict[str, Any], db: AsyncSession
) -> None:
    for t in snap.get("entity_translations", []) or []:
        row = _strip_pk_and_uuids(t)
        row["model_id"] = model_id
        await db.execute(_typed_values(insert(EntityTranslation), row))


# ---------------------------------------------------------------------------
# ModelVersion inserter (project-level import)
# ---------------------------------------------------------------------------

def _rebind_scheduler_llm_configs(
    snapshot: dict[str, Any], llm_id_remap: dict[str, str],
) -> None:
    """Bake the LLM-config remap into ``ai_scheduler_config`` FKs in place.

    A version snapshot is restored by ``revert_to_version`` -> ``rehydrate_into_live``
    WITHOUT an ``llm_id_remap`` (versions.py passes none), so any LLM-config FK
    left at its SOURCE value would dangle (cross-tenant FK violation) or silently
    cross-link to another project's config (same-tenant duplicate). The live
    import path fixes this in ``_insert_ai_scheduler`` using ``llm_id_remap``;
    for the stored version snapshot we must bake the same decision in now:
    remap a known source config to its imported id, else clear the FK (the user
    re-selects a config after restore). Mirrors ``_insert_ai_scheduler`` exactly.
    """
    model = snapshot.get("model") or {}
    if model.get("llm_config_id") is not None:
        reference = str(model["llm_config_id"])
        model["llm_config_id"] = llm_id_remap.get(reference, reference)
    sched = snapshot.get("ai_scheduler_config")
    if not isinstance(sched, dict):
        return
    for fk in ("llm_config_id", "glossary_llm_config_id"):
        old = sched.get(fk)
        if old is None:
            continue
        old_str = str(old)
        sched[fk] = llm_id_remap.get(old_str, old_str)


def _validated_version_snapshot(snapshot: Any) -> dict[str, Any]:
    """Check the same values as a live import, before re-keying any history."""
    from shared.model_snapshot.importer import normalise_snapshot_join_orientations

    validate_snapshot_version(snapshot)
    reject_retired_snapshot_fields(snapshot)
    normalized = normalise_snapshot_join_orientations(snapshot, strict=True)
    measures = [dict(row) for row in normalized.get("measures") or []]
    canonicalise_measure_rows(measures)
    if "measures" in normalized and normalized["measures"] is not None:
        normalized = {**normalized, "measures": measures}
    validate_snapshot_values(normalized)
    _validate_fact_population(normalized)
    _validate_imported_named_sets(normalized.get("named_sets") or [])
    return normalized


def version_snapshot_problem(snapshot: Any) -> str | None:
    """One history admission rule for import planning and insertion."""
    try:
        _validated_version_snapshot(snapshot)
    except ValueError as exc:
        return str(exc)
    return None


def _make_version_snapshot_portable(
    snapshot: dict[str, Any],
    *,
    new_model_id: UUID,
    connection_mapping: dict[str, str] | None,
    llm_id_remap: dict[str, str] | None,
    model_slug: str | None,
    shared_pk_map: dict[str, str] | None = None,
) -> dict[str, Any] | None:
    """Rewrite an imported version's own ``snapshot_json`` so a later revert can
    rehydrate it in the TARGET tenant (Bug-7623).

    A version snapshot is a full model snapshot carrying SOURCE-tenant identity.
    A revert rehydrates it verbatim (no remaps), so it must be made fully
    target-portable NOW, exactly as the live model shape is on import. This
    routes it through the SAME vetted machinery ``prepare_snapshot_for_import``
    (re-keys every internal PK so it cannot collide with the source model's
    still-live rows in a same-tenant duplicate; rebinds ``project_connection_id``
    via the connection map; retains destination-dependent LLM and actor
    identities for the existing scoped validation/warning owners), then additionally:
      * bakes ``llm_id_remap`` into the scheduler LLM FKs (revert has no remap),
      * stamps the imported model's final ``slug`` (the live path rewrites the
        model slug after ``prepare_snapshot_for_import``; a version snapshot that
        kept the source slug would rename the model — or collide with a sibling
        slug — on revert),
      * drops ``model.seed`` so a revert keeps the DESTINATION model's seed
        (F-013-05): the imported model was given a fresh seed and its
        aggregate/pocket physical names rebound to it, so re-imposing the source
        seed would mint future ``agg_<seed>_*`` names in the source namespace.

    ``shared_pk_map`` (Bug-7623 R2, SECURITY): the SAME map used to re-key the
    live imported model shape, passed so this version re-keys IDENTICALLY. Id
    continuity with the live model is what lets a revert (which preserves live
    governance and aggregates and re-attaches them BY ID) keep CLS tag links
    (else they drop → masked columns become visible — fail-open), RLS rules, KPI
    governance, and preserved aggregates/targets. Ids that appear only in a
    historical version extend the shared map with a fresh, self-consistent id.

    Returns the portable snapshot, or ``None`` when a source/target references a
    connection with no mapping entry: that version cannot be rebound onto a
    target connection, so the caller honest-degrades it to non-restorable rather
    than persist a snapshot whose revert would fail-closed on an unresolved FK.
    """
    from shared.model_snapshot.importer import prepare_snapshot_for_import

    portable, missing = prepare_snapshot_for_import(
        snapshot,
        new_model_id=new_model_id,
        connection_mapping=connection_mapping or {},
        shared_pk_map=shared_pk_map,
        allow_cross_model_semantic=shared_pk_map is not None,
    )
    if missing:
        return None
    _rebind_scheduler_llm_configs(portable, llm_id_remap or {})
    if isinstance(portable.get("model"), dict):
        if model_slug:
            portable["model"]["slug"] = model_slug
        # Keep the destination seed on revert (F-013-05): absent seed -> the
        # rehydrator skips the seed scalar and leaves the live value in place.
        portable["model"].pop("seed", None)
    return portable


async def insert_model_versions(
    model_id: UUID,
    versions: list[dict[str, Any]],
    db: AsyncSession,
    *,
    bundle_carries_version_snapshots: bool = False,
    connection_mapping: dict[str, str] | None = None,
    llm_id_remap: dict[str, str] | None = None,
    model_slug: str | None = None,
    shared_pk_map: dict[str, str] | None = None,
    import_warnings: list[ImportWarningResponse] | None = None,
) -> dict[str, UUID]:
    """Insert imported ModelVersion history rows, returning {old_id_str: new_id}.

    Two formats (Bug-7623, "correct restore from now on"):

    NEW-format bundle (``bundle_carries_version_snapshots=True``, bundle
    schema_version >= 2): each version carries its OWN ``snapshot_json`` — the
    real shape saved for that version. Persist it (rebound to the target tenant
    via ``_make_version_snapshot_portable``) with ``snapshot_unavailable=False``,
    so a revert to that version reproduces version N's real shape, not today's.
    A version that still cannot be rebound (its connection is gone, or it was
    already a ``snapshot_unavailable`` / ``{}`` placeholder — e.g. history
    imported before this fix) honest-degrades below.

    OLD-format bundle (default, schema_version 1): no per-version snapshot ever
    arrives, so every version honest-degrades. This preserves the H2 (Bug-6295)
    contract, which supersedes the earlier Bug-5354 shortcut: the previous code
    stamped the CURRENT live shape onto EVERY imported version (a silent-wrong
    "restore of version 1 serves today's shape under an old label"). Honest
    degrade never fabricates: the row is persisted with placeholder
    ``snapshot_json = {}`` and ``snapshot_unavailable = True``. Metadata
    (version number, summary, author, timestamp) is preserved so the timeline
    stays intact, but the shape is explicitly marked unrecoverable so:
      * ``revert_to_version`` refuses a snapshot-unavailable version, and
      * deploy-latest skips it, and ``get_version`` surfaces the flag to the UI.
    Serving is unaffected either way: import appends ONE authentic deployed
    version from the live shape (``append_authentic_import_version``).
    """
    # Bug-7982 R7 (review round 5, F1): this helper is part of a WHOLESALE
    # REBUILD of snapshot-owned state into a model created in the caller's own
    # transaction, so it is a DELIBERATE non-holder of the per-model
    # definition lock. The exemption is declared HERE, not at each call site:
    # round 5 found 13 call sites where the caller exempted
    # rehydrate_into_live and then wrote personas/model_versions unexempt two
    # lines later, flooding the runtime write guard's report and muting it for
    # real violations.
    async with model_write_lock_exempt(
        db, "import: version history rebuilt for a model created in this transaction"
    ):
        from shared.db.models import ModelVersion

        conn_map = connection_mapping or {}
        remap: dict[str, UUID] = {}
        for v in versions:
            row = _strip_pk_and_uuids(v)
            # Snapshot availability is decided below. A Git outcome belongs to
            # the original version, even if the destination uses the same remote.
            row.pop("snapshot_json", None)
            row.pop("snapshot_unavailable", None)
            for field in VERSION_GIT_FIELDS:
                row.pop(field, None)
            row["model_id"] = model_id
            old_id = v.get("id", "")
            new_id = uuid.uuid4()
            row["id"] = new_id

            portable: dict[str, Any] | None = None
            raw_snapshot = v.get("snapshot_json")
            if bundle_carries_version_snapshots and not v.get("snapshot_unavailable"):
                problem = None
                try:
                    validated = _validated_version_snapshot(raw_snapshot)
                    portable = _make_version_snapshot_portable(
                        validated,
                        new_model_id=model_id,
                        connection_mapping=conn_map,
                        llm_id_remap=llm_id_remap or {},
                        model_slug=model_slug,
                        shared_pk_map=shared_pk_map,
                    )
                    if portable is None:
                        problem = "A source or target connection could not be mapped."
                except ValueError as exc:
                    problem = str(exc)
                if problem and import_warnings is not None:
                    version = str(v.get("version_number"))
                    model = model_slug or str(model_id)
                    import_warnings.append(make_import_warning(
                        code="project_import.version_snapshot_unavailable",
                        params={"model": model, "version": version, "reason": problem},
                        detail=f"Version v{version} of {model} is unavailable: {problem}",
                    ))

            if portable is not None:
                row["snapshot_json"] = without_sampled_source_values(portable)
                row["snapshot_unavailable"] = False
            else:
                # OLD-format, placeholder, or non-rebindable: honest-degrade.
                row["snapshot_json"] = {}
                row["snapshot_unavailable"] = True
            await db.execute(_typed_values(insert(ModelVersion), row))
            remap[str(old_id)] = new_id
        return remap


async def append_authentic_import_version(
    model_id: UUID,
    db: AsyncSession,
    *,
    summary: str = "Imported model (current shape)",
    created_by: str = "import",
    semantic_programs: list[dict[str, Any]] | None = None,
) -> "UUID":
    """Create ONE authentic, servable ModelVersion from the just-rehydrated LIVE
    model, numbered above any imported history rows, and return its id.

    Bug-6295 root-cause completion: imported history rows are placeholders
    (``snapshot_unavailable=True``, ``snapshot_json={}``) — correct, because
    their historical shapes are unrecoverable. But "deploy latest saved version"
    resolves the HIGHEST ``version_number``; if the highest row is an imported
    placeholder, deploy-latest hits ``{}`` and ``_validate_snapshot_for_deploy``
    rejects it (400/409), leaving the imported model undeployable. The importer
    must therefore append a real, deployable version of the live shape ABOVE the
    imported history (mirroring the single-model importer's ``deploy_immediately``
    v1 and the native Save path), so deploy-latest resolves a valid snapshot and
    the placeholders remain pure, non-servable history beneath it.

    ``semantic_programs`` is an optional already-remapped project-bundle copy.
    Project import stages the editable project recipe rows only after all model
    loops, so the live serialiser cannot see those rows while this authentic
    version is being created. When supplied, pin that validated copy into the
    authentic snapshot; ordinary callers leave it ``None`` and continue to
    snapshot the live model state.

    Returns the new version's id so the caller can set it as the deploy pointer.
    """
    # Bug-7982 R7 (review round 5, F1): this helper is part of a WHOLESALE
    # REBUILD of snapshot-owned state into a model created in the caller's own
    # transaction, so it is a DELIBERATE non-holder of the per-model
    # definition lock. The exemption is declared HERE, not at each call site:
    # round 5 found 13 call sites where the caller exempted
    # rehydrate_into_live and then wrote personas/model_versions unexempt two
    # lines later, flooding the runtime write guard's report and muting it for
    # real violations.
    async with model_write_lock_exempt(
        db, "import: authentic-import version for a model created in this transaction"
    ):
        from shared.db.models import ModelVersion
        from shared.model_snapshot.serialiser import snapshot_model, with_saved_version_policy

        # Rehydration writes scalar fields through SQL. The importer's retained
        # Model instance may still contain its pre-rehydration defaults; the
        # authentic version must describe the persisted row in this transaction.
        await db.flush()
        model = await db.get(Model, model_id, populate_existing=True)
        if model is None:
            raise ValueError(f"Model {model_id} not found")
        snap = await snapshot_model(model_id, db)
        if semantic_programs is not None:
            if not isinstance(semantic_programs, list):
                raise SnapshotSchemaError("semantic_programs must be a list")
            for index, declaration in enumerate(semantic_programs):
                prefix = f"semantic_programs[{index}]"
                if not isinstance(declaration, dict):
                    raise SnapshotSchemaError(f"{prefix} must be an object")
                recipe_id = _coerce_uuid(declaration.get("id"))
                name = declaration.get("name")
                if recipe_id is None or not isinstance(name, str) or not name.strip():
                    raise SnapshotSchemaError(
                        f"{prefix} requires stable id and name"
                    )
                try:
                    validate_semantic_program(
                        declaration.get("semantic_program"),
                        path=f"{prefix}.semantic_program",
                    )
                except SemanticProgramSchemaError as exc:
                    raise SnapshotSchemaError(str(exc)) from exc
            # The model version is immutable evidence; do not retain references
            # into the mutable import bundle or its later remapping work.
            snap = deepcopy(snap)
            snap["semantic_programs"] = deepcopy(semantic_programs)
        last_q = await db.execute(
            select(ModelVersion.version_number)
            .where(ModelVersion.model_id == model_id)
            .order_by(ModelVersion.version_number.desc())
            .limit(1)
        )
        next_n = (last_q.scalar_one_or_none() or 0) + 1
        new_id = uuid.uuid4()
        await db.execute(
            insert(ModelVersion).values(
                id=new_id,
                model_id=model_id,
                version_number=next_n,
                snapshot_json=with_saved_version_policy(snap, model),
                snapshot_unavailable=False,
                summary=summary,
                created_by=created_by,
            )
        )
        return new_id
