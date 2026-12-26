"""Model-health finding: a stored Named Query that names a time comparison.

A time comparison is calculated from the model's periods when a report is
read, so a stored copy of a Named Query cannot hold one: the query router
refuses to build the copy and the Named Query is answered from the model
each time (Bug-11016). The modeller is told which stored Named Query names
which time-comparison measure.

Which measures a definition names is decided by the query router, the owner
of binding: the definition is sent to its ``/validate`` endpoint with the
caller's own bearer and the bound measure list is read from the answer. The
definition's text is not inspected here.
"""
from __future__ import annotations

import logging
from uuid import UUID

from sqlalchemy import select

from shared.db.models import Measure, NamedQuery, NamedQueryArtifact

log = logging.getLogger(__name__)


async def stored_named_query_findings(
    db, model_id: UUID, *, bearer: str | None,
) -> list[tuple[UUID, str, str]]:
    """``(measure id, measure name, reason)`` per stored Named Query and
    time-comparison measure it names. Empty without a bearer."""
    from src.api.named_queries import RouterUnavailableError, _validate_via_router

    if not bearer:
        return []
    variants = {
        name.lower(): (measure_id, name)
        for measure_id, name in (await db.execute(
            select(Measure.id, Measure.name).where(
                Measure.model_id == model_id, Measure.variant_kind.is_not(None),
            )
        )).all()
    }
    if not variants:
        return []
    stored = (await db.execute(
        select(NamedQuery.name, NamedQuery.definition_sql)
        .join(NamedQueryArtifact, NamedQueryArtifact.named_query_id == NamedQuery.id)
        .where(NamedQuery.model_id == model_id, NamedQueryArtifact.retired_at.is_(None))
        .distinct()
        .order_by(NamedQuery.name)
    )).all()
    findings: list[tuple[UUID, str, str]] = []
    for query_name, definition_sql in stored:
        try:
            bound = await _validate_via_router(model_id, definition_sql, bearer)
        except (RouterUnavailableError, ValueError) as exc:
            # A definition that no longer binds is reported by its own check.
            log.warning(
                "Stored Named Query %r of model %s was not checked for time "
                "comparisons: %s", query_name, model_id, exc,
            )
            continue
        for bound_name in bound.get("requested_measures") or []:
            variant = variants.get(str(bound_name).lower())
            if variant is None:
                continue
            findings.append((
                variant[0], variant[1],
                f"Named Query '{query_name}' has a stored copy and names the "
                f"time-comparison measure '{variant[1]}'. A time comparison is "
                "calculated from the model's periods when a report is read, so "
                "the stored copy cannot hold it: its refresh is refused and the "
                "Named Query is answered from the model each time. Remove the "
                "measure from the definition, or stop storing this Named Query.",
            ))
    return findings
