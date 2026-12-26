"""Shared machinery for deployed-snapshot serving authority.

The deployed model snapshot is the SINGLE serving authority for an entity's
DEFINITION on every BI-facing surface. A definition edit is only live to BI
consumers after a model Save + Deploy. Governance/lifecycle fields are the
exception: they are overlaid from the LIVE row so an admin can deprecate or
re-certify an entity without a redeploy.

That contract is identical for every snapshot-pinned entity family; only three
things vary per family:

- the ORM class (which columns exist),
- the snapshot key the family is serialised under (``kpis``, ``named_sets``),
- which columns count as live governance rather than snapshot definition.

Bug-8384. This module exists because that logic was previously hand-copied per
family. ``kpi_deploy_resolver`` (F-017-01 / F-013-04) was the first
implementation; pinning the gateway's MDX named-set surfaces needed the same
fail-closed rules, and a second hand-written copy of a security-adjacent
fail-closed path is exactly the drift hazard this codebase has been bitten by
before. Both family resolvers now delegate here, so a correction to the
fail-closed contract lands for every family at once.

Bug-8712: this module lives in ``shared`` rather than inside model-service
because the same authority is needed by a SECOND SERVICE. The agent-service
prompt assembler builds its KPI / named-set catalogue from the tenant database
directly, so it needs the identical snapshot load + index + fail-closed rules.
The alternative — a third hand-written copy in agent-service — is the exact
drift hazard above. Every consumer adapts this core; nobody re-implements it.
The wider contract it serves is stated in
``docs/architecture/architecture_model-versioning-and-deploy.md``: "the deployed
snapshot is the contract; the live state is editor-only" (F-013-01).

Fail-closed contract for a DEPLOYED model:
- deploy pointer set but the version row / snapshot is missing, empty or
  malformed -> raise the family's ``error_cls``. Serving surfaces surface a
  stable error and NEVER fall back to live/draft definitions.
- snapshot present but the entity id is absent -> the entity is not part of the
  deployed version and is withheld from every BI consumer.
- deployed and pinned -> a detached ORM instance carrying the snapshot
  definition with the live governance overlay.

An UNDEPLOYED model has no serving authority at all: ``load_deployed_snapshot``
returns ``None`` and the caller decides. Only builder/modeller surfaces may
serve the live draft in that case; a gateway/BI producer must not.
"""
from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal, InvalidOperation, localcontext
import math
from typing import Any, Optional, Type
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from shared.db.scoped_record import load_scoped_record
from shared.db.models import Model, ModelVersion, ProjectConnection


class SnapshotValueError(ValueError):
    """A snapshot value does not fit its column's declared type."""


def coerce_snapshot_field(value: Any, model_cls: type, field_name: str = "id") -> Any:
    """Type a serialised value by the declared ORM column ``model_cls.field_name``.

    The column decides, never the string's shape (Bug-13111).
    """
    return coerce_snapshot_column(value, model_cls.__table__.columns[field_name])


def coerce_snapshot_column(value: Any, column: Any) -> Any:
    """Return a serialised snapshot scalar as its ORM column's declared type.

    The serialiser stores UUIDs, datetimes and dates as strings
    (``serialiser._j``). Rebuild them so a detached instance or an inserted row
    carries the column's own type.

    Bug-8384 / Bug-6960: the COLUMN TYPE decides, never the string's shape, so a
    caption that looks like a UUID or a timestamp stays text. A value that does
    not fit its declared type raises ``SnapshotValueError`` naming the column:
    snapshot data is never silently changed or passed through mistyped (owner
    ruling, 21 Oct).
    """
    if value is None:
        return None
    try:
        python_type = column.type.python_type
    except (NotImplementedError, AttributeError):
        return value
    if python_type is UUID:
        return _typed(value, column, UUID, UUID)
    if python_type is datetime:
        return _typed(value, column, datetime, _parse_datetime)
    if python_type is date:
        return _typed(value, column, date, date.fromisoformat)
    if python_type is Decimal:
        try:
            if isinstance(value, bool) or not isinstance(value, (str, int, float, Decimal)):
                raise ValueError
            exact = Decimal(str(value))
            if not exact.is_finite():
                raise ValueError
            scale, precision = column.type.scale, column.type.precision
            if scale is not None:
                with localcontext() as context:
                    context.prec = max(len(exact.as_tuple().digits), precision or 0) + abs(scale) + 1
                    if exact != exact.quantize(Decimal(1).scaleb(-scale)):
                        raise ValueError
            if precision is not None and exact and exact.adjusted() >= precision - (scale or 0):
                raise ValueError
            return exact
        except (ValueError, InvalidOperation, OverflowError):
            table = getattr(getattr(column, "table", None), "name", "?")
            raise SnapshotValueError(
                f"{table}.{column.name}: snapshot value does not fit declared {column.type}"
            ) from None
    if python_type in (str, bool, int, float):
        valid = type(value) is python_type
        if python_type is float and type(value) in (int, float):
            try:
                valid = math.isfinite(value) and (type(value) is float or int(float(value)) == value)
            except (OverflowError, ValueError):
                valid = False
        if not valid:
            table = getattr(getattr(column, "table", None), "name", "?")
            raise SnapshotValueError(
                f"{table}.{column.name}: snapshot value does not fit declared {column.type}"
            )
    return value


def _parse_datetime(text: str) -> datetime:
    return datetime.fromisoformat(text.replace("Z", "+00:00"))


def _typed(value: Any, column: Any, kind: type, parse: Any) -> Any:
    if isinstance(value, kind):
        return value
    if isinstance(value, str):
        try:
            return parse(value)
        except ValueError:
            pass
    table = getattr(getattr(column, "table", None), "name", "?")
    raise SnapshotValueError(
        f"{table}.{column.name} is declared {kind.__name__}; the snapshot value "
        f"of type {type(value).__name__} is not a valid {kind.__name__}"
    )


# The semantic-shape families a snapshot serialises. Named here so the one
# consumer that reads ALL of them (the AI advisor) and the import producer that
# persists restorable history agree on the same list.
SEMANTIC_SHAPE_FAMILIES: tuple[str, ...] = (
    "tables",
    "columns",
    "measures",
    "dimensions",
    "hierarchies",
    "user_defined_attributes",
)


class SnapshotSchemaError(ValueError):
    """Raised when the snapshot is missing required keys or fields."""


class SnapshotVersionError(ValueError):
    """Raised when the snapshot's schema_version is newer than this build."""


def validate_snapshot_version(snapshot: Any, *, allow_unversioned: bool = False) -> None:
    """Check the snapshot format before its rows are interpreted.

    ``allow_unversioned`` admits a deployed snapshot written before the
    format carried ``schema_version``; a present value is always checked.
    """
    from shared.model_snapshot.serialiser import SNAPSHOT_SCHEMA_VERSION

    if not isinstance(snapshot, dict):
        raise SnapshotSchemaError(f"malformed snapshot (expected dict, got {type(snapshot).__name__})")
    if allow_unversioned and "schema_version" not in snapshot:
        return
    version = snapshot.get("schema_version")
    if version is None:
        raise SnapshotSchemaError("snapshot missing schema_version")
    if type(version) is not int and not (
        isinstance(version, str) and version.isascii() and version.isdecimal()
    ):
        raise SnapshotSchemaError("snapshot schema_version must be a positive integer")
    # Python refuses integer/text conversions beyond its digit limit with a
    # plain ValueError; such a declaration is malformed, never a transient error.
    try:
        number, shown = int(version), str(version)
    except ValueError as exc:
        raise SnapshotSchemaError("snapshot schema_version must be a positive integer") from exc
    if number < 1:
        raise SnapshotSchemaError("snapshot schema_version must be a positive integer")
    if number > SNAPSHOT_SCHEMA_VERSION:
        raise SnapshotVersionError(
            f"snapshot schema_version={shown} exceeds runtime "
            f"version {SNAPSHOT_SCHEMA_VERSION} — upgrade Tessallite first"
        )


def malformed_snapshot_families(
    snapshot: "dict[str, Any] | None", families: "tuple[str, ...] | list[str]",
) -> list[str]:
    """Families that are PRESENT in the snapshot but not a list of dicts.

    Bug-8032 (sol C1/B3). ``snapshot_has_shape`` structurally validates exactly
    ONE family — the representative family its caller asks about — because each
    of its callers reads exactly one family and that is all any of them needs.
    The AI advisor is the exception: it reads six families, so five of them
    passed through unvalidated and were silently coerced to ``[]`` by its row
    reader. An empty ``dimensions`` mapping therefore presented as "this model
    deploys no dimensions" instead of "this snapshot is malformed", and the
    advisor reasoned — and paid an LLM — over a shape that was never there.

    Deliberately ADDITIVE rather than a widening of ``snapshot_has_shape``: the
    KPI, named-set and agent-catalogue resolvers each read one family, are
    already validated for it, and must not start refusing a deployed snapshot
    over a family they never touch. A consumer that reads many families asks for
    many families; the shared predicate keeps its existing meaning.

    ``None`` and absent are both "family not in this snapshot" and are not
    malformed — a snapshot need not carry every family. Anything else that is
    not a list, or a list holding a non-dict, is.

    The same reasoning applies one level up, to the SNAPSHOT: an absent snapshot
    is a supported state on several paths here (a version row with no snapshot,
    a degraded import, an unmapped connection), and it has no malformed families
    because it has no families. It answers ``[]``, it does not raise — a shared
    predicate that crashes on a legitimate absent input turns a degraded state
    into an outage for every consumer that reaches it. Anything that is present
    but is not a mapping cannot be interrogated family by family and is reported
    as malformed WHOLESALE, so no caller mistakes it for clean.
    """
    if snapshot is None:
        return []
    if not isinstance(snapshot, dict):
        return list(families)
    bad: list[str] = []
    for family in families:
        rows = snapshot.get(family)
        if rows is None:
            continue
        if not isinstance(rows, list) or any(
            not isinstance(row, dict) for row in rows
        ):
            bad.append(family)
    return bad


def snapshot_has_shape(snapshot: dict[str, Any], family: str | None = None) -> bool:
    """A usable snapshot has semantic rows or its requested family's rows.

    Physical columns require their physical tables. A requested family must
    be a list of dictionaries when present; unrelated families are not read or
    validated here. A family-only catalogue can serve that family, while a
    planner passes no family and requires semantic rows. Empty/placeholder
    snapshots are never serving authorities.
    """
    if family is not None and malformed_snapshot_families(snapshot, (family,)):
        return False
    if snapshot.get("columns") and not snapshot.get("tables"):
        return False
    return bool(
        snapshot.get("measures")
        or snapshot.get("dimensions")
        or snapshot.get("columns")
        or snapshot.get("hierarchies")
        or (snapshot.get(family) if family is not None else None)
    )


async def load_deployed_snapshot(
    db: AsyncSession,
    model: Model,
    *,
    family: str,
    error_cls: Type[Exception],
) -> Optional[dict[str, Any]]:
    """Return the deployed snapshot dict, or ``None`` if the model is undeployed.

    Raises ``error_cls`` when a DEPLOYED model's version row or snapshot is
    missing / empty / malformed. Never falls back to live definitions.
    """
    deployed_version_id = getattr(model, "deployed_version_id", None)
    if deployed_version_id is None:
        return None
    version = await load_scoped_record(db, ModelVersion, deployed_version_id, model_id=model.id)
    if version is None:
        raise error_cls("The deployed model version could not be found.")
    snapshot = version.snapshot_json
    if not isinstance(snapshot, dict):
        raise error_cls("The deployed model snapshot is empty or malformed.")
    try:
        validate_snapshot_version(snapshot, allow_unversioned=True)
    except (SnapshotSchemaError, SnapshotVersionError) as exc:
        raise error_cls(str(exc)) from exc
    if not snapshot_has_shape(snapshot, family):
        raise error_cls("The deployed model snapshot is empty or malformed.")
    return snapshot


async def snapshot_connection_types(
    db: AsyncSession, project_id: UUID, snapshot: dict[str, Any],
) -> dict[str, str]:
    """Read connector types for the snapshot's sources in the owning project."""
    connection_ids = {
        UUID(str(source["project_connection_id"]))
        for source in snapshot.get("data_sources") or []
        if source.get("project_connection_id")
    }
    if not connection_ids:
        return {}
    return {
        str(connection_id): connector
        for connection_id, connector in (await db.execute(
            select(ProjectConnection.id, ProjectConnection.connection_type).where(
                ProjectConnection.project_id == project_id,
                ProjectConnection.id.in_(connection_ids),
            )
        )).all()
    }


def index_snapshot_rows(
    snapshot: dict[str, Any], family: str
) -> dict[str, dict[str, Any]]:
    """Index a snapshot family's rows by string id."""
    out: dict[str, dict[str, Any]] = {}
    for row in snapshot.get(family, []) or []:
        if isinstance(row, dict) and row.get("id"):
            out[str(row["id"])] = row
    return out


def snapshot_definition_value(snapshot_row: dict[str, Any], column: Any) -> Any:
    """Read one definition field, using only the snapshot and ORM defaults."""
    if column.name in snapshot_row:
        value = snapshot_row[column.name]
    elif column.default is not None and column.default.is_scalar:
        value = column.default.arg
    else:
        value = None
    if value is None and not column.nullable:
        raise SnapshotValueError(
            f"{column.table.name}.{column.name}: required snapshot field is missing or null."
        )
    return coerce_snapshot_column(value, column)


def build_served_row(
    orm_cls: type,
    snapshot_row: dict[str, Any],
    live_row: Any,
    *,
    governance_fields: tuple[str, ...],
    identity_fields: tuple[str, ...],
) -> Any:
    """Build a detached ORM instance: snapshot definition + live governance.

    Definition fields come from ``snapshot_row`` (the deployed authority);
    governance/lifecycle and identity fields come from ``live_row``.

    A definition column absent from a legacy snapshot uses its scalar ORM
    default, or None for a nullable field with no scalar default. An explicit
    null is only valid for a nullable field.

    ``live_row`` is always a real row. Both families resolve against the LIVE row
    set, so there is no "snapshot orphan" case here. Do not add one by making
    this tolerate ``live_row=None``: a row with no live counterpart also has no
    live governance, and silently sourcing governance from the snapshot lets a
    delete undo a deprecation (see the reverted-orphan note in
    ``named_set_deploy_resolver`` and Bug-8711 — the membership gap; the number
    is Bug-8711 on this branch, recorded as "AKA source Bug-8753", and main's
    own Bug-8753 is an unrelated query-router miss-reason issue).
    """
    served = orm_cls()
    for column in orm_cls.__table__.columns:
        name = column.name
        if name in governance_fields or name in identity_fields:
            setattr(served, name, getattr(live_row, name, None))
        else:
            setattr(served, name, snapshot_definition_value(snapshot_row, column))
    return served
