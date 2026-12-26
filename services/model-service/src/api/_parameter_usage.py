"""Protect model parameter identities used by persisted definitions."""
from __future__ import annotations

from fastapi import HTTPException
from sqlalchemy import select
from sqlglot.errors import TokenError

from shared.db.models import KPI, ModelParameter, NamedSet, Persona, SavedQuery
from shared.named_set_publication import DYNAMIC_BUILDER_TYPES
from shared.saved_query import recorded_list_query
from shared.semantic.named_set_binding import extract_named_set_references
from shared.semantic.parameter_placeholders import placeholder_spans
from src.auth.middleware import CurrentUser


def _uses_parameter(sql: str | None, name: str) -> bool:
    if not sql or "@" not in sql:
        return False
    try:
        return any(ref.lower() == name for _, _, ref in placeholder_spans(sql, "postgres"))
    except TokenError:
        # An untokenizable draft cannot be served by the SQL parameter binder.
        return False


async def assert_parameter_unused(
    db, parameter: ModelParameter, current_user: CurrentUser, *, action: str,
) -> None:
    """Check current definitions under the model definition lock.

    Published definitions and parameters are pinned together in their own
    snapshot. External SQL and client settings are outside this catalogue.
    """
    model_id = parameter.model_id
    name = "@" + parameter.name.lstrip("@").lower()
    references: set[str] = set()

    lists = (await db.execute(
        select(NamedSet.name, NamedSet.expression, NamedSet.builder_definition)
        .where(NamedSet.model_id == model_id)
    )).all()
    for list_name, expression, definition in lists:
        if not isinstance(definition, dict):
            continue
        builder_type = definition.get("type")
        if not isinstance(builder_type, str) or builder_type not in DYNAMIC_BUILDER_TYPES:
            continue
        recorded = recorded_list_query(definition, definition.get("refresh_context"))
        authored = extract_named_set_references(
            expression=expression, builder_definition=definition,
        ).raw_sql
        if _uses_parameter(recorded, name) or _uses_parameter(authored, name):
            references.add(f"named list '{list_name}'")

    personas = (await db.execute(
        select(Persona.name, Persona.default_filters).where(Persona.model_id == model_id)
    )).all()
    for persona_name, filters in personas:
        if isinstance(filters, dict) and any(key.lower() == name for key in filters):
            references.add(f"persona '{persona_name}'")

    kpis = (await db.execute(
        select(KPI.name, KPI.business_definition).where(KPI.model_id == model_id)
    )).all()
    for kpi_name, definition in kpis:
        filters = definition.get("filters") if isinstance(definition, dict) else None
        if isinstance(filters, list) and any(
            isinstance(item, dict)
            and item.get("mode") == "parameter"
            and str(item.get("parameter_name") or "").lower() == name
            for item in filters
        ):
            references.add(f"KPI '{kpi_name}'")

    queries = (await db.execute(
        select(SavedQuery.name, SavedQuery.query_text, SavedQuery.created_by)
        .where(SavedQuery.model_id == model_id, SavedQuery.query_type == "sql")
    )).all()
    identity = current_user.email or current_user.user_id
    for query_name, sql, owner in queries:
        if _uses_parameter(sql, name):
            # Model authorship alone does not grant access to query titles.
            label = f"saved query '{query_name}'" if owner == identity else "a saved query owned by another user"
            references.add(label)

    if references:
        raise HTTPException(
            status_code=409,
            detail=(
                f"Cannot {action} parameter '{parameter.name}'. It is used by "
                f"{', '.join(sorted(references))}. Remove those references first."
            ),
        )
