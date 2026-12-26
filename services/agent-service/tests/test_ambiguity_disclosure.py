"""Ambiguous-term policy: planner discloses the field it chose for a term that
matched several fields; the plan persists it, the narrator states it, the
judge accepts a disclosed consistent choice and expects the disclosure.

The tie-break itself stays with the planner LLM (user decision 2026-09-16):
code cannot tell a prefix from a word in ``post_transaction_date``. Nothing
here changes execution; the payload is additive.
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
    parse_ambiguity,
    parse_tool_call,
)

MODEL_ID = "58118363-b947-4c40-8edb-baf9f486c230"
AMBIGUITY = [{
    "term": "the UK",
    "chosen": "country_code",
    "alternatives": ["counterparty_country_code", "iban_country_code"],
    "reason": "country_code has no prefix; the previous plan used it for the same term",
}]


def _query_body(**extra):
    body = {
        "model_id": MODEL_ID, "measures": ["base_amount"], "dimensions": ["city_name"],
        "where": [{"name": "country_code", "op": "eq", "value": "GB"}],
        "having": [], "sort": [],
    }
    body.update(extra)
    return json.dumps({"query": body})


# ── planner output contract (additive) ────────────────────────────────────


def test_query_plan_with_ambiguity_is_parsed_and_persisted_in_the_plan_dict():
    call = parse_tool_call(_query_body(ambiguity=AMBIGUITY))
    assert isinstance(call, QueryToolCall)
    assert call.ambiguity == AMBIGUITY
    assert _plan_dict(call)["query"]["ambiguity"] == AMBIGUITY


def test_query_plan_without_ambiguity_is_unchanged():
    call = parse_tool_call(_query_body())
    assert call.ambiguity == []
    assert "ambiguity" not in _plan_dict(call)["query"]




def test_wrong_ambiguity_container_is_rejected_but_malformed_entries_are_dropped():
    with pytest.raises(ToolCallParseError, match="ambiguity.*list"):
        parse_ambiguity("not a list")
    assert parse_ambiguity([{"term": "x"}, "junk", {"chosen": "y"}]) == []
    kept = parse_ambiguity([{
        "term": "  the UK ", "chosen": "country_code",
        "alternatives": ["country_code", 3, " iban_country_code "], "reason": None,
    }])
    assert kept == [{
        "term": "the UK", "chosen": "country_code",
        "alternatives": ["iban_country_code"], "reason": "",
    }]
    too_many = [{"term": f"t{i}", "chosen": "c"} for i in range(20)]
    assert len(parse_ambiguity(too_many)) == 8


def test_planner_prompt_states_the_resolution_order_and_the_disclosure():
    rules = " ".join(_TERM_RESOLUTION_RULES.split())
    for fragment in (
        "closest to what the question says",
        "glossary definition closest to the user's question and intention",
        "latest takes precedence",
        "no prefix, then the shorter prefix",
        "no suffix, then the shorter suffix",
        "alphabetical order",
        "Never add the alternatives as extra columns or filters",
        "Use the SAME chosen field everywhere",
        'If no candidate can answer the question, use "clarify"',
        "the assessment prerequisite in REQUEST CLASSIFICATION takes precedence",
        "a different conceptual spelling alone does not require confirmation",
    ):
        assert fragment in rules, fragment
    spec = " ".join(make_tool_spec().split())
    assert '"ambiguity"' in spec
    assert "AMBIGUITY DISCLOSURE" in spec


# ── narrator and judge payloads (outputs unchanged) ──────────────────────


def _execution() -> QueryExecution:
    return QueryExecution(
        sql="SELECT 1", columns=["city_name", "base_amount"],
        rows=[{"city_name": "London", "base_amount": 10.0}], rows_returned=1,
        route_type="source", routed_sql=None, aggregate_id=None, pocket_id=None,
        execution_ms=1,
    )


def test_narrator_prompt_carries_the_interpretation_only_when_declared():
    _, with_ambiguity = _build_narrate_prompt(
        "system", "base amount for the UK by city", _execution(), ambiguity=AMBIGUITY,
    )
    assert "Ambiguous terms resolved by the planner:" in with_ambiguity
    assert "'the UK' -> country_code (alternatives: counterparty_country_code, iban_country_code)" in with_ambiguity
    assert "State each interpretation in one short sentence" in with_ambiguity

    _, without = _build_narrate_prompt("system", "base amount by city", _execution())
    assert "Ambiguous terms" not in without
    assert "interpretation" not in without


def test_judge_accepts_a_disclosed_consistent_choice_and_expects_the_disclosure():
    text = " ".join(JUDGE_INSTRUCTIONS.split())
    assert 'an "ambiguity" list in the QUERY PLAN' in text
    assert "is NOT a query error" in text
    assert "if the plan declares ambiguity and the answer is silent about it" in text


# ── help pair ─────────────────────────────────────────────────────────────


def test_help_pair_documents_the_policy_in_both_formats():
    root = pathlib.Path(__file__).resolve().parents[3] / "help" / "agent"
    md = (root / "agent-chat.md").read_text(encoding="utf-8")
    html = (root / "agent-chat.html").read_text(encoding="utf-8")
    for text in (md, html):
        assert "How ambiguous terms are resolved" in text
        assert "never adds the other fields as extra columns or filters" in text
        assert "shortest name" in text and "alphabetical order" in text
        assert "tells you in one sentence" in text
