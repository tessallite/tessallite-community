"""Pure snapshot admission contracts shared by preparation and installers."""
from __future__ import annotations

from collections.abc import Iterable, Mapping
from copy import deepcopy
from dataclasses import dataclass
from typing import Any, get_args
from uuid import UUID

from shared.db.models import NamedSet
from shared.deploy_resolver_core import (
    SnapshotSchemaError as SnapshotSchemaError,
    SnapshotValueError,
    SnapshotVersionError as SnapshotVersionError,
    coerce_snapshot_field,
    validate_snapshot_version as validate_snapshot_version,
)
from shared.schemas.domains.governance_advanced import CertificationStatus
from shared.schemas.domains.tenants_projects import _find_sensitive_config_keys
from shared.security.predicate_compiler import RowSecurityCompileError, compile_role_predicate


_VALID_CERTIFICATION_STATUSES: frozenset[str] = frozenset(get_args(CertificationStatus))
REVERT_CERTIFICATION_KEY = "named_set_revert_certification"
# ``DataSource.source_type`` of a source an importer created. It stays when the
# source is re-pointed: the connection names the connector, and the marker keeps
# the source's suspended time roles restorable.
IMPORT_PLACEHOLDER = "import_placeholder"
SUSPENDED_TIME_DIMENSIONS = "suspended_time_dimensions"


_DQ_TARGET_SNAP_TYPE_KEYS: dict[str, str] = {
    "column": "columns",
    "dimension": "dimensions",
    "measure": "measures",
}


def _clamp_certification_status(
    row: dict[str, Any], *, object_kind: str, object_id: Any
) -> None:
    """Validate present governance values without replacing them."""
    if "certification_status" not in row:
        return
    value = row["certification_status"]
    if not isinstance(value, str) or value not in _VALID_CERTIFICATION_STATUSES:
        raise SnapshotSchemaError(
            f"{object_kind}[{object_id}].certification_status: invalid value"
        )


def normalize_retired_kpi_trend(snapshot: dict[str, Any]) -> dict[str, Any]:
    """Discard the old null placeholder and refuse a supplied trend expression."""
    rows = snapshot.get("kpis") or []
    normalized = None
    for index, row in enumerate(rows):
        if "trend_expression" not in row:
            continue
        if row["trend_expression"] is not None:
            raise SnapshotSchemaError(f"kpis[{index}].trend_expression is retired")
        if normalized is None:
            normalized = list(rows)
        normalized[index] = {key: value for key, value in row.items() if key != "trend_expression"}
    return snapshot if normalized is None else {**snapshot, "kpis": normalized}


class SnapshotDestinationReferenceError(SnapshotSchemaError):
    """A required reference cannot be resolved in the destination project."""


VERSION_GIT_FIELDS = frozenset({
    "git_save_status", "git_save_error", "git_save_attempts",
    "git_deploy_status", "git_deploy_error", "git_deploy_attempts",
})


@dataclass(frozen=True)
class NamedSetPublication:
    status: str
    eligible: bool

    @classmethod
    def from_status(cls, status: str, *, previously_eligible: bool = True) -> NamedSetPublication:
        """Deprecation keeps the eligibility of the preceding publication state."""
        return cls(status, previously_eligible if status == "deprecated" else status != "draft")

    def snapshot_value(self) -> str | dict[str, str | bool]:
        if self.status == "deprecated":
            return {"status": self.status, "eligible": self.eligible}
        return self.status


def named_set_revert_publication(snapshot: dict[str, Any]) -> dict[str, NamedSetPublication] | None:
    """Read the optional named-set publication baseline written by Save or Revert.

    The persisted key retains its original name for existing snapshots.
    """
    if REVERT_CERTIFICATION_KEY not in snapshot:
        return None
    baseline = snapshot[REVERT_CERTIFICATION_KEY]
    if not isinstance(baseline, dict):
        raise SnapshotSchemaError(f"{REVERT_CERTIFICATION_KEY}: expected an object")
    rows = snapshot.get("named_sets")
    if rows is None:
        rows = []
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        raise SnapshotSchemaError(f"{REVERT_CERTIFICATION_KEY}: expected named-set rows")
    historical_status: dict[str, Any] = {}
    for row in rows:
        if "id" not in row:
            # A legacy row without an ID has no published identity to certify.
            continue
        set_id = row["id"]
        try:
            typed_id = coerce_snapshot_field(set_id, NamedSet)
        except SnapshotValueError as exc:
            raise SnapshotSchemaError(f"{REVERT_CERTIFICATION_KEY}: {exc}") from exc
        if typed_id is None or str(typed_id) != set_id or set_id in historical_status:
            raise SnapshotSchemaError(f"{REVERT_CERTIFICATION_KEY}: invalid or duplicate named-set ID")
        historical_status[set_id] = row.get("certification_status")
    if baseline.keys() != historical_status.keys():
        raise SnapshotSchemaError(
            f"{REVERT_CERTIFICATION_KEY}: expected one entry for each named-set ID"
        )
    publication = {}
    for set_id, value in baseline.items():
        if isinstance(value, str) and value in _VALID_CERTIFICATION_STATUSES:
            # Earlier reverted snapshots used only the status and inherited
            # deprecated eligibility from the original definition row.
            publication[set_id] = NamedSetPublication.from_status(
                value, previously_eligible=historical_status[set_id] in ("certified", "shared", "deprecated"),
            )
        elif (
            isinstance(value, dict) and value.keys() == {"status", "eligible"}
            and value["status"] == "deprecated" and type(value["eligible"]) is bool
        ):
            publication[set_id] = NamedSetPublication("deprecated", value["eligible"])
        else:
            raise SnapshotSchemaError(f"{REVERT_CERTIFICATION_KEY}[{set_id}]: invalid certification status")
    return publication


def named_set_revert_certification(snapshot: dict[str, Any]) -> dict[str, str] | None:
    publication = named_set_revert_publication(snapshot)
    if publication is None:
        return None
    return {set_id: state.status for set_id, state in publication.items()}


def _hierarchy_has_dangling_attribute(
    hierarchy: dict[str, Any],
    col_ids: set[str],
    uda_ids: set[str],
) -> str | None:
    """Check if any level in a hierarchy references a nonexistent attribute.

    Bug-6725: an import/rehydrate must not leave a hierarchy level pointing
    at a UDA or column id that is absent from the snapshot. Returns a
    diagnostic string describing the first dangling reference found, or
    None when all references resolve.
    """
    for lvl in hierarchy.get("levels", []):
        key = lvl.get("key_attribute_id")
        if key is None or key == "":
            return f"level '{lvl.get('name', '?')}' requires key_attribute_id"
        attr_id = str(key)
        source = lvl.get("key_attribute_source", "")
        if source == "user_defined_attribute" and attr_id not in uda_ids:
            return (
                f"level '{lvl.get('name', '?')}' references UDA "
                f"{attr_id} which is absent from the snapshot"
            )
        if source == "physical_column" and attr_id not in col_ids:
            return (
                f"level '{lvl.get('name', '?')}' references column "
                f"{attr_id} which is absent from the snapshot"
            )
    return None


def refuse_invalid_calc_agg_mode(row: dict[str, Any]) -> None:
    """Refuse a snapshot measure whose aggregation mode the measure API refuses."""
    from shared.schemas.domains.dimensions_measures import calc_agg_mode_error

    if reason := calc_agg_mode_error(row.get("measure_type"), row.get("calc_agg_mode")):
        raise SnapshotSchemaError(
            f"measures.calc_agg_mode: measure {row.get('name')!r}: {reason}"
        )


def _validate_measure_enums(row: dict[str, Any]) -> None:
    """Refuse forbidden present values instead of repairing saved definitions."""
    from shared.schemas.domains.dimensions_measures import (
        VALID_DEFAULT_AGGS, VALID_SEMI_ADDITIVE_BEHAVIORS,
    )

    for field, allowed, nullable in (
        ("default_agg", VALID_DEFAULT_AGGS, False),
        ("semi_additive_behavior", VALID_SEMI_ADDITIVE_BEHAVIORS, True),
    ):
        if field not in row or (row[field] is None and nullable):
            continue
        value = row[field]
        if not isinstance(value, str) or value not in allowed:
            raise SnapshotSchemaError(f"measures.{field}: invalid declared value")
    refuse_invalid_calc_agg_mode(row)
    # Bug-13271: one format rule for import and the measure edit API, so an
    # imported measure can always be saved back with its own format.
    from shared.schemas.measure_formats import is_valid_format

    value = row.get("format")
    if value is not None and not (isinstance(value, str) and is_valid_format(value)):
        raise SnapshotSchemaError(
            f"measures.format: measure {row.get('name')!r} has unsupported format {value!r}. "
            "Use a preset or a supported numeric pattern."
        )


def _coerce_measure_additivity(row: dict[str, Any]) -> None:
    """Validate the authored flag using the canonical additivity owner."""
    from shared.schemas.measure_kinds import effective_is_additive

    declaration = row.get("non_additive_declared")
    if declaration is not None and not isinstance(declaration, bool):
        raise SnapshotSchemaError("measures.non_additive_declared: expected boolean or null")
    if "is_additive" not in row:
        row["is_additive"] = effective_is_additive(row) is not False
        return
    declared = row["is_additive"]
    if not isinstance(declared, bool):
        raise SnapshotSchemaError("measures.is_additive: expected boolean")
    if declared and declaration:
        raise SnapshotSchemaError(
            f"measures.is_additive: measure {row.get('name')!r} declares is_additive=true "
            "and non_additive_declared=true; set is_additive to false or remove it"
        )
    if declared and effective_is_additive(row) is False:
        # An explicit false is always kept, so only a true flag can contradict.
        raise SnapshotSchemaError(
            f"measures.is_additive: measure {row.get('name')!r} declares is_additive=true, "
            "but its definition is never summed (a reference to a measure of another "
            "model, a non-additive or semi-additive aggregation, a time comparison, or a "
            "calculated or composite measure); set is_additive to false or remove it"
        )


def _validate_row_security_rule_on_import(
    row: dict[str, Any], *, rule_label: str = "?",
) -> None:
    """Use the authoring owner; never disable or repair an imported policy."""
    from pydantic import ValidationError
    from shared.schemas.domains.aggregates_security import RowSecurityRuleCreate

    try:
        canonical = RowSecurityRuleCreate.model_validate(deepcopy(row)).model_dump(mode="json")
    except ValidationError as exc:
        problems = [
            f"row_security_rules[{rule_label}].{'.'.join(map(str, error['loc'])) or 'shape'}: {error['msg']}"
            for error in exc.errors(include_input=False)
        ]
        raise SnapshotSchemaError("; ".join(problems)) from None
    changed = [
        key for key, value in row.items()
        if key in canonical and canonical[key] != value
        and not (isinstance(value, UUID) and canonical[key] == str(value))
    ]
    if changed:
        raise SnapshotSchemaError("; ".join(
            f"row_security_rules[{rule_label}].{field}: noncanonical value"
            for field in changed
        ))
    if canonical["rule_type"] == "role_predicate":
        try:
            compile_role_predicate(canonical["predicate_expression"], canonical["dimension_path"])
        except RowSecurityCompileError as exc:
            raise SnapshotSchemaError(
                f"row-security rule {rule_label!r} has an uncompilable predicate expression: {exc}"
            ) from exc


async def validate_snapshot_row_security(
    snapshot: dict[str, Any], db: Any, *, project_id: UUID | None,
    connection_id_remap: dict[str, str] | None = None,
    rules: Iterable[Mapping[str, Any]] | None = None,
    skip_disabled_predicates: bool = False,
) -> None:
    """Check policy literals against snapshot columns and destination connectors.

    Every rule's dimension path must resolve. ``skip_disabled_predicates``
    leaves the predicates of rules with ``is_enabled`` false uncompiled.
    """
    from shared.deploy_resolver_core import (
        index_snapshot_rows, malformed_snapshot_families, snapshot_connection_types,
    )
    from shared.security.model_connector import validate_bound_role_predicate
    from shared.security.predicate_compiler import _path_to_column

    if rules is None:
        rules = snapshot.get("row_security_rules") or []
    rules = list(rules)
    if not rules:
        return
    malformed = malformed_snapshot_families(snapshot, ("dimensions", "columns", "tables", "data_sources"))
    if malformed:
        raise SnapshotSchemaError(f"Invalid row-security source metadata: {', '.join(malformed)}.")
    dimensions = {row.get("name"): row for row in snapshot.get("dimensions") or []}
    columns = index_snapshot_rows(snapshot, "columns")
    tables = index_snapshot_rows(snapshot, "tables")
    sources = index_snapshot_rows(snapshot, "data_sources")
    remap = connection_id_remap or {}
    bound_rules = []
    problems = []
    for rule in rules:
        label = rule.get("id", "?")
        if rule.get("name"):
            label = f"{rule['name']} ({label})"
        path = rule["dimension_path"]
        try:
            dimension_name = _path_to_column(path)
        except RowSecurityCompileError as exc:
            problems.append(f"row-security rule {label!r} has an uncompilable dimension path: {exc}")
            continue
        dimension = dimensions.get(dimension_name, {})
        column = columns.get(str(dimension.get("source_column_id")), {})
        table = tables.get(str(column.get("model_table_id")), {})
        source = sources.get(str(table.get("source_id")), {})
        if not column.get("column_name") or not table:
            problems.append(f"row-security rule {label!r} cannot resolve dimension_path {path!r}")
            continue
        if rule["rule_type"] != "role_predicate" or (
            skip_disabled_predicates and not rule.get("is_enabled", True)
        ):
            continue
        source_connection = str(source.get("project_connection_id") or "")
        if not source_connection:
            problems.append(f"row-security rule {label!r} has no declared source column")
            continue
        try:
            connection_id = str(UUID(remap.get(source_connection, source_connection)))
        except ValueError:
            problems.append(f"row-security rule {label!r} has an invalid source connection")
            continue
        bound_rules.append((rule, column, connection_id, label))

    connection_ids = {connection_id for _, _, connection_id, _ in bound_rules}
    connections = await snapshot_connection_types(
        db, project_id, {"data_sources": [
            {"project_connection_id": connection_id} for connection_id in sorted(connection_ids)
        ]},
    ) if project_id is not None else {}
    for rule, column, connection_id, label in bound_rules:
        try:
            validate_bound_role_predicate(
                rule["predicate_expression"], rule["dimension_path"], column["column_name"],
                column.get("data_type"), connections.get(connection_id),
            )
        except RowSecurityCompileError as exc:
            problems.append(
                f"row-security rule {label!r} has an uncompilable predicate expression: {exc}"
            )
    if problems:
        raise SnapshotSchemaError("; ".join(problems))


async def validate_live_row_security(
    snapshot: dict[str, Any], db: Any, *, model_id: UUID, project_id: UUID | None,
    enabled_predicates_only: bool, connection_id_remap: dict[str, str] | None = None,
) -> None:
    """Check preserved policies under the caller's model-definition lock.

    Every stored rule's dimension path must resolve in ``snapshot``, enabled or
    not. With ``enabled_predicates_only`` the predicates of disabled rules are
    not compiled, because they do not take part in query-time enforcement.
    """
    from sqlalchemy import select
    from shared.db.models import RowSecurityRule

    live = await db.execute(select(
        RowSecurityRule.id, RowSecurityRule.name, RowSecurityRule.rule_type,
        RowSecurityRule.dimension_path, RowSecurityRule.predicate_expression,
        RowSecurityRule.is_enabled,
    ).where(RowSecurityRule.model_id == model_id))
    await validate_snapshot_row_security(
        snapshot, db, project_id=project_id,
        connection_id_remap=connection_id_remap, rules=live.mappings().all(),
        skip_disabled_predicates=enabled_predicates_only,
    )


class ProjectImportError(ValueError):
    """Raised when the bundle cannot be imported."""


def sanitise_imported_config(
    config: Any, *, label: str, name: Any = None
) -> dict[str, Any]:
    """Refuse forbidden plaintext keys; only measured runtime profiles relocate.

    Errors identify keys, never submitted values. All import config writers use
    this boundary, including source/target rows and project connection bags.
    """
    from shared.connection_behaviour import strip_profile

    # Constitution 4.17: a connection's behaviour is measured, never imported.
    if not isinstance(config, dict):
        raise ProjectImportError(f"{label}.config: expected an object")
    leaked = _find_sensitive_config_keys(config)
    if leaked:
        raise ProjectImportError(
            f"{label}.config contains forbidden plaintext keys: "
            + ", ".join(sorted(leaked))
        )
    return strip_profile(config)
