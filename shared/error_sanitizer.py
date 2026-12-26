"""Client-safe messages for errors that must not be published verbatim.

Bug-9745 (review F2, consolidation item 4). The outward message is CHOSEN from
a fixed set; it is never BUILT from the exception. Classification decides WHICH
constant is returned, so a classification miss costs precision and nothing else
— an unrecognised failure falls to the generic constant and still discloses
nothing.

That inversion is the whole point. The design this replaces did the opposite:
the driver's own text was the default output, and known-bad fragments were
subtracted from it by regular expression. Under that model every message shape
nobody had seen yet was a live leak waiting for someone to notice it and write
another pattern — which is exactly how a row-security rule's internal column
name reached callers as a 502 body, and why fixing the one handler that had
been patched did not stop the same text arriving through member discovery.

What is protected: the physical schema, table and column names the semantic
layer exists to keep behind logical names, the shape of the row-security
configuration, connection strings, server addresses, and internal file paths
and class names. Callers get the KIND of fault and what to do about it. The
full native text goes to the service log and to the persisted query-failure
record, which is reachable through the project-RBAC-gated diagnostics log.

Callers that raise a typed Tessallite error with an authored, deliberately
actionable message (an unknown measure, a malformed row-security rule, a
timeout) do not come through here — those are handled by their own branches and
keep their own text. This module is for the foreign and the unexpected.
"""
from __future__ import annotations

import re
from collections.abc import Mapping
from enum import Enum
from typing import NamedTuple


class AuthoredSourceError(ValueError):
    """A refusal whose text Tessallite wrote and the caller may read as is.

    Raised for a request the product cannot serve as asked (an unsupported
    connector, an unqualified relation, a connection whose engine differs from
    its configured type). Any other exception reaching a source-facing handler,
    including a plain ``ValueError`` from a driver or SDK, is foreign and goes
    through ``client_safe_error``.
    """


class BigQueryJobReadError(RuntimeError):
    """The SDK could not obtain the status or results of a BigQuery job."""


class BigQueryRelationMissingError(LookupError):
    """BigQuery's catalogue confirmed that a relation a job did not find is absent."""


class BigQueryLocationMismatchError(RuntimeError):
    """A relation a job did not find exists in another BigQuery location."""


class BigQueryNotFoundResource(NamedTuple):
    project: str
    dataset: str
    table: str | None
    location: str | None


_BIGQUERY_NOT_FOUND = re.compile(
    r"^Not found: (?P<kind>Table|Dataset) (?P<name>\S+)"
    r"(?: was not found in location (?P<location>\S+))?(?:\s|$)"
)


def bigquery_not_found_resource(exc: BaseException) -> BigQueryNotFoundResource | None:
    """The table or dataset a typed BigQuery not-found report names, if any.

    BigQuery uses the same notFound reason for jobs and relations and its
    ErrorProto has no resource-kind field, so the provider's qualified
    diagnostic is read from the primary ErrorProto when there is one.
    """
    try:
        from google.api_core.exceptions import NotFound
    except ImportError:
        return None
    if not isinstance(exc, NotFound):
        return None
    message = exc.message
    if exc.errors:
        primary = exc.errors[0]
        if not isinstance(primary, Mapping) or primary.get("reason") != "notFound":
            return None
        message = primary.get("message")
    match = _BIGQUERY_NOT_FOUND.match(message) if isinstance(message, str) else None
    if match is None:
        return None
    # A domain-scoped project id contains a colon; the dataset never does.
    project, _, relation = match["name"].rpartition(":")
    dataset, _, table = relation.partition(".")
    if not project or not dataset or (match["kind"] == "Table") != bool(table):
        return None
    return BigQueryNotFoundResource(project, dataset, table or None, match["location"])


def bigquery_missing_relation(exc: BaseException) -> bool | None:
    """Classify a BigQuery not-found report, or return None for other errors.

    A job's "Not found: Table ... was not found in location ..." is reported
    both for an absent table and for one stored in another location, so the
    report alone never establishes absence. Only the executor's catalogue
    lookup (``BigQueryRelationMissingError``) does.
    """
    if isinstance(exc, BigQueryRelationMissingError):
        return True
    if isinstance(exc, (BigQueryJobReadError, BigQueryLocationMismatchError)):
        return False
    try:
        from google.api_core.exceptions import NotFound
    except ImportError:
        return None
    if not isinstance(exc, NotFound):
        return None
    return False


class SourceFault(str, Enum):
    """The kinds of fault a caller is told apart."""

    UNREACHABLE = "source_unreachable"
    OBJECT_MISSING = "source_object_missing"
    FUNCTION_MISSING = "source_function_missing"
    QUANTILE_UNSUPPORTED = "source_quantile_unsupported"
    PERMISSION_DENIED = "source_permission_denied"
    INVALID_QUERY = "source_invalid_query"
    UNAGGREGATED_COLUMN = "source_unaggregated_column"
    RESOURCE_LIMIT = "source_resource_limit"
    COST_LIMIT = "source_cost_limit"
    LOCATION_MISMATCH = "source_location_mismatch"
    POOL_EXHAUSTED = "source_pool_exhausted"
    CANCELLED = "source_cancelled"
    UNKNOWN = "source_error"


# The complete set of messages this module can return. Adding a case means
# adding a constant here, deliberately — not widening a pattern.
CLIENT_MESSAGES: dict[SourceFault, str] = {
    SourceFault.UNREACHABLE: (
        "The source database could not be reached. Its connection may be down "
        "or misconfigured. Check the model's source connection."
    ),
    SourceFault.OBJECT_MISSING: (
        "A table or column this model reads is no longer present in the "
        "source. It may have been dropped or renamed, or the connection may "
        "point to a different database. Check the model's source connection "
        "and re-synchronise the model with the source schema."
    ),
    # Bug-10278: a function the generated SQL calls is missing at the source.
    # Blaming a dropped table or column sent users to re-synchronise a schema
    # that was fine.
    SourceFault.FUNCTION_MISSING: (
        "The source database does not provide a function this query needs. "
        "The details have been recorded in the query log for your "
        "administrator."
    ),
    SourceFault.QUANTILE_UNSUPPORTED: (
        "Median and percentile are not supported by the database."
    ),
    SourceFault.PERMISSION_DENIED: (
        "The source connection is not permitted to read the data this query "
        "needs. Check the credentials the model's source connection uses."
    ),
    SourceFault.INVALID_QUERY: (
        "The source database rejected this statement, for example because of "
        "a type mismatch, a division by zero or SQL it does not accept. Check "
        "the statement; for a report built by a tool, the model may no longer "
        "match the source schema."
    ),
    # Bug-10298: a grouping error is a query-shape problem, not schema drift.
    # A measure named inside a subquery or CTE is a per-row value there; it is
    # not aggregated automatically as it is in a plain SELECT over the model.
    SourceFault.UNAGGREGATED_COLUMN: (
        "This query selects a column that is neither grouped nor aggregated. "
        "Inside a subquery or CTE a measure is a per-row value and is not "
        "aggregated automatically: aggregate it explicitly (for example "
        "SUM(measure)) or select it directly from the model with GROUP BY."
    ),
    SourceFault.RESOURCE_LIMIT: (
        "The source database ran out of capacity while answering this query. "
        "Try a narrower query, a smaller date range, or fewer columns."
    ),
    # Bug-14796: the connection's query-cost cap (constitution 2.17) stopped
    # the query. Retrying does not help; a narrower query or a raised cap does.
    SourceFault.COST_LIMIT: (
        "This query would exceed the query-cost limit set on the model's source "
        "connection. Try a narrower query, a smaller date range, or fewer "
        "columns, or ask an administrator to raise the connection's limit."
    ),
    # The relation exists, but in another BigQuery location than the one the
    # connection's queries run in; re-synchronising the schema would not help.
    SourceFault.LOCATION_MISMATCH: (
        "A dataset this query reads is stored in a different location from the "
        "one the model's source connection runs queries in. Set the "
        "connection's location to the dataset's location."
    ),
    SourceFault.POOL_EXHAUSTED: (
        "A connection to the source did not become available in time. Try again shortly."
    ),
    SourceFault.CANCELLED: (
        "The source database cancelled this query before it completed."
    ),
    SourceFault.UNKNOWN: (
        "The query could not be completed by the source database. The details "
        "have been recorded in the query log for your administrator."
    ),
}

# SQLSTATE is the strongest signal available and needs no text matching at all.
# Exact codes win over their class.
_SQLSTATE_EXACT: dict[str, SourceFault] = {
    "42P01": SourceFault.OBJECT_MISSING,   # undefined_table
    "42703": SourceFault.OBJECT_MISSING,   # undefined_column
    "42704": SourceFault.OBJECT_MISSING,   # undefined_object
    "42883": SourceFault.FUNCTION_MISSING,  # undefined_function (Bug-10278)
    "42P02": SourceFault.OBJECT_MISSING,   # undefined_parameter
    "42501": SourceFault.PERMISSION_DENIED,  # insufficient_privilege
    "42803": SourceFault.UNAGGREGATED_COLUMN,  # grouping_error (Bug-10298)
    "57014": SourceFault.CANCELLED,          # query_canceled
    "57P01": SourceFault.UNREACHABLE,        # admin_shutdown
    "57P02": SourceFault.UNREACHABLE,        # crash_shutdown
    "57P03": SourceFault.UNREACHABLE,        # cannot_connect_now
}

_SQLSTATE_CLASS: dict[str, SourceFault] = {
    "08": SourceFault.UNREACHABLE,        # connection exception
    "58": SourceFault.UNREACHABLE,        # system error (io)
    "28": SourceFault.PERMISSION_DENIED,  # invalid authorization
    "3D": SourceFault.OBJECT_MISSING,     # invalid_catalog_name
    "3F": SourceFault.OBJECT_MISSING,     # invalid_schema_name
    "42": SourceFault.INVALID_QUERY,      # syntax / access rule violation
    "22": SourceFault.INVALID_QUERY,      # data exception
    "0A": SourceFault.INVALID_QUERY,      # feature_not_supported
    "53": SourceFault.RESOURCE_LIMIT,     # insufficient_resources
    "54": SourceFault.RESOURCE_LIMIT,     # program_limit_exceeded
    "57": SourceFault.UNKNOWN,            # other operator intervention
}

# Fallback for sources that do not report SQLSTATE (BigQuery, Snowflake, Spark
# and the driver-agnostic wrappers around them). These patterns choose a
# CATEGORY only. They never contribute text to the reply, so an over-broad or
# missed match changes which safe sentence is returned and nothing more.
# Ordered: the first match wins.
_KEYWORD_RULES: tuple[tuple[re.Pattern[str], SourceFault], ...] = (
    (re.compile(
        r"connection (?:refused|reset|timed out|to server)"
        r"|could not connect|server closed the connection"
        r"|network is unreachable|name or service not known"
        r"|connection is closed|no route to host|terminating connection due to",
        re.IGNORECASE), SourceFault.UNREACHABLE),
    (re.compile(
        r"permission denied|access denied|not authori[sz]ed"
        r"|insufficient privilege|forbidden",
        re.IGNORECASE), SourceFault.PERMISSION_DENIED),
    (re.compile(
        r"function .{0,200}? does not exist|unrecognized function"
        r"|function not found|unknown function|function .{0,200}? not found",
        re.IGNORECASE), SourceFault.FUNCTION_MISSING),
    # Bug-11099: BigQuery's unsupported type is a statement limitation,
    # rather than a missing table or column in the model's source.
    (re.compile(r"\btype not found\s*:", re.IGNORECASE), SourceFault.INVALID_QUERY),
    # BigQuery's location-scoped not-found does not establish absence: the
    # relation may be stored in another location.
    (re.compile(r"was not found in location", re.IGNORECASE), SourceFault.UNKNOWN),
    (re.compile(
        r"does not exist|not found|unknown (?:table|column|field|database)"
        r"|invalid (?:table|object|identifier)|no such (?:table|column)",
        re.IGNORECASE), SourceFault.OBJECT_MISSING),
    (re.compile(
        r"must appear in the GROUP BY clause|neither grouped nor aggregated"
        r"|not in GROUP BY",
        re.IGNORECASE), SourceFault.UNAGGREGATED_COLUMN),
    # BigQuery refuses a job over maximum_bytes_billed with "Query exceeded
    # limit for bytes billed: N. M or higher required." Matched before the
    # generic capacity pattern, which the same words would otherwise meet.
    (re.compile(r"exceeded limit for bytes billed", re.IGNORECASE), SourceFault.COST_LIMIT),
    (re.compile(
        r"out of memory|too many connections|resources exceeded"
        r"|quota exceeded|exceeded .{0,40}limit|disk (?:is )?full",
        re.IGNORECASE), SourceFault.RESOURCE_LIMIT),
    (re.compile(
        r"cancell?ed|canceling statement",
        re.IGNORECASE), SourceFault.CANCELLED),
    (re.compile(
        r"syntax error|type mismatch|cannot be cast|invalid input syntax"
        r"|could not be parsed",
        re.IGNORECASE), SourceFault.INVALID_QUERY),
)


def integrity_constraint_name(exc: BaseException) -> str | None:
    """Read a reported constraint name through SQLAlchemy's driver wrapper."""
    orig = getattr(exc, "orig", None)
    for source in (orig, getattr(orig, "__cause__", None), getattr(orig, "diag", None)):
        name = getattr(source, "constraint_name", None)
        if isinstance(name, str) and name:
            return name
    return None


def _sqlstate_of(exc: BaseException) -> str | None:
    """The SQLSTATE an exception carries, unwrapping driver wrappers.

    SQLAlchemy wraps the driver error in ``.orig``; asyncpg spells the code
    ``sqlstate`` and psycopg spells it ``pgcode``.
    """
    seen = 0
    candidate: BaseException | None = exc
    while candidate is not None and seen < 4:
        for attr in ("sqlstate", "pgcode"):
            code = getattr(candidate, attr, None)
            if isinstance(code, str) and len(code) == 5:
                return code.upper()
        candidate = getattr(candidate, "orig", None)
        seen += 1
    return None


def is_arithmetic_overflow_error(exc: BaseException) -> bool:
    """Recognise structured source overflow without overriding a SQLSTATE."""
    sqlstate = _sqlstate_of(exc)
    if sqlstate is not None:
        return sqlstate == "22003"
    try:
        from google.api_core.exceptions import BadRequest
    except ImportError:
        BadRequest = None
    candidate: BaseException | None = exc
    for _ in range(4):
        if candidate is None:
            break
        if BadRequest is not None and isinstance(candidate, BadRequest):
            if any(
                isinstance(entry, dict)
                and entry.get("reason") == "invalidQuery"
                and isinstance(entry.get("message"), str)
                and re.search(r"\binteger overflow\b", entry["message"], re.IGNORECASE)
                for entry in (candidate.errors or [])
            ):
                return True
        candidate = getattr(candidate, "orig", None)
    try:
        from databricks.sql.exc import ServerOperationError
    except ImportError:
        return False

    candidate = exc
    for _ in range(4):
        if candidate is None:
            break
        if isinstance(candidate, ServerOperationError):
            if getattr(candidate, "error_class", None) == "ARITHMETIC_OVERFLOW":
                return True
            message = candidate.message or ""
            if re.match(r"^(?:\[ARITHMETIC_OVERFLOW\]|Command failed: ARITHMETIC_OVERFLOW\s+-)", message):
                return True
        candidate = getattr(candidate, "orig", None)
    return False


def classify_source_error(exc: BaseException) -> SourceFault:
    """Classify an exception into one of the fixed fault kinds.

    Unrecognised is a first-class answer, not a failure: it returns
    ``UNKNOWN``, whose message is as safe as every other.
    """
    from shared.source_pool import SourcePoolExhaustedError

    if isinstance(exc, SourcePoolExhaustedError):
        return SourceFault.POOL_EXHAUSTED
    code = _sqlstate_of(exc)
    if code:
        exact = _SQLSTATE_EXACT.get(code)
        if exact is not None:
            return _missing_function_fault(exc) if exact is SourceFault.FUNCTION_MISSING else exact
        by_class = _SQLSTATE_CLASS.get(code[:2])
        if by_class is not None:
            return by_class

    if isinstance(exc, BigQueryLocationMismatchError):
        return SourceFault.LOCATION_MISMATCH
    bigquery_missing = bigquery_missing_relation(exc)
    if bigquery_missing is not None:
        return SourceFault.OBJECT_MISSING if bigquery_missing else SourceFault.UNKNOWN

    text = str(exc)
    for pattern, fault in _KEYWORD_RULES:
        if pattern.search(text):
            return _missing_function_fault(exc) if fault is SourceFault.FUNCTION_MISSING else fault
    return SourceFault.UNKNOWN


# Match the missing function's own name, not names in its arguments or the
# surrounding SQL. Classification still returns only a fixed safe message.
_QUANTILE_FUNCTION_NAME = re.compile(
    r'\bfunction\s*:?\s+(?:[\w"`]+\.)*["`]?(?:median|percentile_cont|percentile_disc)["`]?(?=\s|\(|$)',
    re.IGNORECASE,
)


def _missing_function_fault(exc: BaseException) -> SourceFault:
    candidate: BaseException | None = exc
    for _ in range(4):
        if candidate is None:
            break
        if _QUANTILE_FUNCTION_NAME.search(str(candidate)):
            return SourceFault.QUANTILE_UNSUPPORTED
        candidate = getattr(candidate, "orig", None)
    return SourceFault.FUNCTION_MISSING


# The HTTP status a client gets for each fault kind. A statement the source
# rejects, or one the connection's cost limit refuses, is the caller's to
# change (422); a source that cannot be reached or
# ran out of capacity is temporary (503); a cancelled statement timed out
# (504); a source object, function or permission missing is a server-side
# configuration fault (502).
CLIENT_STATUS: dict[SourceFault, int] = {
    SourceFault.UNREACHABLE: 503,
    SourceFault.RESOURCE_LIMIT: 503,
    SourceFault.COST_LIMIT: 422,
    SourceFault.LOCATION_MISMATCH: 502,
    SourceFault.POOL_EXHAUSTED: 503,
    SourceFault.CANCELLED: 504,
    SourceFault.UNAGGREGATED_COLUMN: 422,
    SourceFault.INVALID_QUERY: 422,
    SourceFault.OBJECT_MISSING: 502,
    SourceFault.FUNCTION_MISSING: 502,
    SourceFault.QUANTILE_UNSUPPORTED: 422,
    SourceFault.PERMISSION_DENIED: 502,
    SourceFault.UNKNOWN: 502,
}


def client_safe_error(exc: BaseException) -> str:
    """The message a client may see for an error we did not author.

    The fixed message for the fault kind, followed by the source's own error
    code (SQLSTATE) when it reports one. The source's text is not included:
    it names physical tables and columns; it is kept in the service log and
    the query-failure record.
    """
    message = CLIENT_MESSAGES[classify_source_error(exc)]
    code = _sqlstate_of(exc)
    if code:
        return f"{message} (Source error code {code}.)"
    return message


def client_status_code(exc: BaseException) -> int:
    """The HTTP status for an error we did not author."""
    return CLIENT_STATUS[classify_source_error(exc)]


# What a service tells its caller when a source query ran past its time limit.
SOURCE_QUERY_TIMED_OUT = "The source query timed out."


def reports_query_timeout(message: object) -> bool:
    """Whether a service's failure text says the source query ran out of time."""
    return isinstance(message, str) and (
        SOURCE_QUERY_TIMED_OUT in message or CLIENT_MESSAGES[SourceFault.CANCELLED] in message
    )


# A refresh job that fails records the failure on its run and returns the run
# instead of raising. The recorded text is the source's or driver's own and
# stays in the refresh history, which only the model's modellers read.
RECORDED_REFRESH_FAILURE = (
    "The refresh did not complete. The reason is recorded in the refresh "
    "history, which the model's modellers can read."
)


def client_safe_recorded_failure(recorded: str | None) -> str | None:
    """The message a client may see for a refresh failure recorded on its run.

    The recorded text is never classified or quoted: it may be an authored
    reason or a driver's diagnostic, and the two cannot be told apart once
    stored. None when nothing was recorded.
    """
    return RECORDED_REFRESH_FAILURE if recorded else None
