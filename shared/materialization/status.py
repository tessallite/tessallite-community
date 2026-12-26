"""One status vocabulary for aggregates, pockets and Named Query results (Lane 5).

Owner option C: each family keeps its own build and refresh process; they share these
words and one sweep. Pockets and Named Query results already used them; aggregates
moved from ``active`` to ``fresh``. ``disabled`` (a modeller switched serving off) and
``invalid`` (the definition no longer binds) exist only for aggregates today.
"""
from __future__ import annotations

PENDING = "pending"            # defined, not built yet (or rebuilding after a flip)
FRESH = "fresh"                # built and servable
STALE = "stale"                # built, needs a refresh before it is servable
INVALIDATING = "invalidating"  # a refresh is replacing the physical table
FAILED = "failed"              # the last build failed
INVALID = "invalid"            # the definition no longer binds to the model
AWAITING_REVIEW = "awaiting_review"  # AI proposal without a materialisation
DISABLED = "disabled"          # switched off: by the modeller, or (with a reason) because it does not fit the model
RETIRED = "retired"            # removed; its table is dropped

#: the only status a serve-time matcher admits.
SERVABLE = FRESH

ALL: frozenset[str] = frozenset(
    {PENDING, FRESH, STALE, INVALIDATING, FAILED, INVALID, AWAITING_REVIEW, DISABLED, RETIRED}
)


def disabled_for_not_fitting(status: str | None, invalid_reason: str | None) -> bool:
    """True for an aggregate the product switched off because it does not fit
    the model (``disabled`` with a recorded reason).

    Such an aggregate is defective or holds a stale definition. The optimiser
    ignores it: it covers nothing, so it never stands in for an aggregate that
    could be built, and it leaves as an unused aggregate by the normal
    lifecycle. ``disabled`` with no reason is the modeller's own switch.
    """
    return status == DISABLED and bool(invalid_reason)


def covers_a_grain(status: str | None, invalid_reason: str | None) -> bool:
    """Whether the optimiser should avoid proposing the same aggregate.

    Fresh aggregates and definitions held by the modeller prevent a duplicate.
    A modeller hold applies before the first build and provides no serving
    capacity. A product-disabled definition leaves the optimizer free to build
    a replacement.
    """
    return status == FRESH or (status == DISABLED and not invalid_reason)


def covers_a_grain_clause(status_column, invalid_reason_column):
    """SQL form of :func:`covers_a_grain`, for a query over aggregates."""
    from sqlalchemy import and_, func, or_

    return or_(
        status_column == FRESH,
        and_(
            status_column == DISABLED,
            func.coalesce(invalid_reason_column, "") == "",
        ),
    )


def disabled_for_not_fitting_clause(status_column, invalid_reason_column):
    """SQL form of :func:`disabled_for_not_fitting`."""
    from sqlalchemy import and_, func

    return and_(
        status_column == DISABLED,
        func.coalesce(invalid_reason_column, "") != "",
    )
