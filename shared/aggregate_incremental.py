"""Rules for rebuilding an aggregate's recent buckets from an append-only source.

The refresh replaces every bucket from the window start onward and rebuilds the
NULL bucket on every run. Buckets before the window are kept. This is sound
when existing source rows are immutable, rows are never deleted, and new
partition values arrive within the configured lookback or are NULL. A row
moved out of a sealed bucket, an edit below the window or a late insert before
the window cannot be detected from the current source and aggregate alone
without a full comparison.

The refresh policy must explicitly declare the append-only contract. The
scheduler uses these helpers to bind both sides of the replacement to the same
watermark column, derive the window from the previous successful run's start,
and render one UTC timestamp for both statements. If a required precondition
cannot be established, the caller uses a full refresh.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from math import ceil
from typing import Any, Iterable, Optional

from shared.connector_qualify import is_date_anchor_type

__all__ = [
    "APPEND_ONLY_POLICY_ATTR",
    "DEFAULT_LOOKBACK_DAYS",
    "WindowAnchor",
    "policy_declares_append_only",
    "periodic_full_rebuild_due",
    "build_watermark_predicate",
    "build_window_expression",
    "is_temporal_watermark_type",
    "is_source_clock_safe_watermark_type",
    "resolve_delete_grain",
    "resolve_incremental_column",
    "includes_full_refresh_statistics",
    "resolve_window_anchor",
    "resolve_window_start",
    "window_elapsed_seconds",
]

# The persisted ``AggregateRefreshPolicy`` attribute declaring that its source
# partition is append-only. ``getattr(..., False)`` keeps pre-migration objects
# and older imported bundles fail-closed.
APPEND_ONLY_POLICY_ATTR = "incremental_append_only"

# ``AggregateRefreshPolicy.incremental_lookback`` is nullable; this is the
# cushion applied when the policy declares none. Matches the job's historical
# default and the UI's initial value.
DEFAULT_LOOKBACK_DAYS = 1


@dataclass(frozen=True)
class WindowAnchor:
    """Where the delta window is anchored, and which field supplied it."""

    anchor: datetime
    field: str


def policy_declares_append_only(policy: Any) -> bool:
    """True when the refresh policy DECLARES its partition column append-only.

    See the module docstring for why this declaration is the only sound basis
    for a range DELETE/INSERT. ``None`` (no policy row at all) is refused for
    the same reason a missing or legacy declaration is.
    """
    if policy is None:
        return False
    # Refresh-policy rows can come from older manifests, direct ORM writes, or
    # untyped import payloads. Only the exact persisted contract is eligible:
    # incremental mode, a real column name, and the canonical boolean True.
    if getattr(policy, "refresh_mode", None) != "incremental":
        return False
    column = getattr(policy, "incremental_column", None)
    if not isinstance(column, str) or not column.strip():
        return False
    value = getattr(policy, APPEND_ONLY_POLICY_ATTR, False)
    return type(value) is bool and value is True


def periodic_full_rebuild_due(
    policy: Any,
    last_full_refresh_at: Optional[datetime],
    now: Optional[datetime] = None,
) -> bool:
    """Return whether an append-only policy must be corrected by a full build.

    ``None`` means the user did not request periodic correction. Once a cadence
    is configured, absence of a prior completed full build fails safe by making
    the first run full. Naive persisted timestamps are interpreted as UTC, like
    the existing incremental-window anchors.
    """
    raw_interval = getattr(policy, "full_rebuild_interval_days", None)
    if raw_interval is None:
        return False
    try:
        interval_days = int(raw_interval)
    except (TypeError, ValueError):
        return True
    if interval_days < 1 or last_full_refresh_at is None:
        return True

    reference = now or datetime.now(timezone.utc)
    if reference.tzinfo is None:
        reference = reference.replace(tzinfo=timezone.utc)
    completed = last_full_refresh_at
    if completed.tzinfo is None:
        completed = completed.replace(tzinfo=timezone.utc)
    return completed <= reference - timedelta(days=interval_days)


def is_temporal_watermark_type(data_type: Any) -> bool:
    """Return whether the metadata describes a date or timestamp column.

    Text and integer date keys do not have timestamp comparison semantics. The
    source-clock check separately requires a timezone-aware timestamp.
    """
    return is_date_anchor_type(_normalise_watermark_type(data_type))


def is_source_clock_safe_watermark_type(data_type: Any) -> bool:
    """Return whether a watermark can be compared without a clock convention.

    ``timestamp without time zone`` values are source-local wall-clock values,
    and ``date`` values carry a source-local calendar whose midnight may differ
    from scheduler UTC. Without persisted source calendar/timezone metadata,
    aggregate incremental must fail closed for both. Timezone-aware timestamps
    carry their source instant explicitly.
    """
    return _watermark_type_class(data_type) == "timestamptz"


def _normalise_watermark_type(data_type: Any) -> str:
    """Normalize metadata whitespace/case before temporal classification."""
    return " ".join(str(data_type or "").strip().lower().split())


def _watermark_type_class(data_type: Any) -> str | None:
    """Return the one temporal class the renderer can safely emit.

    Keep this classifier shared by admission and rendering. Connector-native
    spellings not listed here intentionally fail closed to full refresh; in
    particular, Snowflake's ``timestamp_tz`` remains a correctness-safe
    fallback until its metadata normalization is proven.
    """
    normalised = _normalise_watermark_type(data_type)
    if normalised in {
        "timestamptz",
        "timestamp with time zone",
    }:
        return "timestamptz"
    if normalised.startswith("timestamp(") and normalised.endswith(") with time zone"):
        precision = normalised[len("timestamp(") : -len(") with time zone")]
        if precision.isdigit():
            try:
                precision_value = int(precision)
            except ValueError:
                return None
            if 0 <= precision_value <= 6:
                return "timestamptz"
    return None


def window_elapsed_seconds(
    window_start: datetime, now: Optional[datetime] = None
) -> Optional[int]:
    """Return the elapsed seconds rounded up, or None for a future window.

    A window that does not start in the past cannot safely bound the refresh.
    The caller uses a full rebuild in that case.
    """
    if window_start.tzinfo is None:
        window_start = window_start.replace(tzinfo=timezone.utc)
    reference = now or datetime.now(timezone.utc)
    if reference.tzinfo is None:
        reference = reference.replace(tzinfo=timezone.utc)
    elapsed = ceil((reference - window_start).total_seconds())
    if elapsed < 1:
        return None
    return elapsed


def build_window_expression(watermark: datetime, watermark_data_type: str) -> str:
    """Render a typed UTC timestamp literal shared by both statements.

    A fixed instant keeps DELETE and INSERT on the same boundary even if they
    execute in different transactions. Refuse columns that do not carry a
    timezone-aware instant.
    """
    if not is_source_clock_safe_watermark_type(watermark_data_type):
        raise ValueError(
            "incremental watermark requires a timezone-aware timestamp; "
            "naive source-local timestamps and DATE values have no durable "
            "source-clock/calendar convention"
        )
    if watermark.tzinfo is None:
        watermark = watermark.replace(tzinfo=timezone.utc)
    utc_naive = watermark.astimezone(timezone.utc).replace(tzinfo=None)

    # ``timestamptz`` / ``timestamp with time zone``: explicit UTC offset so the
    # value is correct regardless of the source session's TimeZone.
    if _is_timestamptz_type(watermark_data_type):
        return (
            f"TIMESTAMPTZ '{utc_naive.strftime('%Y-%m-%d %H:%M:%S')}+00:00'"
        )

    raise ValueError(
        "incremental watermark type was admitted without a renderable "
        "timezone-aware timestamp class"
    )


def _is_timestamptz_type(data_type: Any) -> bool:
    """True for a watermark column whose type carries a time zone.

    ``timestamptz``, ``timestamp with time zone``, and similar variants that
    PostgreSQL normalises to ``timestamp with time zone``. For these columns an
    explicit UTC offset literal is unambiguous regardless of the source
    session's ``TimeZone`` setting.

    ``timestamp without time zone`` must NOT match — the ``"without"`` variant
    is a naive type that stores no offset and the ``+00:00`` suffix would be
    misleading when compared against it.
    """
    return _watermark_type_class(data_type) == "timestamptz"


def build_watermark_predicate(column_ref: str, window_expression: str) -> str:
    """Apply the same window to both statements, including NULL partitions.

    A normal timestamp comparison excludes NULL. The additional arm removes
    and rebuilds the entire NULL bucket every time, so the scan can be larger
    when many source rows have no partition value.
    """
    return f"({column_ref} >= {window_expression} OR {column_ref} IS NULL)"


def resolve_window_anchor(last_run: Any) -> Optional[WindowAnchor]:
    """Use the last successful run's start as the earliest possible read time.

    Rows arriving after that run read the source but before it completed must
    still be eligible for the next refresh. A missing start time requires a
    full rebuild. Naive timestamps from older records represent UTC.
    """
    if last_run is None:
        return None
    value = getattr(last_run, "started_at", None)
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return WindowAnchor(anchor=value, field="started_at")
    return None


def resolve_window_start(
    anchor: datetime, lookback_days: Optional[int]
) -> datetime:
    """Window start: the anchor pushed back by the late-arrival cushion.

    A non-positive or missing lookback is coerced to
    :data:`DEFAULT_LOOKBACK_DAYS`. Zero is reachable from the UI (the lookback
    field's minimum is 0) and would leave no cushion at all for the
    late-arriving rows the control exists to catch, so it is treated as "not
    configured" rather than honoured literally.
    """
    days = DEFAULT_LOOKBACK_DAYS
    try:
        candidate = int(lookback_days) if lookback_days is not None else 0
    except (TypeError, ValueError):
        candidate = 0
    if candidate >= 1:
        days = candidate
    if anchor.tzinfo is None:
        anchor = anchor.replace(tzinfo=timezone.utc)
    return anchor - timedelta(days=days)


def resolve_delete_grain(
    *,
    grain_cols: Iterable[Any],
    watermark_table_id: Any,
    watermark_column_name: str,
) -> Any | None:
    """Find the stored grain for the exact model column used by the INSERT.

    Match the source table and column identity and require a stored physical
    column. A calculated grain may hold a bucket start, so it cannot be used
    to delete a window over the underlying source column.
    """
    if watermark_table_id is None or not watermark_column_name:
        return None
    wanted_table = str(watermark_table_id)
    for grain in grain_cols or ():
        if getattr(grain, "source_expression", None) is not None:
            continue
        if getattr(grain, "source_column_name", None) != watermark_column_name:
            continue
        grain_table = getattr(grain, "source_table_id", None)
        if grain_table is None or str(grain_table) != wanted_table:
            continue
        if not getattr(grain, "physical_col_name", None):
            continue
        return grain
    return None


def resolve_incremental_column(
    incremental_column: str,
    tables: Iterable[Any],
    model_columns: Iterable[Any],
    *,
    column_id=None,
) -> Any | None:
    """The ONE column the watermark refers to, or None if the model has none.

    Bug-10651: when the policy stores the column's id, the id decides and the
    name is not consulted; an id that is not a column of the model resolves to
    None (the caller then runs a full refresh). The name rules below apply only
    to a policy without an id.

    Bug-8605: this used to be ``facts[0] ... else tables[0]`` over an unordered
    read, with the LAST matching column winning. When the watermark column name
    exists on more than one table, that made the watermark predicate read a
    different column run to run — a different set of rows loaded by an
    incremental refresh, with no edit to anything.

    Bug-8605 round-2 review (finding 2): it must also be the ONE resolution
    both consumers use. ``_incremental_column_data_type`` used to walk the same
    unordered list and return the FIRST match, so the SQL could read a fact
    table's ``order_date TIMESTAMP`` while the source-clock admission decision
    was taken from a calendar table's ``order_date DATE``. Per the caller's own
    comment, the wrong verdict either admits an unsafe source clock or refuses
    a safe one. Returning the column itself, rather than a name or a type, makes
    it impossible for the two to describe different columns.
    """
    if column_id is not None:
        wanted = str(column_id)
        for c in model_columns:
            if str(getattr(c, "id", "")) == wanted:
                return c
        return None

    candidates = [c for c in model_columns if c.column_name == incremental_column]
    if not candidates:
        return None

    from shared.semantic.graph_order import pick_anchor_table

    anchor = pick_anchor_table(tables)
    if anchor is not None:
        for c in candidates:
            if c.model_table_id == anchor.id:
                return c

    # Bug-10651: off the anchor table, a bare name identifies the watermark
    # only when exactly one model table has that column. With several, choosing
    # one by table order would filter the refresh on an arbitrary timestamp, so
    # the watermark is unresolved and the caller runs a FULL refresh instead.
    if len(candidates) == 1:
        return candidates[0]
    logging.getLogger(__name__).warning(
        "Bug-10651: incremental column %r exists on %d model tables and none is "
        "the anchor table; the watermark is ambiguous and is not resolved.",
        incremental_column, len(candidates),
    )
    return None


def includes_full_refresh_statistics(aggregate: Any) -> bool:
    """Whether the aggregate opts into statistics that require a full refresh."""
    return bool(aggregate.include_stats or aggregate.include_quantiles)
