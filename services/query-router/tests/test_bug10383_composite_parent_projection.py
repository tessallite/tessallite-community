"""Bug-10383 (A3-05): a composite answers only a request it can answer exactly.

The parser classifies ``SUM(m) * 100``, ``ROUND(SUM(m), 2)`` and
``COALESCE(SUM(m), 0)`` as the same analytical item as ``SUM(m)``. The composite
runtime returns each declared output as computed, so a wrapper was silently
dropped: ``SELECT SUM(margin) * 100 AS pct`` answered ``{margin: 0.25}``.

Test escape: the composite validators checked the requested measure names and
the item classification only, never the item's expression.
Guard: this module drives the real parser into both composite validators.
"""
from __future__ import annotations

import types
import uuid

import pytest

from src.composition.semantic_program import (
    PreparedSemanticAlignment,
    _validate_parent_request_shape,
    _validate_parent_row_request,
    apply_parent_projections,
)
from src.ir.logical_query import UnsupportedComposedQueryError
from src.parsing.sql_parser import parse_sql_to_ir

pytestmark = pytest.mark.unit

_MODEL_ID = str(uuid.uuid4())


def _composite_selection() -> types.SimpleNamespace:
    return types.SimpleNamespace(
        model=types.SimpleNamespace(slug="sales"),
        declaration={"ordinary_derived": True},
        semantic_program={
            "kind": "composite_measure",
            "output": {"columns": [{"name": "margin", "data_type": "numeric"}]},
        },
    )


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT SUM(margin) * 100 AS pct FROM sales",
        "SELECT ROUND(SUM(margin), 2) AS r FROM sales",
        "SELECT COALESCE(SUM(margin), 0) AS c FROM sales",
        "SELECT SUM(margin), 123 AS marker FROM sales",
    ],
)
def test_scalar_composite_refuses_a_transformed_or_extended_projection(sql):
    parent = parse_sql_to_ir(sql, _MODEL_ID)
    with pytest.raises(UnsupportedComposedQueryError, match="plain aggregate"):
        _validate_parent_request_shape(
            parent, selected=_composite_selection(), output_shape="scalar",
        )


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT SUM(margin) FROM sales",
        "SELECT SUM(margin) AS m FROM sales",
        "SELECT SUM(margin) FROM sales LIMIT 1 OFFSET 0",
    ],
)
def test_scalar_composite_accepts_a_bare_aggregate(sql):
    parent = parse_sql_to_ir(sql, _MODEL_ID)
    _validate_parent_request_shape(
        parent, selected=_composite_selection(), output_shape="scalar",
    )


@pytest.mark.parametrize("aggregation", ["COUNT", "AVG", "MIN", "MAX", "COUNT(DISTINCT"])
def test_scalar_composite_refuses_unimplemented_outer_aggregation(aggregation):
    """Bug-11230: a calculated amount must never be returned as COUNT/AVG."""
    aggregate = f"{aggregation}(margin)" if aggregation != "COUNT(DISTINCT" else "COUNT(DISTINCT margin)"
    parent = parse_sql_to_ir(f"SELECT {aggregate} AS n FROM sales", _MODEL_ID)
    with pytest.raises(UnsupportedComposedQueryError, match="plain aggregate"):
        _validate_parent_request_shape(
            parent, selected=_composite_selection(), output_shape="scalar",
        )


def _row_program_and_alignment():
    conformed_id = str(uuid.uuid4())
    program = {
        "kind": "table_program",
        "operands": [],
        "combine": {"const": 1},
        "output": {
            "shape": "row_aligned",
            "columns": [
                {"name": "actual", "data_type": "numeric", "source": None},
                {"name": "budget", "data_type": "numeric", "source": None},
            ],
            "alignment": [{"conformed_dimension_id": conformed_id, "grain_rank": 0}],
        },
    }
    alignment = (
        PreparedSemanticAlignment(
            conformed_dimension_id=conformed_id, grain_rank=0, binding_id=None,
            dimension_id=None, key_column_id=None, key_column_name=None,
            key_data_type="text", key_table_id=None, compatibility="exact",
            model_id=None, fact_group_id=None, dimension_name="region",
            semantic_key="region", is_conformed=True,
        ),
    )
    return program, alignment


def test_row_aligned_composition_refuses_arithmetic_over_an_output():
    """The drill-across path had the same gap: the child answered SUM(actual)
    and the response labelled it ``pct``."""
    program, alignment = _row_program_and_alignment()
    parent = parse_sql_to_ir(
        "SELECT region, SUM(actual) * 100 AS pct, SUM(budget) FROM sales GROUP BY region",
        _MODEL_ID,
    )
    with pytest.raises(UnsupportedComposedQueryError, match="plain aggregates"):
        _validate_parent_row_request(
            parent, program=program, output_alignment=alignment, ordinary=True,
        )


def test_row_aligned_composition_keeps_bare_aggregates_and_aliases():
    program, alignment = _row_program_and_alignment()
    parent = parse_sql_to_ir(
        "SELECT region, SUM(actual) AS a, SUM(budget) AS b FROM sales GROUP BY region",
        _MODEL_ID,
    )
    outputs, projections = _validate_parent_row_request(
        parent, program=program, output_alignment=alignment, ordinary=True,
    )
    assert outputs == ("actual", "budget")
    assert [p.public_label for p in projections] == ["region", "a", "b"]


@pytest.mark.parametrize("aggregation", ["COUNT", "AVG", "MIN", "MAX"])
def test_row_aligned_calculated_output_refuses_unimplemented_outer_aggregation(aggregation):
    """Bug-11230: grouped calculated outputs retain the implemented SUM read."""
    program, alignment = _row_program_and_alignment()
    parent = parse_sql_to_ir(
        f"SELECT region, {aggregation}(actual) AS a, SUM(budget) AS b FROM sales GROUP BY region",
        _MODEL_ID,
    )
    with pytest.raises(UnsupportedComposedQueryError, match="calculated composite outputs"):
        _validate_parent_row_request(
            parent, program=program, output_alignment=alignment, ordinary=True,
        )


@pytest.mark.parametrize("projection", ["region + 1", "UPPER(region)", "COALESCE(region, 'Unknown')"])
def test_row_aligned_dimension_expression_refuses_instead_of_copying_its_input(projection):
    """Bug-11231: dimension arithmetic/functions cannot silently become aliases."""
    program, alignment = _row_program_and_alignment()
    parent = parse_sql_to_ir(
        f"SELECT {projection} AS report_region, SUM(actual), SUM(budget) FROM sales GROUP BY region",
        _MODEL_ID,
    )
    with pytest.raises(UnsupportedComposedQueryError, match="parent dimensions must be plain columns"):
        _validate_parent_row_request(
            parent, program=program, output_alignment=alignment, ordinary=True,
        )


@pytest.mark.parametrize("shape,order", [
    ("scalar", "margin DESC NULLS LAST"), ("row_aligned", "margin + 1 DESC NULLS LAST"),
    ("row_aligned", "99 DESC NULLS LAST"),
])
def test_composition_refuses_ordering_it_cannot_evaluate(shape, order):
    """Bug-11234: only row-aligned simple output ordering gains NULL support."""
    parent = parse_sql_to_ir(f"SELECT SUM(margin) AS m FROM sales ORDER BY {order}", _MODEL_ID)
    assert parent.has_unresolvable_order is True
    with pytest.raises(UnsupportedComposedQueryError, match="order"):
        _validate_parent_request_shape(parent, selected=_composite_selection(), output_shape=shape)


def test_scalar_composite_response_uses_the_callers_alias():
    """The runtime names the value after the program output; the caller's
    ``AS m`` is the response schema (same helper as the row-aligned path)."""
    from src.composition.semantic_program import ParentProjection

    columns, rows = apply_parent_projections(
        columns=["margin"],
        rows=[{"margin": 0.25}],
        projections=(ParentProjection(canonical="margin", public_label="m"),),
    )
    assert columns == ["m"]
    assert rows == [{"m": 0.25}]
