"""A balance (semi-additive measure) is asked for by name, never as SUM (Bug-11344).

The query router applies the model's rule to a measure selected by name: per
date the members are added, then the closing date is taken. A written SUM is
an explicit request for a plain sum across dates. Checked live on modely:
account_balance by country is 368,107.77 for AE by name and 384,569,734.31 as
SUM; the total by name needs GROUP BY ().
"""
from __future__ import annotations

import json

import pytest

from src.exec.query import _is_semi_additive, build_sql
from src.tools.spec import parse_tool_call

pytestmark = pytest.mark.unit


def _call(measures, dimensions, having=()):
    return parse_tool_call(json.dumps({"query": {
        "model_id": "58118363-b947-4c40-8edb-baf9f486c230", "measures": measures,
        "dimensions": dimensions, "where": [], "having": list(having), "sort": [],
    }}))


AGGS = {"account_balance": "SUM", "base_amount": "SUM"}
DIRECT = {"account_balance"}


def test_a_balance_by_a_dimension_is_selected_by_name():
    sql = build_sql("modely", _call(["account_balance", "base_amount"], ["country_code"]), AGGS, (), DIRECT)
    assert '"account_balance"' in sql and 'SUM("account_balance")' not in sql
    assert 'SUM("base_amount")' in sql  # an ordinary measure keeps its aggregation
    assert 'GROUP BY "country_code"' in sql


def test_a_balance_total_has_an_explicit_empty_grouping():
    sql = build_sql("modely", _call(["account_balance"], []), AGGS, (), DIRECT)
    assert sql.startswith('SELECT "account_balance" FROM "modely"')
    assert "GROUP BY ()" in sql


def test_an_ordinary_total_is_unchanged():
    sql = build_sql("modely", _call(["base_amount"], []), AGGS, (), DIRECT)
    assert 'SUM("base_amount")' in sql and "GROUP BY" not in sql


@pytest.mark.parametrize("behavior, expected", [
    ("last_non_empty", True), ("average", True), ("none", False), ("", False), (None, False),
])
def test_which_settings_make_a_measure_a_balance(behavior, expected):
    assert _is_semi_additive(behavior) is expected


# Bug-11586: a balance threshold filters on the balance, not on its sum over dates.
@pytest.mark.parametrize("dimensions", [["country_code"], []])
def test_a_balance_threshold_filters_the_balance_by_name(dimensions):
    having = [{"name": "account_balance", "op": "gt", "value": 1000000},
              {"name": "base_amount", "op": "gt", "value": 10}]
    sql = build_sql("modely", _call(["account_balance", "base_amount"], dimensions, having),
                    AGGS, (), DIRECT)
    clause = sql.split(" HAVING ", 1)[1]
    assert '"account_balance" > 1000000' in clause
    assert 'SUM("account_balance")' not in sql
    assert 'SUM("base_amount") > 10' in clause  # an ordinary measure keeps its aggregation
