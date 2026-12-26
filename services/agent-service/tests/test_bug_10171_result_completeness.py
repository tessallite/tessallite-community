from types import SimpleNamespace

import json

from src.result_meta import (
    derived_result_meta,
    execution_result_meta,
    unknown_result_meta,
)
from src.tools.spec import QueryToolCall


def _execution(*, rows: int, cap: int, truncated: bool, has_more: bool):
    return SimpleNamespace(
        rows_returned=rows,
        applied_limit=cap,
        truncated=truncated,
        has_more=has_more,
    )


def test_default_cap_overflow_is_partial_with_lower_bound():
    meta = execution_result_meta(
        _execution(rows=100, cap=100, truncated=True, has_more=True),
        limit_explicit=False,
    )
    assert meta["completeness"] == "partial"
    assert meta["overflow"] is True
    assert meta["reasons"] == ["query_row_limit"]
    assert meta["total_rows"] is None
    assert meta["total_rows_lower_bound"] == 101
    assert meta["result_id"]


def test_intentional_top_n_is_complete_despite_source_has_more():
    meta = execution_result_meta(
        _execution(rows=10, cap=10, truncated=False, has_more=True),
        limit_explicit=True,
    )
    assert meta["completeness"] == "complete"
    assert meta["overflow"] is False
    assert meta["user_requested_limit"] == 10
    assert meta["total_rows"] == 10


def test_answer_reports_when_row_security_narrowed_it():
    """Owner decision Phase 3 Q5 (Bug-14004): the answer details carry the flag."""
    def meta(rules):
        execution = _execution(rows=3, cap=100, truncated=False, has_more=False)
        execution.security_rules_applied = rules
        return execution_result_meta(execution, limit_explicit=False)["narrowed_by_row_security"]

    assert meta(()) is False
    assert meta(("region-rule",)) is True
    assert meta(("__deny_all__",)) is True


def test_derived_metadata_propagates_contributing_partial_step():
    meta = derived_result_meta(
        [
            _execution(rows=100, cap=100, truncated=True, has_more=True),
            _execution(rows=1, cap=100, truncated=False, has_more=False),
        ],
        rows_returned=1,
    )
    assert meta["completeness"] == "partial"
    assert meta["reasons"] == ["input_row_limit"]
    assert meta["partial_step_indexes"] == [0]


def test_legacy_result_is_unknown_not_complete():
    meta = unknown_result_meta(rows_returned=50)
    assert meta["completeness"] == "unknown"
    assert meta["overflow"] is None
    assert meta["total_rows"] is None


def _planned(body: dict) -> QueryToolCall:
    """The planner's tool call, parsed exactly as the pipeline parses it."""
    from src.tools.spec import parse_tool_call

    return parse_tool_call(json.dumps({"query": body}))


_BASE = {
    "model_id": "00000000-0000-0000-0000-000000000001",
    "measures": ["base_amount"], "dimensions": ["city"],
    "where": [], "having": [], "sort": [],
}


def test_bug_10254_a_system_cap_is_never_reported_as_a_user_requested_limit():
    """Bug-10171 / Bug-10254 (R4-01, A01): limit provenance is the planner's
    structured ``limit_explicit``. A plan with no explicit limit - "break that
    by city", or "daily revenue for the last 12 months" - keeps the system cap,
    and an overflow is reported as partial, never as a complete top-N."""
    call = _planned({**_BASE, "limit": 100})
    assert call.limit_explicit is False
    meta = execution_result_meta(
        _execution(rows=100, cap=100, truncated=True, has_more=True),
        limit_explicit=call.limit_explicit,
    )
    assert meta["completeness"] == "partial"
    assert meta["limit_source"] == "system_default"
    assert meta["user_requested_limit"] is None
    assert meta["total_rows_lower_bound"] == 101


def test_bug_10254_a_planner_requested_top_n_is_honoured_as_planned():
    """A02: "For the last 12 months show the top 5 regions" - the planner
    emits limit=5 with limit_explicit; nothing re-reads the question, so the
    number is the planner's (clause order cannot change it) and the top-N is
    complete although the source has more rows."""
    call = _planned({**_BASE, "limit": 5, "limit_explicit": True})
    assert (call.limit, call.limit_explicit) == (5, True)
    meta = execution_result_meta(
        _execution(rows=5, cap=5, truncated=False, has_more=True),
        limit_explicit=call.limit_explicit,
    )
    assert meta["completeness"] == "complete"
    assert meta["limit_source"] == "user_requested"
    assert meta["user_requested_limit"] == 5
