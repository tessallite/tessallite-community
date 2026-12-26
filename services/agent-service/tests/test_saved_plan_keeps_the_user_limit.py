"""A saved plan keeps whether the user asked for its limit (Bug-11347).

A follow-up runs the saved plan again; it must keep the same row scope, so a
limit the user asked for stays the user's, and a system cap stays a cap.
"""
from __future__ import annotations

import json

import pytest

from src.pipeline import _plan_dict
from src.tools.spec import parse_tool_call

pytestmark = pytest.mark.unit


def _call(**limit):
    return parse_tool_call(json.dumps({"query": {
        "model_id": "58118363-b947-4c40-8edb-baf9f486c230", "measures": ["revenue"],
        "dimensions": ["period"], "where": [], "having": [],
        "sort": [{"name": "period", "direction": "desc"}], **limit,
    }}))


@pytest.mark.parametrize("explicit", [True, False])
def test_the_limit_and_its_origin_survive_saving_and_reading_back(explicit):
    original = _call(limit=3, limit_explicit=explicit)
    saved = json.loads(json.dumps(_plan_dict(original), default=str))
    again = parse_tool_call(json.dumps(saved))
    assert (again.limit, again.limit_explicit) == (3, explicit)


def test_a_plan_saved_before_the_flag_existed_reads_as_not_asked_by_the_user():
    saved = _plan_dict(_call(limit=3, limit_explicit=True))
    saved["query"].pop("limit_explicit")
    again = parse_tool_call(json.dumps(saved, default=str))
    assert (again.limit, again.limit_explicit) == (3, False)
