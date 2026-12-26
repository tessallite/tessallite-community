"""Bug-11219 (GR2-05): a composite measure named bare in a grouped statement is
parsed as a dimension. The resolver selects the composite program from exactly
that recognition; the parent the composer validates must carry the same
classification, and the declared output must be a plain aggregate.

Guard: the parent handed to the composer is normalized, and the REAL composer
row validator accepts it (and still refuses the un-normalized parse).
Tier: T2 (broken query path).
"""
from __future__ import annotations

import dataclasses
import types
import uuid

import pytest

from src.api import routes
from src.composition.semantic_program import (
    PreparedSemanticAlignment,
    _validate_parent_row_request,
)
from src.parsing.sql_parser import parse_sql_to_ir

import src.api.qualified_grouping as qr_qualified_grouping
import src.semantic.snapshot_resolver as qr_snapshot_resolver

pytestmark = pytest.mark.asyncio

_RAW = 'SELECT region, gap FROM home_model GROUP BY region'


def _selected_program():
    return types.SimpleNamespace(
        model=types.SimpleNamespace(id="m1", slug="home_model"),
        shape=types.SimpleNamespace(
            measures=[
                types.SimpleNamespace(name="gap", default_agg="sum"),
            ],
        ),
        declaration={"id": "decl-1", "composite_measures": [{"measure": "gap"}],
                     "ordinary_derived": True},
        semantic_program={
            "kind": "composite_measure",
            "output": {
                "shape": "row_aligned",
                "columns": [{"name": "gap", "data_type": "numeric", "source": None}],
            },
        },
    )


async def test_the_parent_the_composer_sees_is_normalized_and_valid(monkeypatch):
    logical_query = parse_sql_to_ir(_RAW, "m1")
    assert logical_query.requested_dimensions == ["region", "gap"]  # parse reality

    captured: dict = {}

    async def _no_program(*a, **k):
        return None

    async def _fake_selected(*a, **k):
        return _selected_program()

    async def _fake_prepare(selected, body, parent, db, **kwargs):
        captured["parent"] = parent
        return types.SimpleNamespace()

    monkeypatch.setattr(qr_qualified_grouping, "_resolve_qualified_grouping", _no_program)
    monkeypatch.setattr(qr_snapshot_resolver, "resolve_ordinary_semantic_program_id", _no_program)
    monkeypatch.setattr('src.semantic.ordinary_programs.resolve_ordinary_composite_measure_program', _fake_selected)
    monkeypatch.setattr(qr_snapshot_resolver, "resolve_ordinary_separate_group_composition", _no_program)
    monkeypatch.setattr(
        "src.composition.semantic_program.prepare_selected_semantic_program",
        _fake_prepare,
    )

    body = types.SimpleNamespace(
        model_id="m1",
        expected_deployments=None,
        requested_group_for=lambda _mid: None,
    )
    await routes._prepare_composed_request(
        body,
        logical_query,
        object(),
        principal=None,
        current_user=types.SimpleNamespace(),
        service_scope_verified=False,
        user_identity="u@example.com",
        tenant_id="t1",
        persona=None,
    )

    parent = captured["parent"]
    assert parent.requested_dimensions == ["region"]
    assert parent.requested_measures == ["gap"]
    gap_projection = next(
        e for e in parent.select_expressions
        if (e.inner_column or "").casefold() == "gap"
    )
    assert gap_projection.classification == "analytical"
    assert gap_projection.agg_function == "sum"
    assert gap_projection.alias == "gap"

    # The REAL composer validator accepts the normalized parent…
    alignment = (
        PreparedSemanticAlignment(
            conformed_dimension_id="cd-1",
            grain_rank=0,
            binding_id=None,
            dimension_id="d-region",
            key_column_id=None,
            key_column_name="region",
            key_data_type="text",
            key_table_id=None,
            compatibility="conformed",
            model_id="m1",
            fact_group_id=None,
            dimension_name="region",
            semantic_key="region",
        ),
    )
    columns, projections = _validate_parent_row_request(
        parent,
        program=_selected_program().semantic_program,
        output_alignment=alignment,
        ordinary=True,
    )
    assert columns == ("gap",)
    assert {p.public_label for p in projections} == {"region", "gap"}

    # …and still refuses the un-normalized parse (the composite as a dimension).
    with pytest.raises(Exception, match="parent dimensions"):
        _validate_parent_row_request(
            logical_query,
            program=_selected_program().semantic_program,
            output_alignment=alignment,
            ordinary=True,
        )


async def _captured_parent(monkeypatch, raw: str):
    captured: dict = {}

    async def _no_program(*a, **k):
        return None

    async def _fake_selected(*a, **k):
        return _selected_program()

    async def _fake_prepare(selected, body, parent, db, **kwargs):
        captured["parent"] = parent
        return types.SimpleNamespace()

    monkeypatch.setattr(qr_qualified_grouping, "_resolve_qualified_grouping", _no_program)
    monkeypatch.setattr(qr_snapshot_resolver, "resolve_ordinary_semantic_program_id", _no_program)
    monkeypatch.setattr('src.semantic.ordinary_programs.resolve_ordinary_composite_measure_program', _fake_selected)
    monkeypatch.setattr(qr_snapshot_resolver, "resolve_ordinary_separate_group_composition", _no_program)
    monkeypatch.setattr(
        "src.composition.semantic_program.prepare_selected_semantic_program",
        _fake_prepare,
    )
    body = types.SimpleNamespace(
        model_id="m1", expected_deployments=None,
        requested_group_for=lambda _mid: None,
    )
    await routes._prepare_composed_request(
        body,
        parse_sql_to_ir(raw, "m1"),
        object(),
        principal=None,
        current_user=types.SimpleNamespace(),
        service_scope_verified=False,
        user_identity="u@example.com",
        tenant_id="t1",
        persona=None,
    )
    return captured["parent"]


async def test_arithmetic_over_a_composite_is_not_rewritten_and_is_refused(monkeypatch):
    """Bug-11225 (MO F3): gap * 100 carries inner_column='gap' but is not a
    bare column. The normalization must leave it alone so the composer's own
    plain-aggregate guard refuses it — never silently return the unscaled
    value."""
    parent = await _captured_parent(
        monkeypatch,
        "SELECT region, gap * 100 AS percentage FROM home_model GROUP BY region",
    )
    expr = next(
        e for e in parent.select_expressions
        if (e.alias or "").casefold() == "percentage"
    )
    assert expr.raw_text == "gap * 100 AS percentage"
    assert expr.classification == "passthrough"

    alignment = (
        PreparedSemanticAlignment(
            conformed_dimension_id="cd-1", grain_rank=0, binding_id=None,
            dimension_id="d-region", key_column_id=None, key_column_name="region",
            key_data_type="text", key_table_id=None, compatibility="conformed",
            model_id="m1", fact_group_id=None, dimension_name="region",
            semantic_key="region",
        ),
    )
    with pytest.raises(Exception, match="plain aggregates"):
        _validate_parent_row_request(
            parent,
            program=_selected_program().semantic_program,
            output_alignment=alignment,
            ordinary=True,
        )


async def test_a_bare_composite_keeps_the_callers_alias(monkeypatch):
    """Bug-11226 (MO F4): SELECT region, gap AS variance ... ORDER BY variance —
    the caller's alias is the public column and the ordering key."""
    parent = await _captured_parent(
        monkeypatch,
        "SELECT region, gap AS variance FROM home_model GROUP BY region "
        "ORDER BY variance DESC",
    )
    expr = next(
        e for e in parent.select_expressions
        if (e.inner_column or "").casefold() == "gap"
    )
    assert expr.classification == "analytical"
    assert expr.alias == "variance"
    assert parent.order_by == [("variance", "desc")]
    assert parent.requested_dimensions == ["region"]
    assert parent.requested_measures == ["gap"]


async def test_a_quoted_alias_with_embedded_quotes_normalizes_to_valid_sql(monkeypatch):
    """Bug-11252 (MO3 F6): the decoded alias carries its embedded double quotes;
    the normalized SQL must re-double them. Raw interpolation produced a
    malformed AS-quoted fragment; the shared quoter re-doubles, so the
    fragment re-parses to the same alias."""
    import sqlglot

    parent = await _captured_parent(
        monkeypatch,
        'SELECT region, gap AS "Budget ""variance""" FROM home_model GROUP BY region',
    )
    expr = next(
        e for e in parent.select_expressions
        if (e.inner_column or "").casefold() == "gap"
    )
    assert expr.alias == 'Budget "variance"'
    # The normalized statement is valid SQL that decodes back to the same alias.
    reparsed = sqlglot.parse_one(
        f"SELECT {expr.raw_text}", read="postgres",
    ).expressions[0]
    assert reparsed.alias == 'Budget "variance"'
