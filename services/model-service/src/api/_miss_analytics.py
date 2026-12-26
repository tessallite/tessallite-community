"""Windowed analytics from the miss owner's execution evidence."""
from datetime import datetime
from uuid import UUID

from sqlalchemy import and_, select

from shared.db.models import QueryLog, QueryMissLog
from shared.fingerprint_saving import executed_route_filters
from shared.miss_reason_taxonomy import current_demand_history_sql


def windowed_miss_runs(model_id: UUID, since: datetime):
    """Return the miss dimensions and measures for each eligible source execution."""
    return (
        select(
            QueryLog.id.label("query_id"), QueryLog.created_at.label("occurred_at"),
            QueryMissLog.id.label("miss_id"), QueryMissLog.query_fingerprint,
            QueryMissLog.requested_grain, QueryMissLog.requested_measures,
        )
        .join(QueryMissLog, and_(
            QueryMissLog.model_id == QueryLog.model_id,
            QueryMissLog.query_fingerprint == QueryLog.query_fingerprint,
            QueryMissLog.persona_id.is_not_distinct_from(QueryLog.persona_id),
        ))
        .where(
            QueryLog.model_id == model_id,
            QueryLog.created_at >= since,
            QueryLog.status == "success",
            QueryLog.route_type == "source",
            current_demand_history_sql(),
            *executed_route_filters(),
        )
    )
