"""Field compatibility of a bound query against its deployed version (Bug-10470: split out of ``routes``)."""
from __future__ import annotations

import asyncio
import contextvars
import uuid
from types import SimpleNamespace
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from shared.db.models import Dimension
from shared.db.models import Join
from shared.db.models import Measure
from shared.db.models import Model
from shared.db.models import ModelColumn
from shared.db.models import ModelTable
from shared.db.models import ModelVersion
from shared.db.models import UserDefinedAttribute
from shared.deploy_resolver_core import coerce_snapshot_column
from shared.semantic.field_compatibility import HIDDEN_FIELD_UNAVAILABLE
from shared.semantic.field_compatibility import MANY_TO_MANY_UNSUPPORTED
from shared.semantic.field_compatibility import MODEL_ROW_FAMILIES
from shared.semantic.field_compatibility import deployed_model_rows
from shared.semantic.field_compatibility import evaluate_field_compatibility
from src.api.query_contracts import DeployedSnapshotConflict, FieldCompatibilityFeedback
from src.api.query_contracts import FieldCompatibilityIssueResponse
from src.ir.logical_query import BoundQuery
from src.parsing.sql_parser import GroupByError
from src.parsing.sql_parser import SyntaxErrorInSQL


def _uuid_or_none(value: Any) -> uuid.UUID | None:
    if isinstance(value, uuid.UUID):
        return value
    try:
        return uuid.UUID(str(value))
    except (TypeError, ValueError, AttributeError):
        return None


# The ORM row each deployed-snapshot family serialises, in MODEL_ROW_FAMILIES order.
_FAMILY_MODELS: dict[str, type] = {
    "measures": Measure,
    "dimensions": Dimension,
    "tables": ModelTable,
    "columns": ModelColumn,
    "joins": Join,
    "user_defined_attributes": UserDefinedAttribute,
}


def _snapshot_rows(snapshot: dict[str, Any], key: str) -> list[Any]:
    """Snapshot rows of one family, each ORM field typed by its declared column.

    The column's type decides, never the string's shape (Bug-13111): a name
    that looks like a UUID stays text and a misfitting id raises
    ``SnapshotValueError``. Keys that are not ORM columns keep the value the
    snapshot wrote.
    """
    columns = _FAMILY_MODELS[key].__table__.columns
    return [
        SimpleNamespace(**{
            name: coerce_snapshot_column(value, columns[name]) if name in columns else value
            for name, value in row.items()
        })
        for row in (snapshot.get(key, []) or [])
        if isinstance(row, dict)
    ]


def _field_name(field_obj: Any | None) -> str | None:
    if field_obj is None:
        return None
    return getattr(field_obj, "name", None) or getattr(field_obj, "display_name", None)


def _not_analyzed_field_compatibility() -> FieldCompatibilityFeedback:
    return FieldCompatibilityFeedback(
        status="not_analyzed",
        issues=[
            FieldCompatibilityIssueResponse(
                code=SEMANTIC_COMPATIBILITY_NOT_ANALYZED,
                severity="warning",
                message=(
                    "This query uses advanced SQL that cannot be verified for "
                    "field compatibility before execution."
                ),
            )
        ],
    )


# Request-scoped memo. A request that runs many permission-only preparations for
# one caller (the recent-receipts listing) sets a dict here; everywhere else it
# is None and nothing is reused. It holds deployed-version field-compatibility
# metadata and authorize-only operand preparations. Deliberately not
# process-wide: saved snapshots can be repaired by migrations, and live
# persona/security state must be re-read by every request.
request_preparation_memo: contextvars.ContextVar[dict[Any, Any] | None] = (
    contextvars.ContextVar("request_preparation_memo", default=None)
)
_ModelRows = tuple[list[Any], list[Any], list[Any], list[Any], list[Any], list[Any]]


async def _load_field_compatibility_metadata(
    model_id: Any,
    deployed_version_id: Any,
    db: AsyncSession,
) -> _ModelRows:
    memo = request_preparation_memo.get()
    if memo is None:
        return await _read_field_compatibility_metadata(model_id, deployed_version_id, db)
    key = ("field_compatibility", str(model_id), str(deployed_version_id))
    if key not in memo:
        # Concurrent preparations in the same request share one in-flight load.
        memo[key] = asyncio.ensure_future(
            _read_field_compatibility_metadata(model_id, deployed_version_id, db)
        )
    return tuple(list(part) for part in await memo[key])  # type: ignore[return-value]


async def _read_field_compatibility_metadata(
    model_id: Any,
    deployed_version_id: Any,
    db: AsyncSession,
) -> _ModelRows:
    """The model definition field compatibility is evaluated over.

    A deployed model is read from its deployed version and from nothing else;
    when that version cannot be read the request is refused rather than
    answered from draft rows. A model that was never deployed is read from its
    draft rows. Aggregates and pockets are not read: they change how fast a
    query is answered, never whether it is valid (Bug-10957).
    """
    if deployed_version_id is not None:
        version_id = _uuid_or_none(deployed_version_id)
        version = await db.get(ModelVersion, version_id) if version_id is not None else None
        rows = deployed_model_rows(getattr(version, "snapshot_json", None))
        if rows is None:
            raise DeployedSnapshotConflict()
        return tuple(  # type: ignore[return-value]
            _snapshot_rows(rows, family) for family in MODEL_ROW_FAMILIES
        )

    measures = (
        await db.execute(select(Measure).where(Measure.model_id == model_id))
    ).scalars().all()
    dimensions = (
        await db.execute(select(Dimension).where(Dimension.model_id == model_id))
    ).scalars().all()
    tables = (
        await db.execute(select(ModelTable).where(ModelTable.model_id == model_id))
    ).scalars().all()
    columns = (
        await db.execute(
            select(ModelColumn)
            .join(ModelTable, ModelColumn.model_table_id == ModelTable.id)
            .where(ModelTable.model_id == model_id)
        )
    ).scalars().all()
    joins = (
        await db.execute(select(Join).where(Join.model_id == model_id))
    ).scalars().all()
    user_defined_attributes = (
        await db.execute(
            select(UserDefinedAttribute)
            .where(UserDefinedAttribute.model_id == model_id)
        )
    ).scalars().all()
    return (
        list(measures),
        list(dimensions),
        list(tables),
        list(columns),
        list(joins),
        list(user_defined_attributes),
    )


async def _evaluate_bound_field_compatibility(
    bound: BoundQuery,
    db: AsyncSession,
    *,
    include_hidden: bool,
    exact_source_group: bool = False,
) -> FieldCompatibilityFeedback | None:
    """Whether the measures and dimensions the binder resolved can be combined.

    Which fields the caller may use was decided by binding over the caller's
    persona model, before this runs; nothing here decides it again. Under a
    persona the dimensions suggested as alternatives are taken from that same
    bound surface (``BoundQuery.persona_dimension_surface``).
    """
    logical_query = bound.logical_query
    if getattr(logical_query, "has_complex_sql", False):
        return _not_analyzed_field_compatibility()

    # Bug-5382: SELECT * (whole-model expansion) must never 422 on
    # field-compatibility.  Semi-additive / non-additive measures with
    # narrow compatible-dimension sets fire NO_JOIN_PATH for dimensions
    # that have no path to their table.  This is informational for
    # discovery UIs but must NOT block execution — the source path
    # handles star expansion correctly by projecting all physical columns.
    if getattr(logical_query, "select_star", False):
        return None

    selected_measures = [
        m for m in (getattr(bound, "resolved_measures", None) or [])
        if _uuid_or_none(getattr(m, "id", None)) is not None
    ]
    selected_dimensions = [
        d for d in (getattr(bound, "resolved_dimensions", None) or [])
        if _uuid_or_none(getattr(d, "id", None)) is not None
    ]
    if not selected_measures or not selected_dimensions:
        if getattr(bound, "has_passthrough_expressions", False):
            return _not_analyzed_field_compatibility()
        return None

    (
        measures,
        dimensions,
        tables,
        columns,
        joins,
        user_defined_attributes,
    ) = await _load_field_compatibility_metadata(
        bound.model.id,
        getattr(bound.model, "deployed_version_id", None),
        db,
    )
    from src.semantic.group_dimensions import selected_group_columns

    # A group that reaches a dimension table through a dimension alias is
    # checked against that alias, as the source query is.
    columns = selected_group_columns(bound, columns)

    known_measure_ids = {
        measure_id for measure in measures
        if (measure_id := _uuid_or_none(getattr(measure, "id", None))) is not None
    }
    known_dimension_ids = {
        dimension_id for dimension in dimensions
        if (dimension_id := _uuid_or_none(getattr(dimension, "id", None))) is not None
    }
    measure_by_id = {
        measure_id: measure for measure in selected_measures
        if (measure_id := _uuid_or_none(getattr(measure, "id", None))) is not None
        and measure_id in known_measure_ids
    }
    dimension_by_id = {
        dimension_id: dimension for dimension in selected_dimensions
        if (dimension_id := _uuid_or_none(getattr(dimension, "id", None))) is not None
        and dimension_id in known_dimension_ids
    }
    has_unanalyzed_semantic_field = (
        len(measure_by_id) != len(selected_measures)
        or len(dimension_by_id) != len(selected_dimensions)
    )
    selected_measure_ids = list(measure_by_id)
    selected_dimension_ids = list(dimension_by_id)
    if not selected_measure_ids or not selected_dimension_ids:
        return _not_analyzed_field_compatibility() if has_unanalyzed_semantic_field else None

    # The selected dimensions were resolved by binding, so they are part of
    # the model this evaluation sees whatever the surface holds.
    persona_dimension_surface = getattr(bound, "persona_dimension_surface", None)
    surface_dimension_ids = (
        None
        if persona_dimension_surface is None
        else {
            dimension_id for value in persona_dimension_surface
            if (dimension_id := _uuid_or_none(value)) is not None
        } | set(selected_dimension_ids)
    )
    result = evaluate_field_compatibility(
        model_id=coerce_snapshot_column(bound.model.id, Model.__table__.columns["id"]),
        version_id=_uuid_or_none(getattr(bound.model, "deployed_version_id", None)),
        measures=measures,
        dimensions=dimensions,
        tables=tables,
        columns=columns,
        joins=joins,
        user_defined_attributes=user_defined_attributes,
        surface_dimension_ids=surface_dimension_ids,
        include_hidden=include_hidden,
        selected_measure_ids=selected_measure_ids,
        selected_dimension_ids=selected_dimension_ids,
    )

    issues: list[FieldCompatibilityIssueResponse] = []
    for measure_id in selected_measure_ids:
        entry = result.measures.get(measure_id)
        if entry is None:
            continue
        for dimension_id in selected_dimension_ids:
            issue = entry.incompatible_dimensions.get(dimension_id)
            if issue is None:
                continue
            # Bug-5456 / Bug-11708: binding decides hidden fields. A hidden
            # field reaches ``bound.resolved_dimensions`` only when the
            # persona's scope includes hidden columns (otherwise the binder
            # refused the query), so a HIDDEN_FIELD_UNAVAILABLE issue computed
            # from the request flag must not gate execution.
            if issue.code == HIDDEN_FIELD_UNAVAILABLE:
                continue
            # The selected multi-fact source renderer now preserves physical
            # measure rows across multiplying joins. This consumer no longer
            # uses the flat aggregation which this one diagnostic prohibits.
            # Other routes retain the guard; missing/ambiguous paths and
            # unresolved dependencies remain errors.
            if exact_source_group and issue.code == MANY_TO_MANY_UNSUPPORTED:
                continue
            issues.append(
                FieldCompatibilityIssueResponse(
                    code=issue.code,
                    severity=getattr(issue, "severity", "error"),
                    measure_name=_field_name(measure_by_id.get(measure_id)) or entry.name,
                    dimension_name=_field_name(dimension_by_id.get(dimension_id)),
                    message=issue.message,
                    compatible_dimension_names=issue.compatible_dimension_names,
                )
            )

    if not issues:
        return (
            _not_analyzed_field_compatibility()
            if has_unanalyzed_semantic_field
            else None
        )
    status_value = (
        "incompatible"
        if any(issue.severity == "error" for issue in issues)
        else "compatible"
    )
    return FieldCompatibilityFeedback(status=status_value, issues=issues)



def _compatibility_error_detail(
    feedback: FieldCompatibilityFeedback,
) -> dict[str, Any]:
    messages = [issue.message for issue in feedback.issues if issue.severity == "error"]
    return {
        "message": messages[0] if messages else "Field compatibility could not be verified.",
        "error_type": "field_compatibility",
        "field_compatibility": feedback.model_dump(),
    }


def _compatibility_warning_messages(
    feedback: FieldCompatibilityFeedback | None,
) -> list[str]:
    if feedback is None:
        return []
    return [
        issue.message
        for issue in feedback.issues
        if issue.severity == "warning"
    ]


def _client_parse_error_detail(exc: BaseException) -> str | dict[str, str]:
    """F-003-15: typed 400 body for GROUP BY / syntax; generic otherwise."""
    if isinstance(exc, GroupByError):
        return {"message": str(exc), "error_type": "group_by_error"}
    if isinstance(exc, SyntaxErrorInSQL):
        return {"message": str(exc), "error_type": "syntax_error"}
    return "Parse failed"


SEMANTIC_COMPATIBILITY_NOT_ANALYZED = "SEMANTIC_COMPATIBILITY_NOT_ANALYZED"
