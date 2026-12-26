"""Mixed-currency policy: a money measure whose currency dimension says it is
recorded in several currencies is replaced by a single-currency measure when
one exists; otherwise the planner declares a ``currency_warnings`` entry, the
plan persists it, the narrator warns the user, and the judge expects the
warning. Nothing here changes execution; the payload is additive.
"""
from __future__ import annotations

import json
import pathlib

import pytest

from src.exec.query import QueryExecution
from src.judge.judge import JUDGE_INSTRUCTIONS
from src.narrate.narrate import _build_narrate_prompt
from src.pipeline import _plan_dict
from src.prompt.assembler import _TERM_RESOLUTION_RULES
from src.tools.spec import (
    QueryToolCall,
    ToolCallParseError,
    make_tool_spec,
    parse_currency_warnings,
    parse_tool_call,
)

MODEL_ID = "58118363-b947-4c40-8edb-baf9f486c230"
WARNINGS = [{
    "measure": "payment_amount",
    "currency_dimension": "payment_currency",
    "reason": "payment_amount is recorded in several currencies and no single-currency measure exists",
}]


def _query_body(**extra):
    body = {
        "model_id": MODEL_ID, "measures": ["payment_amount"], "dimensions": ["city_name"],
        "where": [], "having": [], "sort": [],
    }
    body.update(extra)
    return json.dumps({"query": body})


# ── planner output contract (additive) ────────────────────────────────────


def test_query_plan_with_currency_warnings_is_parsed_and_persisted():
    call = parse_tool_call(_query_body(currency_warnings=WARNINGS))
    assert isinstance(call, QueryToolCall)
    assert call.currency_warnings == WARNINGS
    assert _plan_dict(call)["query"]["currency_warnings"] == WARNINGS


def test_query_plan_without_currency_warnings_is_unchanged():
    call = parse_tool_call(_query_body())
    assert call.currency_warnings == []
    assert "currency_warnings" not in _plan_dict(call)["query"]




def test_wrong_currency_warning_container_is_rejected_but_bad_entries_are_dropped():
    with pytest.raises(ToolCallParseError, match="currency_warnings.*list"):
        parse_currency_warnings("payment_amount")
    assert parse_currency_warnings([
        "not a dict",
        {"measure": ""},
        {"currency_dimension": "payment_currency"},
        {"measure": "payment_amount", "currency_dimension": 7, "reason": None},
    ]) == [{"measure": "payment_amount", "currency_dimension": "", "reason": ""}]
    with pytest.raises(ToolCallParseError, match="currency_warnings.*list"):
        parse_tool_call(_query_body(currency_warnings={"measure": "x"}))


# ── planner prompt ────────────────────────────────────────────────────────


def test_planner_prompt_states_the_mixed_currency_rule():
    rules = " ".join(_TERM_RESOLUTION_RULES.split())
    for fragment in (
        "MIXED-CURRENCY MEASURES:",
        "a currency dimension's definition",
        "groups by that currency dimension, or filters it to one currency",
        "look in AVAILABLE MODELS for a conformant measure",
        "use it instead of the original measure",
        'add a "currency_warnings" entry',
    ):
        assert fragment in rules, fragment
    spec = " ".join(make_tool_spec().split())
    assert '"currency_warnings"' in spec
    assert "MIXED-CURRENCY MEASURES" in spec


# ── narrator and judge payloads ───────────────────────────────────────────


def _execution() -> QueryExecution:
    return QueryExecution(
        sql="SELECT 1", columns=["city_name", "payment_amount"],
        rows=[{"city_name": "London", "payment_amount": 10.0}], rows_returned=1,
        route_type="source", routed_sql=None, aggregate_id=None, pocket_id=None,
        execution_ms=1,
    )


def test_narrator_prompt_warns_only_when_declared():
    _, with_warning = _build_narrate_prompt(
        "system", "payments by city", _execution(), currency_warnings=WARNINGS,
    )
    assert "Mixed-currency measures reported by the planner:" in with_warning
    assert "payment_amount (currency field: payment_currency)" in with_warning
    assert "MIXED-CURRENCY WARNING" in with_warning
    assert "Do not attach a currency symbol or code to that figure" in with_warning

    _, without = _build_narrate_prompt("system", "payments by city", _execution())
    assert "Mixed-currency" not in without
    assert "MIXED-CURRENCY" not in without




def test_judge_accepts_a_declared_warning_and_expects_it_in_the_answer():
    text = " ".join(JUDGE_INSTRUCTIONS.split())
    assert 'a "currency_warnings" list in the QUERY PLAN' in text
    assert "That is NOT a query error" in text
    assert "if the answer is silent about it, reduce the narration score" in text


# ── help pair ─────────────────────────────────────────────────────────────


def test_help_pair_documents_the_policy_in_both_formats():
    root = pathlib.Path(__file__).resolve().parents[3] / "help" / "agent"
    md = (root / "agent-chat.md").read_text(encoding="utf-8")
    html = (root / "agent-chat.html").read_text(encoding="utf-8")
    for text in (md, html):
        assert "Amounts in more than one currency" in text
        assert "adds different currencies" in text
