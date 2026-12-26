"""Measured behaviour profile of a connection (constitution 4.17).

Whether two connections evaluate a query the same way is measured, never
declared or assumed. When a connection is added, tested, or added to a model as a source, the
query router runs the probes below through the governed source executor and
the answers become the connection's behaviour profile.

Every probe is written as Tessallite writes its own SQL: canonical PostgreSQL,
translated to the connection's dialect by sqlglot. So a profile records what
Tessallite's generated SQL actually returns on that engine, which is what the
source route and an aggregate route on another connection both run. Probes read
literal values only: no table is read and no data is scanned.

An aggregate stores totals and counts, so two kinds of average probe exist: the
``avg_*`` probes are the source route's ``AVG(x)``; the ``rollup_*`` probes are
the aggregate route's weighted average of stored totals and counts over the
types an aggregate stores on that connection. A source answers an average the
same way as an aggregate exactly when the source's ``avg_*`` equals the
target's ``rollup_*`` for the same values. A pocket stores detail rows and runs
the query's own ``AVG(x)`` on its database, so for a pocket the source's
``avg_*`` is compared with the target's ``avg_*``.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Callable

import sqlglot
from sqlglot import exp

from shared.numeric_precision import SIGNIFICANT_DIGITS, significant
from shared.semantic.calculated_expression import guard_query_divisions, stored_weighted_average
from shared.semantic.sql_nodes import render

PROFILE_CONFIG_KEY = "behaviour_profile"
PROFILE_VERSION = 1
PROBE_PURPOSE = "behaviour_probe"
RAISES_ON_OVERFLOW = "raises_on_overflow"
#: The answer of a probe the measurement had no time for: a failed probe.
NOT_RUN = "error:NotRun"
#: Longest measurement of one connection. A person waits for it, so it ends with
#: the answers it has; the caller of the query router waits a little longer.
MEASURE_SECONDS = 100.0
#: What one measurement achieved, as the connection test reports it.
MEASURED = "measured"
INCOMPLETE = "incomplete"
NOT_MEASURED = "not_measured"
_OVERFLOW_PROBE_KEYS = ("int_sum_overflow", "bigint_sum_overflow", "bigint_sum_underflow")
_LEGACY_ROLLUP_OVERFLOW_KEYS = (
    "rollup_int_sum_overflow", "rollup_bigint_sum_overflow", "rollup_bigint_sum_underflow",
)

#: Behaviour families. A query uses a family; two connections agree on a family
#: when every probe in it gives the same answer.
TEXT = "text"
#: Text without its sort order, for a query proven not to depend on that order.
TEXT_EQUALITY = "text_equality"
NULLS = "nulls"
#: Whether empty text is stored as NULL; any grouped, filtered or sorted text uses it.
EMPTY_TEXT = "empty_text"
AVERAGE = "average"
AVERAGE_PROBE_VERSION = 3
_REDSHIFT_AVERAGE_PROBE_VERSION = 9
ARITHMETIC = "arithmetic"
ARITHMETIC_PROBE_VERSION = 2
TIME_ZONE = "time_zone"


def _average_probe_version(connection_type: str | None) -> int:
    # Removing Decimal.normalize() changes stored AVG digits, so old profiles
    # cannot certify agreement. Redshift also re-measures its stored roll-up,
    # which is now typed only at the render boundary.
    return _REDSHIFT_AVERAGE_PROBE_VERSION if connection_type == "redshift" else AVERAGE_PROBE_VERSION


def _arithmetic_probe_version(connection_type: str | None) -> int:
    # Every connector measures the governed division instead of native division.
    return ARITHMETIC_PROBE_VERSION


@dataclass(frozen=True)
class Probe:
    key: str
    family: str | None  # None: measured for a warning, never compared for routing
    sql: str  # canonical PostgreSQL; one column named ``v``
    # The same statement as a tree, for a probe holding a generated average:
    # its marker, which the render boundary types it by, has no SQL spelling.
    statement: exp.Expression | None = field(default=None, compare=False, repr=False)


#: The values the ``text_order`` probe sorts.
TEXT_ORDER_VALUES = ("b", "B", "a", "A", "é", "e", "a b", "ab", "_x", "10", "9")


def _values(rows: list[str], cast: str | None = None) -> str:
    cells = ", ".join(f"(CAST({r} AS {cast}))" if cast else f"({r})" for r in rows)
    return f"(VALUES {cells}) AS t(x)"


def _avg(key: str, rows: list[str], cast: str) -> Probe:
    # The type of x in a VALUES relation is not available to the final render
    # boundary. Keep the probe's input type explicit at AVG itself so the
    # governed Redshift renderer applies its usual widening (Bug-13408/13423).
    return Probe(key, AVERAGE,
                 f"SELECT AVG(CAST(x AS {cast})) AS v FROM {_values(rows, cast)}")


def _rollup(
    key: str, rows: list[str], stored_type: str, *,
    input_type: str,
) -> Probe:
    """The aggregate route's average: stored totals and counts, re-aggregated."""
    statement = sqlglot.parse_one(
        "SELECT NULL AS v FROM ("
        f"SELECT CAST(x AS {stored_type}) AS s, CAST(1 AS BIGINT) AS c FROM {_values(rows)}"
        ") AS r",
        read="postgres",
    )
    # Qualified columns let the render boundary type the stored total from
    # the relation's projection, as a stored column's declared type would.
    statement.selects[0].set("this", stored_weighted_average(
        exp.column("s", table="r"), exp.column("c", table="r"),
        input_type=input_type, rolled_up=True,
    ))
    return Probe(key, AVERAGE, render(statement), statement)


_POSITIVE_THIRD = ["2", "0", "0"]
_NEGATIVE_HALF = ["-1", "-2"]
_DECIMAL_THIRD = ["1.00", "2.00", "2.00"]


def _time_zone_calendar() -> Probe:
    """Compare effective local times throughout a fixed leap year's transitions.

    Two seasonal samples miss short changes such as Morocco's Ramadan offset.
    One literal-only query covers every day, including those transition dates.
    Keeping the time as well as the date also distinguishes sub-hour offsets.
    """
    start = datetime(2024, 1, 1, 23, 30)
    instants = [f"'{(start + timedelta(days=day)).isoformat(sep=' ')}+00:00'" for day in range(366)]
    return Probe(
        "time_zone_calendar_2024", TIME_ZONE,
        f"SELECT CAST(x AS TIMESTAMP) AS v FROM {_values(instants, 'TIMESTAMPTZ')} ORDER BY x",
    )


def probes_for(connection_type: str) -> list[Probe]:
    """The probes run on a connection of ``connection_type``."""
    from shared.aggregate_type_mapping import aggregate_result_type

    def stored(source_type: str) -> str:
        return aggregate_result_type(
            "sum", connection_type, source_type=source_type, source_dialect=connection_type,
        )

    text_order = [f"'{value}'" for value in TEXT_ORDER_VALUES]
    redshift_bigint_probes = [
        _avg("avg_bigint_third", _POSITIVE_THIRD, "BIGINT"),
        _rollup("rollup_bigint_third", _POSITIVE_THIRD, stored("bigint"),
                input_type="bigint"),
    ] if connection_type == "redshift" else []
    return [
        Probe("case_eq", TEXT, "SELECT CASE WHEN 'East' = 'east' THEN 1 ELSE 0 END AS v"),
        Probe("accent_eq", TEXT, "SELECT CASE WHEN 'é' = 'e' THEN 1 ELSE 0 END AS v"),
        Probe("trailing_space_eq", TEXT, "SELECT CASE WHEN 'East ' = 'East' THEN 1 ELSE 0 END AS v"),
        Probe("like_case", TEXT, "SELECT CASE WHEN 'East' LIKE 'east' THEN 1 ELSE 0 END AS v"),
        Probe("text_order", TEXT, f"SELECT x AS v FROM {_values(text_order)} ORDER BY x"),
        Probe(
            "text_groups", TEXT,
            "SELECT COUNT(*) AS v FROM (SELECT x FROM "
            f"{_values(["'East'", "'east'", "'EAST'", "'East '"])} GROUP BY x) AS g",
        ),
        Probe("null_order_asc", NULLS, f"SELECT x AS v FROM {_values(['2', 'NULL', '1'])} ORDER BY x"),
        Probe("null_order_desc", NULLS, f"SELECT x AS v FROM {_values(['2', 'NULL', '1'])} ORDER BY x DESC"),
        Probe("empty_is_null", EMPTY_TEXT, "SELECT CASE WHEN '' IS NULL THEN 1 ELSE 0 END AS v"),
        _avg("avg_int_third", _POSITIVE_THIRD, "INTEGER"),
        _avg("avg_int_negative_half", _NEGATIVE_HALF, "INTEGER"),
        _avg("avg_decimal_third", _DECIMAL_THIRD, "DECIMAL(10,2)"),
        _rollup("rollup_int_third", _POSITIVE_THIRD, stored("integer"),
                input_type="integer"),
        _rollup("rollup_int_negative_half", _NEGATIVE_HALF, stored("integer"),
                input_type="integer"),
        _rollup("rollup_decimal_third", _DECIMAL_THIRD, stored("numeric(10,2)"),
                input_type="numeric(10,2)"),
        *redshift_bigint_probes,
        Probe("int_division", ARITHMETIC, "SELECT " + render(guard_query_divisions(
            exp.Div(
                this=exp.Cast(this=exp.Literal.number(-7), to=exp.DataType.build("INTEGER")),
                expression=exp.Cast(this=exp.Literal.number(2), to=exp.DataType.build("INTEGER")),
            )
        )) + " AS v"),
        Probe("decimal_to_int", ARITHMETIC, "SELECT CAST(CAST(-2.5 AS DECIMAL(4,1)) AS INTEGER) AS v"),
        Probe("float_to_int", ARITHMETIC, "SELECT CAST(CAST(-2.5 AS DOUBLE PRECISION) AS INTEGER) AS v"),
        Probe("round_decimal_half", ARITHMETIC, "SELECT ROUND(CAST(-2.5 AS DECIMAL(4,1))) AS v"),
        Probe("round_float_half", ARITHMETIC, "SELECT ROUND(CAST(-2.5 AS DOUBLE PRECISION)) AS v"),
        Probe(
            "date_of_late_utc", TIME_ZONE,
            "SELECT CAST(CAST('2024-01-31 23:30:00+00:00' AS TIMESTAMPTZ) AS DATE) AS v",
        ),
        Probe(
            "month_of_late_utc", TIME_ZONE,
            "SELECT CAST(DATE_TRUNC('month', CAST('2024-01-31 23:30:00+00:00' AS TIMESTAMPTZ)) AS DATE) AS v",
        ),
        Probe(
            "date_of_late_utc_summer", TIME_ZONE,
            "SELECT CAST(CAST('2024-07-31 23:30:00+00:00' AS TIMESTAMPTZ) AS DATE) AS v",
        ),
        Probe(
            "month_of_late_utc_summer", TIME_ZONE,
            "SELECT CAST(DATE_TRUNC('month', CAST('2024-07-31 23:30:00+00:00' AS TIMESTAMPTZ)) AS DATE) AS v",
        ),
        _time_zone_calendar(),
        Probe(
            "int_sum_overflow", None,
            f"SELECT SUM(x) AS v FROM {_values(['2147483647', '1'], 'INTEGER')}",
        ),
        Probe(
            "bigint_sum_overflow", None,
            f"SELECT SUM(x) AS v FROM {_values(['9223372036854775807', '1'], 'BIGINT')}",
        ),
        Probe(
            "bigint_sum_underflow", None,
            f"SELECT SUM(x) AS v FROM {_values(['-9223372036854775808', '-1'], 'BIGINT')}",
        ),
    ]


def normalise(rows: list[dict]) -> str:
    """One probe's answer as text that compares across drivers.

    Numbers compare by value (``1.5`` and ``1.500000`` are equal; ``1`` and
    ``1.0`` are equal); dates and timestamps by ISO text; NULL as ``null``.
    """
    values = [_one(next(iter(r.values()), None)) for r in rows]
    return values[0] if len(values) == 1 else "[" + ", ".join(values) + "]"


def _one(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "1" if value else "0"
    if isinstance(value, (int, float, Decimal)):
        number = format(Decimal(str(value)), "f")
        return number.rstrip("0").rstrip(".") if "." in number else number
    if hasattr(value, "isoformat"):
        return value.isoformat()
    return str(value)


async def measure_profile(
    conn: Any, *, tenant_session: Any = None,
    render_probe: Callable[[str, str | exp.Expression], str] | None = None,
) -> dict[str, Any]:
    """Run every probe on ``conn`` over one source session and return its profile.

    A probe that fails, or that ``MEASURE_SECONDS`` leaves no time for, is
    recorded as such and keeps the other answers. A session that cannot be
    opened, or no probe run in time, raises: nothing was measured.

    Numeric overflow is recorded as an outcome for warning-only probes; other
    errors are recorded as ``error:<type>`` and remain unproven. ``render_probe``
    is the serving render boundary; without it the canonical text is measured,
    which matches serving arithmetic only on PostgreSQL.
    """
    from shared.connector_qualify import transpile_preview_sql
    from shared.error_sanitizer import is_arithmetic_overflow_error
    from shared.schemas.connection_type import normalize_connection_type
    from shared.source_executor import open_source_connection

    connector = normalize_connection_type((conn.connection_type or "").lower()) or ""
    probes = probes_for(connector)
    results: dict[str, str] = {probe.key: NOT_RUN for probe in probes}
    result_types: dict[str, str | None] = {}
    rendered_sql: dict[str, str] = {}
    raw_values: dict[str, str | None] = {}
    declared_result_types: dict[str, str | None] = {}
    approximate_results: list[str] = []

    async def run(probe: Probe, session: Any) -> None:
        column_types: dict[str, str] = {}
        if probe.family == AVERAGE:
            raw_values[probe.key] = None
            result_types[probe.key] = None
        try:
            sql = (
                render_probe(connector, probe.sql if probe.statement is None else probe.statement)
                if render_probe is not None
                else transpile_preview_sql(connector, probe.sql, literal_probe=True)
            )
            if probe.family == AVERAGE:
                rendered_sql[probe.key] = sql
            rows = await session.fetch(
                sql, **({"column_types": column_types} if connector in ("postgresql", "redshift") else {}),
            )
            if probe.family == AVERAGE:
                value = next(iter(rows[0].values()), None) if rows else None
                value_type = type(value)
                raw_values[probe.key] = repr(value) if rows else None
                result_types[probe.key] = (
                    f"{value_type.__module__}.{value_type.__qualname__}" if rows else None
                )
            results[probe.key] = normalise(rows)
            if probe.family == AVERAGE and any(
                isinstance(value, float) for row in rows for value in row.values()
            ):
                approximate_results.append(probe.key)
        except Exception as exc:  # recorded, never silently treated as a match
            results[probe.key] = (
                RAISES_ON_OVERFLOW if probe.key in _OVERFLOW_PROBE_KEYS and is_arithmetic_overflow_error(exc)
                else f"error:{type(exc).__name__}"
            )
        finally:
            if probe.family == AVERAGE:
                declared_result_types[probe.key] = column_types.get("v")

    try:
        async with asyncio.timeout(MEASURE_SECONDS) as budget:
            async with open_source_connection(
                conn, purpose=PROBE_PURPOSE, tenant_session=tenant_session,
            ) as session:
                for probe in probes:
                    if budget.expired():
                        break
                    await run(probe, session)
    except TimeoutError:
        if all(answer == NOT_RUN for answer in results.values()):
            raise
    return {
        "version": PROFILE_VERSION,
        "connection_type": connector,
        "measured_at": datetime.now(timezone.utc).isoformat(),
        "results": results,
        "result_types": result_types,
        "rendered_sql": rendered_sql,
        "raw_values": raw_values,
        "declared_result_types": declared_result_types,
        "approximate_results": approximate_results,
        "family_versions": {
            AVERAGE: _average_probe_version(connector),
            ARITHMETIC: _arithmetic_probe_version(connector),
        },
    }


def measurement_outcome(profile_results: dict[str, str]) -> str:
    """Whether every probe a profile needs answered, or only some of them."""
    return INCOMPLETE if "probe_failed" in warnings_for(profile_results) else MEASURED


def strip_profile(config: dict[str, Any] | None) -> dict[str, Any]:
    """``config`` without the profile: it is measured, never accepted as input.

    The one strip used by the connection API and by project import and export.
    """
    return {k: v for k, v in (config or {}).items() if k != PROFILE_CONFIG_KEY}


def _profile_of(conn: Any) -> dict[str, Any] | None:
    config = getattr(conn, "config", None) or {}
    profile = config.get(PROFILE_CONFIG_KEY) if isinstance(config, dict) else None
    if not isinstance(profile, dict) or profile.get("version") != PROFILE_VERSION:
        return None
    return profile


def profile_of(conn: Any) -> dict[str, str] | None:
    """The stored probe results of ``conn``, or None when never measured."""
    profile = _profile_of(conn)
    if profile is None:
        return None
    results = profile.get("results")
    return results if isinstance(results, dict) else None


def average_needs_connection_test(conn: Any) -> bool:
    """An existing profile's AVG answers predate the current measured arithmetic."""
    profile = _profile_of(conn)
    if profile is None or not isinstance(profile.get("results"), dict):
        return False
    versions = profile.get("family_versions")
    return not isinstance(versions, dict) or versions.get(AVERAGE) != _average_probe_version(
        getattr(conn, "connection_type", None),
    )


def arithmetic_needs_connection_test(conn: Any) -> bool:
    """Old profiles did not measure the governed division expression."""
    expected = _arithmetic_probe_version(getattr(conn, "connection_type", None))
    profile = _profile_of(conn)
    if profile is None or not isinstance(profile.get("results"), dict):
        return False
    versions = profile.get("family_versions")
    return not isinstance(versions, dict) or versions.get(ARITHMETIC) != expected


def _approximate_results_of(conn: Any) -> set[str]:
    profile = _profile_of(conn)
    if profile is None:
        return set()
    keys = profile.get("approximate_results")
    return set(keys) if isinstance(keys, list) and all(isinstance(key, str) for key in keys) else set()


def caseless_text_key(value: str) -> str:
    """The order of text in a DAX answer: letter case ignored, as in Analysis
    Services (owner answer 12), otherwise by character code."""
    return value.casefold()


def orders_text_ignoring_case(conn: Any) -> bool:
    """Whether ``conn``'s measured profile sorts and groups text as a DAX answer does.

    True only when its equality and its GROUP BY ignore letter case (so two
    values that differ only by case are one row, never a tie that a LIMIT could
    split) and its measured ORDER BY of ``TEXT_ORDER_VALUES`` is in
    ``caseless_text_key`` order. A connection never measured, or a probe that
    failed, is not proven.
    """
    results = profile_of(conn)
    if results is None:
        return False
    order = str(results.get("text_order") or "")
    if results.get("case_eq") != "1" or results.get("text_groups") not in ("1", "2"):
        return False
    if not (order.startswith("[") and order.endswith("]")):
        return False
    values = _items(order)
    if sorted(values) != sorted(TEXT_ORDER_VALUES):
        return False
    keys = [caseless_text_key(value) for value in values]
    return keys == sorted(keys)


_FAMILY_KEYS = {
    TEXT: ("case_eq", "accent_eq", "trailing_space_eq", "like_case", "text_order", "text_groups"),
    TEXT_EQUALITY: ("case_eq", "accent_eq", "trailing_space_eq", "like_case", "text_groups"),
    NULLS: ("null_order_asc", "null_order_desc"),
    EMPTY_TEXT: ("empty_is_null",),
    ARITHMETIC: ("int_division", "decimal_to_int", "float_to_int", "round_decimal_half", "round_float_half"),
    TIME_ZONE: ("date_of_late_utc", "month_of_late_utc", "date_of_late_utc_summer", "month_of_late_utc_summer", "time_zone_calendar_2024"),
}

#: Average: the source route's AVG on the source against the aggregate route's
#: roll-up on the target, over the same values, per input kind. Floating-point
#: inputs have no proof: regrouping can change cancellation beyond the allowed error.
#: Even a matching fixed sample cannot certify arbitrary accumulation orders.
_AVERAGE_PAIRS_BY_KIND = {
    "integer": (
        ("avg_int_third", "rollup_int_third"),
        ("avg_int_negative_half", "rollup_int_negative_half"),
    ),
    "exact": (("avg_decimal_third", "rollup_decimal_third"),),
    "float": (),
}
AVERAGE_INPUT_KINDS = frozenset(_AVERAGE_PAIRS_BY_KIND)


AGGREGATE = "aggregate"
POCKET = "pocket"


def average_probe_pairs(
    kinds: set[str], *, artifact_kind: str, source_type: str | None,
    target_type: str | None,
) -> list[tuple[str, str]]:
    """The measured AVG pairs used to admit one accelerator route."""
    pairs = [
        (a, r if artifact_kind == AGGREGATE else a)
        for kind in sorted(kinds) for a, r in _AVERAGE_PAIRS_BY_KIND[kind]
    ]
    if "integer" in kinds and source_type == target_type == "redshift":
        pairs.append((
            "avg_bigint_third",
            "rollup_bigint_third" if artifact_kind == AGGREGATE else "avg_bigint_third",
        ))
    return pairs


def families_that_differ(
    source: Any, target: Any, families: set[str], *, average_kinds: set[str] | None = None,
    artifact_kind: str = AGGREGATE,
) -> list[str]:
    """Which of ``families`` the target does not evaluate as the source does.

    The same connection agrees with itself in every family except an
    aggregate's average: an aggregate re-aggregates stored totals and counts
    even on its source's own database, so the source's AVG and the roll-up are
    compared there too. A pocket (``artifact_kind`` POCKET) runs the query's
    own AVG, so its average is compared AVG to AVG and agrees on the same
    connection. A connection never measured differs, and so does any probe
    that errored.
    ``average_kinds`` names the input kinds (integer, exact, float) the query
    averages; float, None or an unknown kind is unproven and falls back.
    """
    same = (
        source is not None and target is not None
        and getattr(source, "id", None) == getattr(target, "id", object())
    )
    if same:
        families = families & {AVERAGE} if (
            artifact_kind == AGGREGATE or average_needs_connection_test(source)
        ) else set()
        if not families:
            return []
    src, tgt = profile_of(source), profile_of(target)
    if src is None or tgt is None:
        return sorted(families)
    differ: list[str] = []
    src_approx, tgt_approx = _approximate_results_of(source), _approximate_results_of(target)
    for family in sorted(families):
        if family == ARITHMETIC and (
            arithmetic_needs_connection_test(source) or arithmetic_needs_connection_test(target)
        ):
            differ.append(family)
            continue
        if family == AVERAGE:
            if average_needs_connection_test(source) or average_needs_connection_test(target):
                differ.append(family)
                continue
            kinds = average_kinds if average_kinds and average_kinds <= AVERAGE_INPUT_KINDS else set(AVERAGE_INPUT_KINDS)
            if "float" in kinds or (
                artifact_kind == AGGREGATE and getattr(target, "connection_type", None) == "redshift"
            ):
                # Redshift answers a probe, which reads no table, on its leader
                # node in PostgreSQL's arithmetic, and a stored total and count
                # on its compute nodes under its own division scale. A probe
                # that agrees therefore proves nothing about the stored average.
                differ.append(family)
                continue
            pairs = average_probe_pairs(
                kinds, artifact_kind=artifact_kind,
                source_type=getattr(source, "connection_type", None),
                target_type=getattr(target, "connection_type", None),
            )
        else:
            pairs = [(k, k) for k in _FAMILY_KEYS.get(family, ())]
        if not pairs or any(
            src.get(a_key) is None or tgt.get(b_key) is None
            or str(src[a_key]).startswith("error:")
            or (family in (TEXT, TEXT_EQUALITY) and src[a_key] != tgt[b_key])
            or (family not in (TEXT, TEXT_EQUALITY) and not same_answer(
                src[a_key], tgt[b_key],
                approximate=family == AVERAGE and (a_key in src_approx or b_key in tgt_approx),
            ))
            for a_key, b_key in pairs
        ):
            differ.append(family)
    return differ


def same_answer(
    a: str, b: str, *, approximate: bool = False,
    significant_digits: int = SIGNIFICANT_DIGITS,
) -> bool:
    """Compare exactly unless the caller has floating-point evidence."""
    if a == b:
        return True
    left, right = _items(a), _items(b)
    if len(left) != len(right):
        return False
    return all(
        x == y or _same_number(x, y, approximate=approximate, significant_digits=significant_digits)
        for x, y in zip(left, right)
    )


def _items(answer: str) -> list[str]:
    if answer.startswith("[") and answer.endswith("]"):
        return [part.strip() for part in answer[1:-1].split(",")]
    return [answer]


def _same_number(x: str, y: str, *, approximate: bool, significant_digits: int) -> bool:
    try:
        a, b = Decimal(x), Decimal(y)
    except ArithmeticError:
        return False
    if not (a.is_finite() and b.is_finite()):
        return False
    if not approximate:
        return a == b
    if a == 0 or b == 0:
        return a == b
    return significant(a, significant_digits) == significant(b, significant_digits)


def warnings_for(
    profile_results: dict[str, str] | None, *, average_stale: bool = False,
    arithmetic_stale: bool = False,
) -> list[str]:
    """Behaviour worth telling the modeller about when the connection is created."""
    if not profile_results:
        return []
    out: list[str] = []
    if average_stale:
        out.append("average_needs_connection_test")
    if arithmetic_stale:
        out.append("arithmetic_needs_connection_test")
    if profile_results.get("case_eq") == "1":
        out.append("text_ignores_case")
    if profile_results.get("accent_eq") == "1":
        out.append("text_ignores_accents")
    if profile_results.get("trailing_space_eq") == "1":
        out.append("text_ignores_trailing_spaces")
    if profile_results.get("empty_is_null") == "1":
        out.append("empty_text_is_null")
    if any(profile_results.get(key) == RAISES_ON_OVERFLOW for key in _OVERFLOW_PROBE_KEYS[1:]):
        out.append("sum_raises_on_overflow")
    ignored_failures = (*_OVERFLOW_PROBE_KEYS, *_LEGACY_ROLLUP_OVERFLOW_KEYS)
    if any(str(value).startswith("error:") for key, value in profile_results.items() if key not in ignored_failures):
        out.append("probe_failed")
    return out
