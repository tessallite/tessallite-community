"""Bug-9745 (review F2) — a source error must not name physical identifiers.

The first fix mapped a missing ROW-SECURITY column to a typed non-disclosing
response on the normal execute path and deliberately left every other column
error verbatim as "operational help". That was inconsistent with the boundary
the service already enforces (``api/_sql_disclosure`` exists to protect exactly
these names), and it was incomplete: member discovery and the routing catch-all
built their own 502 from the shared sanitizer, so the same driver text reached
callers through a different door.

The second fix subtracted the known-bad shapes from the native text with a
regular expression. That left the native text as the DEFAULT output, so every
message shape nobody had written a pattern for was still a leak.

This is the third and structural fix: the reply is CHOSEN from a fixed set and
never BUILT from the exception. These tests hold that property — including for
inputs the classifier does not recognise, which is the case the previous two
designs got wrong.
"""
from __future__ import annotations

import pytest

from shared.error_sanitizer import (
    CLIENT_MESSAGES,
    SourceFault,
    classify_source_error,
    client_safe_error,
)

FIXED_MESSAGES = set(CLIENT_MESSAGES.values())


class _PgError(Exception):
    """An exception carrying a SQLSTATE the way asyncpg does."""

    def __init__(self, message, sqlstate):
        super().__init__(message)
        self.sqlstate = sqlstate


class _Wrapped(Exception):
    """A SQLAlchemy-style wrapper holding the driver error in ``.orig``."""

    def __init__(self, message, orig):
        super().__init__(message)
        self.orig = orig


# --- the property that makes this design different --------------------------

@pytest.mark.parametrize("raw", [
    'column "nonexistent_dimension_xyz" does not exist',
    'relation "reporting.fact_sales" does not exist',
    'table "customer_pii" does not exist',
    'schema "restricted" does not exist',
    'Table "acme-prod:warehouse.salaries" was not found in location EU',
    "postgresql://user:pw@10.0.0.4:5432/prod — connection refused",
    '/srv/tessallite/src/routing/router.py:812: AssertionError: SELECT '
    'salary FROM hr.employees',
    "permission denied for table hr_salaries",
    "an entirely unrecognised failure from some future driver",
    "",
])
def test_the_reply_is_always_one_of_the_fixed_messages(raw):
    """Whatever goes in, what comes out is a constant from the table.

    This is the guard the two earlier designs could not have passed: it holds
    for inputs nobody anticipated, because the input never reaches the output.
    """
    assert client_safe_error(Exception(raw)) in FIXED_MESSAGES


@pytest.mark.parametrize("secret", [
    "nonexistent_dimension_xyz", "fact_sales", "customer_pii", "restricted",
    "salaries", "hr_salaries", "10.0.0.4", "postgresql://", "router.py",
    "acme-prod",
])
def test_no_identifier_from_the_exception_survives(secret):
    out = client_safe_error(Exception(
        f'relation "{secret}" does not exist at {secret} via {secret}'
    ))
    assert secret not in out


def test_the_specific_reported_leak():
    """The live-reproduced case: a row-security rule's internal column name."""
    out = client_safe_error(
        Exception('column "nonexistent_dimension_xyz" does not exist')
    )
    assert "nonexistent_dimension_xyz" not in out
    assert out == CLIENT_MESSAGES[SourceFault.OBJECT_MISSING]


# --- classification: precision, never disclosure ----------------------------

@pytest.mark.parametrize("sqlstate,expected", [
    ("42P01", SourceFault.OBJECT_MISSING),     # undefined_table
    ("42703", SourceFault.OBJECT_MISSING),     # undefined_column
    ("42883", SourceFault.FUNCTION_MISSING),   # undefined_function (Bug-10278)
    ("42501", SourceFault.PERMISSION_DENIED),  # insufficient_privilege
    ("57014", SourceFault.CANCELLED),          # query_canceled
    ("08006", SourceFault.UNREACHABLE),        # connection_failure
    ("28000", SourceFault.PERMISSION_DENIED),  # invalid_authorization
    ("3F000", SourceFault.OBJECT_MISSING),     # invalid_schema_name
    ("42601", SourceFault.INVALID_QUERY),      # syntax_error
    ("53200", SourceFault.RESOURCE_LIMIT),     # out_of_memory
])
def test_sqlstate_decides_the_category(sqlstate, expected):
    """SQLSTATE needs no text matching, so it cannot drift with driver wording."""
    assert classify_source_error(_PgError("anything at all", sqlstate)) is expected


def test_bug_10278_missing_function_is_not_reported_as_a_missing_column():
    """Bug-10278: an undefined function without a SQLSTATE (wrapped text) is
    classified as a missing function, and the reply names neither the
    function nor a table or column."""
    out = client_safe_error(
        Exception("function safe_div(numeric, numeric) does not exist")
    )
    assert out == CLIENT_MESSAGES[SourceFault.FUNCTION_MISSING]
    assert "safe_div" not in out
    assert "table or column" not in out


def test_bug_11099_unknown_type_is_a_safe_statement_fault():
    from shared.error_sanitizer import client_status_code

    exc = Exception("400 Type not found: TIMETZ at [3:109]")
    assert classify_source_error(exc) is SourceFault.INVALID_QUERY
    assert client_status_code(exc) == 422
    assert client_safe_error(exc) == CLIENT_MESSAGES[SourceFault.INVALID_QUERY]
    assert "TIMETZ" not in client_safe_error(exc)


@pytest.mark.parametrize("function", ["median", "percentile_cont", "percentile_disc"])
@pytest.mark.parametrize("wrapped", [False, True])
def test_missing_quantile_function_explains_the_database_limit_without_disclosure(function, wrapped):
    from shared.error_sanitizer import client_status_code

    exc = _PgError(f'function private_schema.{function}(double precision, secret_type) does not exist', "42883")
    if wrapped:
        exc = _Wrapped("driver wrapper", exc)
    message = client_safe_error(exc)
    assert message.startswith("Median and percentile are not supported by the database.")
    assert message.endswith("(Source error code 42883.)")
    assert "private_schema" not in message and "secret_type" not in message
    assert client_status_code(exc) == 422


@pytest.mark.parametrize("raw", [
    "Unknown function PERCENTILE_CONT",
    "Unrecognized function: MEDIAN",
    "function percentile_disc not found",
])
def test_missing_quantile_function_without_sqlstate_has_the_same_clear_error(raw):
    assert client_safe_error(Exception(raw)) == "Median and percentile are not supported by the database."


def test_an_unrelated_missing_function_does_not_take_the_quantile_message_from_its_arguments():
    error = _PgError("function custom_report(median, percentile_cont) does not exist", "42883")
    assert classify_source_error(error) is SourceFault.FUNCTION_MISSING


@pytest.mark.parametrize("exc", [
    _PgError("anything", "42803"),
    Exception('column "modely.avg_base_amount" must appear in the GROUP BY clause'),
    Exception("SELECT list expression references t.x which is neither grouped nor aggregated"),
])
def test_bug_10298_grouping_error_is_not_reported_as_schema_drift(exc):
    """Bug-10298: a measure inside a subquery with GROUP BY is a query-shape
    problem; the reply told users the model no longer matched the source."""
    out = client_safe_error(exc)
    assert out.startswith(CLIENT_MESSAGES[SourceFault.UNAGGREGATED_COLUMN])
    assert "schema" not in out
    assert "avg_base_amount" not in out


def test_the_source_error_code_is_shown_and_its_text_is_not():
    """The fixed message carries the source's SQLSTATE so the caller can look
    it up; the native text (physical names) is not included. A statement the
    source rejects is a 422, an unreachable source a 503."""
    from shared.error_sanitizer import client_status_code

    exc = _PgError('column "secret_table.secret_col" must appear in the GROUP BY clause', "42803")
    out = client_safe_error(exc)
    assert out.endswith("(Source error code 42803.)")
    assert "secret" not in out
    assert client_status_code(exc) == 422
    assert client_status_code(Exception("connection refused")) == 503


def test_sqlstate_is_read_through_a_driver_wrapper():
    """SQLAlchemy hides the driver error in ``.orig``; the code is still found."""
    wrapped = _Wrapped("(asyncpg.UndefinedTableError) ...", _PgError("x", "42P01"))
    assert classify_source_error(wrapped) is SourceFault.OBJECT_MISSING


@pytest.mark.parametrize("raw,expected", [
    ("connection refused", SourceFault.UNREACHABLE),
    ("could not connect to server", SourceFault.UNREACHABLE),
    ("permission denied for table x", SourceFault.PERMISSION_DENIED),
    # The location-scoped report alone does not establish absence.
    ("Not found: Table acme:ds.t was not found in location EU",
     SourceFault.UNKNOWN),
    ("Resources exceeded during query execution", SourceFault.RESOURCE_LIMIT),
    ("canceling statement due to user request", SourceFault.CANCELLED),
    ("syntax error at or near SELECT", SourceFault.INVALID_QUERY),
])
def test_sources_without_sqlstate_are_classified_on_wording(raw, expected):
    """BigQuery, Snowflake and Spark report no SQLSTATE."""
    assert classify_source_error(Exception(raw)) is expected


def test_bigquery_not_found_is_missing_only_when_the_catalogue_confirms_it():
    """Bug-14804: a table in another location is not reported as missing."""
    from google.api_core.exceptions import NotFound

    from shared.error_sanitizer import (
        BigQueryLocationMismatchError,
        BigQueryRelationMissingError,
        client_status_code,
    )

    message = "Not found: Table acme:ds.t was not found in location US"
    report = NotFound(message, errors=[{"reason": "notFound", "message": message}])
    assert classify_source_error(report) is SourceFault.UNKNOWN
    assert classify_source_error(BigQueryRelationMissingError(message)) is SourceFault.OBJECT_MISSING
    mismatch = BigQueryLocationMismatchError(f"{message}; the relation is stored in location EU")
    assert client_safe_error(mismatch) == CLIENT_MESSAGES[SourceFault.LOCATION_MISMATCH]
    assert client_status_code(mismatch) == 502


def test_a_cost_cap_refusal_is_reported_as_the_cost_cap():
    """Bug-14796: the source refusing a query over the connection's cost cap
    is a request the user can narrow, not a temporary capacity problem."""
    from shared.error_sanitizer import client_status_code

    exc = Exception(
        "400 Query exceeded limit for bytes billed: 5000000000. 8000000000 or higher required."
    )
    assert client_safe_error(exc) == CLIENT_MESSAGES[SourceFault.COST_LIMIT]
    assert "8000000000" not in client_safe_error(exc)
    assert client_status_code(exc) == 422


def test_an_unrecognised_error_is_a_first_class_answer():
    """Unknown is a category with a safe message, not a fall-through to raw text."""
    fault = classify_source_error(Exception("something nobody has seen before"))
    assert fault is SourceFault.UNKNOWN
    assert client_safe_error(Exception("something nobody has seen before")) == (
        CLIENT_MESSAGES[SourceFault.UNKNOWN]
    )


def test_every_fault_has_a_message():
    """A new fault kind cannot be added without its outward message."""
    for fault in SourceFault:
        assert CLIENT_MESSAGES.get(fault), f"{fault} has no client message"


def test_no_message_contains_a_placeholder():
    """Nothing in the table is interpolated at call time."""
    for message in CLIENT_MESSAGES.values():
        assert "{" not in message and "%s" not in message
