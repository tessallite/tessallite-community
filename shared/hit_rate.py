"""The single, defensible hit-rate formula (F-030-05 / Bug-9134).

Model Health (``api/metrics.py``) and Usage Analytics (``api/analytics.py``)
were computing two DIFFERENT acceleration numbers for the same model:

- Model Health divided by an ELIGIBLE denominator that excluded structurally
  unacceleratable ``raw`` detail-row queries (Bug-8180).
- Usage Analytics divided by ALL success rows, including ``raw`` — so the two
  tabs showed two different percentages and the product steering metric could
  not be defended.

This module is the one place that defines eligibility and the rate, so both
read aggregations agree by construction.

The contract (``architecture_cross-cutting-contracts.md``, "Observability and
audit definitions"): the hit rate is
``(aggregate + pocket + Named Query serves) / eligible governed queries``.
Owner decision 2026-09-30 (Bug-9412): a live materialised Named Query serve
counts as acceleration in the MODEL STATISTICS only. This number is a
display statistic; no lifecycle, refresh, retirement or eviction decision may
be based on it (those use each aggregate's own ``hit_count`` /
``estimated_hit_rate``, maintained by the query router). A guard test keeps
the scheduler, optimizer and query router from importing this module. A result-cache
re-serve is NOT a new acceleration event (excluded at the query layer, keyed on
``cache_status='cache_hit'``); a ``raw`` force-route detail query cannot be
served by a pre-aggregate (there is nothing to aggregate) and is excluded from
the denominator so a rise in detail traffic is not misread as declining
coverage.
"""
from __future__ import annotations

from shared.query_log_client_kinds import INTERNAL_SPLIT_PROTOCOL, KPI_METADATA_ROUTE
from shared.fingerprint_saving import DISCOVERY_PROTOCOL

# Re-export presentation helpers for existing statistics and log consumers.
from shared.query_acceleration import (  # noqa: F401
    ACCELERATED_ROUTE_TYPES, CACHE_HIT_STATUS, composite_acceleration, line_acceleration,
)

# ``route_type='raw'`` is emitted only when a caller set ``force_route='raw'``
# for an ungrouped detail-row result. A pre-aggregated aggregate/pocket table
# cannot serve that shape, so it is not an acceleratable "miss" and must be
# excluded from the hit-rate denominator (F-102-06 / Bug-8180).
UNACCELERATABLE_ROUTE_TYPES: tuple[str, ...] = ("raw",)


def eligible_hit_rate(
    *,
    aggregate_hits: int,
    pocket_hits: int,
    total_queries: int,
    unacceleratable_queries: int,
    named_query_hits: int = 0,
) -> float:
    """Fraction (0..1) of ELIGIBLE governed queries served by an aggregate,
    pocket or materialised Named Query.

    ``total_queries`` counts every governed query (live + cache re-serves); the
    caller has already excluded cache re-serves from ``aggregate_hits`` /
    ``pocket_hits``. ``unacceleratable_queries`` is the ``raw`` subset removed
    from the denominator. Returns ``0.0`` when the eligible denominator is empty.
    """
    eligible = total_queries - unacceleratable_queries
    if eligible <= 0:
        return 0.0
    return (aggregate_hits + pocket_hits + named_query_hits) / eligible


# A composite answer is logged as one parent line (route_type "composite")
# plus one line per operand, each operand line carrying ``parent_log_id``.
# The operand lines carry the real routes, so the parent line is left out of
# statistics when the linked operands carry the observations. Internal SQL
# split parts are different: their unlinked parent remains the one request.
COMPOSITE_ROUTE_TYPE = "composite"
STATISTICS_EXCLUDED_ROUTE_TYPES: tuple[str, ...] = ("introspect", KPI_METADATA_ROUTE)


def exclude_linked_composite_parents(query_log):
    """Count linked operands or an internal SQL request, without its summary twice."""
    from sqlalchemy import and_, select
    from sqlalchemy.orm import aliased

    operand = aliased(query_log)
    has_operands = select(operand.id).where(
        operand.parent_log_id == query_log.id,
    ).exists()
    return ~and_(query_log.route_type == COMPOSITE_ROUTE_TYPE, has_operands)


def query_statistics_filters(query_log):
    """Use the same observation population on each user-facing statistics screen."""
    return (
        query_log.route_type.not_in(STATISTICS_EXCLUDED_ROUTE_TYPES),
        exclude_linked_composite_parents(query_log),
        query_log.protocol.is_distinct_from(DISCOVERY_PROTOCOL),
        query_log.protocol.is_distinct_from(INTERNAL_SPLIT_PROTOCOL),
    )
