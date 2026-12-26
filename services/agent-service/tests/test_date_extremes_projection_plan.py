"""Earliest/latest date questions are answered by MIN/MAX projections.

Live case (conversation ffc23acf, 2026-09-17): "maximum and minimum dates of
the transactions" was planned as the date dimension with limit 1 (blocked),
then as the full list of 367 dates (33 s; truncated on any model with more
than 1000 days). The tool spec already accepts a projection-only plan with
MIN/MAX of the date dimension; these tests pin that it parses, renders to
one aggregate row, and that the planner prompt teaches it.
"""
from __future__ import annotations

import json

from src.exec.query import build_sql
from src.prompt.assembler import _TASK_PREAMBLE
from src.tools.spec import parse_tool_call

MODEL = "11111111-1111-1111-1111-111111111111"


def _date_extremes_plan() -> dict:
    return {"query": {
        "model_id": MODEL, "measures": [], "dimensions": [], "where": [], "having": [],
        "sort": [], "limit": 1, "chart_type": "none",
        "projections": [
            {"expr": {"fn": "min", "args": [{"field": "business_date"}]}, "alias": "earliest_date"},
            {"expr": {"fn": "max", "args": [{"field": "business_date"}]}, "alias": "latest_date"},
        ],
    }}


def test_min_max_projection_only_plan_parses_and_renders_one_aggregate_row():
    call = parse_tool_call(json.dumps(_date_extremes_plan()))
    sql = build_sql("modely", call, {})
    assert sql.startswith(
        'SELECT MIN("business_date") AS "earliest_date", '
        'MAX("business_date") AS "latest_date" FROM "modely"'
    )
    assert "GROUP BY" not in sql
    assert sql.endswith("LIMIT 2")  # cap 1 plus the over-fetch sentinel


def test_planner_prompt_teaches_the_date_span_form():
    flat = " ".join(_TASK_PREAMBLE.split())
    assert "Date span" in flat
    assert '"fn": "min", "args": [{"field": "<date_dimension>"}]' in flat
    assert '"fn": "max", "args": [{"field": "<date_dimension>"}]' in flat
    assert "never list the dates" in flat.lower() or "do not list the dates" in flat.lower()
