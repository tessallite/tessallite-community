"""Bug-10384 (A3-06): a composed request never silently drops requested totals.

``grouping_sets`` is a JSON execute control, not SQL, so the composition
validator never saw it and each child was sent without it: the response held
the detail rows only. The composition now refuses before any child work; the
XMLA gateway answers that refusal with one query per subtotal grain.

Test escape: the composed-request validator was only given the parsed SQL.
Guard: this module drives ``prepare_selected_semantic_program`` with the body.
"""
from __future__ import annotations

import types
import uuid
from unittest.mock import MagicMock

import pytest

from shared.auth.middleware import CurrentUser
from src.composition.semantic_program import prepare_selected_semantic_program
from src.ir.logical_query import UnsupportedComposedQueryError
from src.parsing.sql_parser import parse_sql_to_ir

pytestmark = pytest.mark.unit


def _selected() -> types.SimpleNamespace:
    return types.SimpleNamespace(
        model=types.SimpleNamespace(slug="sales"),
        shape=types.SimpleNamespace(conformed_dimensions=[], dimensions=[], measures=[]),
        declaration={"ordinary_derived": True},
        semantic_program={
            "kind": "table_program",
            "operands": [],
            "combine": {"const": 1},
            "output": {"shape": "row_aligned", "columns": [], "alignment": []},
        },
    )


async def _prepare(body):
    db = MagicMock()
    parent = parse_sql_to_ir(
        "SELECT region, SUM(actual), SUM(budget) FROM sales GROUP BY region",
        str(uuid.uuid4()),
    )
    try:
        return await prepare_selected_semantic_program(
            _selected(), body, parent, db,
            principal=None,
            current_user=CurrentUser("user-1", "tenant-1", "analyst@example.com"),
            user_identity="analyst@example.com",
            tenant_id="tenant-1",
        )
    finally:
        assert db.method_calls == [], "refusal must precede any database work"


@pytest.mark.asyncio
async def test_grouping_sets_on_a_composed_request_are_refused_before_child_work():
    body = types.SimpleNamespace(grouping_sets=[["region"], []], caption_dimensions=None)
    with pytest.raises(UnsupportedComposedQueryError, match="grouping sets"):
        await _prepare(body)


@pytest.mark.asyncio
async def test_a_composed_request_without_grouping_sets_reaches_the_shape_checks():
    """Control: without the control, validation continues to the ordinary
    parent-shape checks (which refuse this empty fixture for their own reason)."""
    body = types.SimpleNamespace(grouping_sets=None, caption_dimensions=None)
    with pytest.raises(UnsupportedComposedQueryError) as exc:
        await _prepare(body)
    assert "grouping sets" not in str(exc.value)
