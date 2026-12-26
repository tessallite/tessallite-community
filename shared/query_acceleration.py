"""Per-answer acceleration classification shared by execution and query logs."""

# Routes served by a ready table rather than the source.
ACCELERATED_ROUTE_TYPES: tuple[str, ...] = ("aggregate", "pocket", "named_query")
CACHE_HIT_STATUS = "cache_hit"


def line_acceleration(route_type: str | None, cache_status: str | None) -> str:
    """Per-line outcome shown in the query log: ``cache``, ``hit`` or ``miss``."""
    if cache_status == CACHE_HIT_STATUS:
        return "cache"
    return "hit" if route_type in ACCELERATED_ROUTE_TYPES else "miss"


def composite_acceleration(operand_outcomes: list[str]) -> str | None:
    """A composite line is ``hit`` when every operand line was served without
    the source (accelerated or re-served), ``miss`` when none was, else
    ``partial``. ``None`` when no operand line is recorded."""
    if not operand_outcomes:
        return None
    served = sum(1 for outcome in operand_outcomes if outcome != "miss")
    if served == len(operand_outcomes):
        return "hit"
    return "miss" if served == 0 else "partial"
