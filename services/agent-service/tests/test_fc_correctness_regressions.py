"""Regression guards for final-correctness review FC-01..FC-05."""
from __future__ import annotations

import json
from unittest.mock import MagicMock
from uuid import UUID

import pytest

from src.planning.quality import _day_ordinal, _timestamp_sort_key
from src.planning.roles import _temporal_part_notes
from src.planning.validation import ModelFieldIndex, _validate_query_like
from src.tools.expressions import normalize_projections
from src.tools.spec import QueryToolCall, parse_tool_call


def _exec(rows, columns):
    return MagicMock(
        rows=rows,
        columns=columns,
        rows_returned=len(rows),
        truncated=False,
        sql="SELECT ...",
        routed_sql="SELECT ...",
        route_type="source",
    )






def test_fc02_dow_is_not_month_part():
    notes = _temporal_part_notes("dow")
    assert "month_part" not in notes
    assert "dow_part" in notes


def test_fc03_calendar_day_ordinal_no_false_month_pad():
    assert _day_ordinal("2026-03-01") - _day_ordinal("2026-02-28") == 1
    assert _day_ordinal("2024-03-01") - _day_ordinal("2024-02-29") == 1


def test_fc03_timestamp_sort_key_orders_same_day():
    early = _timestamp_sort_key("2026-09-18T01:00:00")
    late = _timestamp_sort_key("2026-09-18T14:00:00")
    assert early is not None and late is not None
    assert early < late


def test_fc05_projection_alias_sortable_and_referable():
    mid = "00000000-0000-0000-0000-000000000001"
    q = QueryToolCall(
        model_id=mid,
        measures=["revenue", "cost"],
        dimensions=[],
        where=[],
        having=[],
        sort=[{"name": "profit", "direction": "desc"}],
        limit=100,
    )
    q.projection_refs = normalize_projections(
        [
            {
                "expr": {
                    "arith": "sub",
                    "left": {"field": "revenue"},
                    "right": {"field": "cost"},
                },
                "alias": "profit",
            }
        ],
        set(),
    )
    idx = ModelFieldIndex(
        model_id=mid,
        measures=frozenset({"revenue", "cost"}),
        dimensions=frozenset(),
        filterable_where=frozenset({"revenue", "cost"}),
        sortable=frozenset({"revenue", "cost"}),
    )
    issues = _validate_query_like(
        call=q,
        indexes={mid: idx},
        allowed_model_ids={UUID(mid)},
        path="query",
    )
    assert not any(
        i.reason == "field_not_sortable" and i.field_name == "profit" for i in issues
    )
