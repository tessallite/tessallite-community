"""Record the build bindings a real aggregate build records, for seeded rows.

Every aggregate build (creation, full and incremental refresh) records where
its table lives and which database its rows were read from, and the serving
guard refuses an aggregate without them. Suites that seed a materialised
aggregate row directly call this so the row carries the same bindings a build
would have written, captured through the same shared helpers.
"""
from __future__ import annotations

from typing import Any

from shared.artifact_target_binding import (
    apply_source_build_binding,
    apply_target_build_binding,
    current_source_build_binding,
    current_target_build_binding,
)
from shared.db.models import AggregateDefinition


async def record_aggregate_build_bindings(db: Any, aggregate_id: Any) -> None:
    """Write the live storage and source bindings onto a seeded aggregate row.

    The caller commits. Fails when either binding cannot be resolved, because a
    seeded aggregate without them would never serve.
    """
    aggregate = await db.get(AggregateDefinition, aggregate_id)
    target = await current_target_build_binding(db, aggregate.target_id, system_session=db)
    source = await current_source_build_binding(db, aggregate.model_id, system_session=db)
    if target is None or source is None:
        raise AssertionError(
            f"aggregate {aggregate_id}: the fixture's target or source binding "
            "could not be resolved"
        )
    apply_target_build_binding(aggregate, target)
    apply_source_build_binding(aggregate, source)
