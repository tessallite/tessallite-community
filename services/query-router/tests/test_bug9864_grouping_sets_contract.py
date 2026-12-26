"""Bug-9864 -- the query-router half of the rollup-lattice contract.

The XMLA gateway used to run one source query per rollup grain. It now sends the
ordinary finest-grain SQL plus a structured ``grouping_sets`` lattice and
``force_route="source"``; the router renders ``GROUP BY GROUPING SETS`` and one
``GROUPING()`` marker per grain column ON TOP of the same bound, persona-scoped
query the per-grain queries ran against.

Expressing the lattice as a request field rather than in the client's SQL is
load-bearing, and one test below pins the reason: client SQL carrying
``GROUP BY GROUPING SETS`` is still complex SQL, and complex SQL routes to
passthrough, which never binds semantic names to physical columns and is refused
outright for persona-scoped callers. If that ever silently changed, the security
argument for this design would need re-examining.

These fail on pre-fix code: ``LogicalQuery.grouping_sets``,
``_build_grouping_sets_render``, ``_validate_grouping_sets`` and
``_apply_grouping_sets`` did not exist.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
import sqlglot
from fastapi import HTTPException

from src.api.routes import (
    GROUPING_MARKER_PREFIX,
    _apply_grouping_sets,
    _validate_grouping_sets,
    grouping_marker_name,
)
from src.ir.logical_query import SemanticBindingError, UnsupportedSQL
from src.parsing.sql_parser import _detect_complex_sql
from src.rewrite.source_sql import _build_grouping_sets_render


def _bound(grain, grouping_sets=None, **lq_over):
    lq = SimpleNamespace(
        grain=list(grain),
        grouping_sets=grouping_sets,
        requested_dimensions=list(grain),
        requested_measures=["base_amount"],
        select_expressions=[],
        **lq_over,
    )
    return SimpleNamespace(
        logical_query=lq,
        resolved_dimensions=[SimpleNamespace(name=g) for g in grain],
    )


def _exprs(grain):
    return {g: f'"t"."{g}_col"' for g in grain}


def _render(grain, sets, dialect="postgres", **kw):
    return _build_grouping_sets_render(
        _bound(grain, sets),
        dim_group_expr_by_name=kw.pop("exprs", None) or _exprs(grain),
        variant_extra_group_by=kw.pop("variant", []),
        target_dialect=dialect,
        qid=lambda n: '"' + n.replace('"', '""') + '"',
    )


# --------------------------------------------------------------------------
# Request validation
# --------------------------------------------------------------------------

def test_grouping_sets_need_no_routing_flag_and_run_on_the_source():
    """Bug-10957 (inventory row A5): a lattice is valid without a routing flag.
    The query router declines accelerators for it itself, because an aggregate
    cannot roll COUNT_DISTINCT or AVG up exactly. Only a request that pins
    another route is refused."""
    from src.api.routes import ExecuteRequest, _route_for_grouping_sets

    assert _validate_grouping_sets([["a"]], force_route=None) is None
    assert _validate_grouping_sets([["a"]], force_route="source") is None
    # And an absent lattice is always fine.
    assert _validate_grouping_sets(None, force_route=None) is None

    for bad in ("aggregate", "pocket", "raw"):
        with pytest.raises(HTTPException) as info:
            _validate_grouping_sets([["a"]], force_route=bad)
        assert info.value.status_code == 422
        assert info.value.detail["error_type"] == "grouping_sets_requires_source"

    def _request(**fields):
        return ExecuteRequest(model_id="m", raw_query="SELECT 1", **fields)

    # Without a flag the lattice runs exactly as with the explicit one.
    assert _route_for_grouping_sets(_request(grouping_sets=[["a"]])).force_route == "source"
    explicit = _request(grouping_sets=[["a"]], force_route="source")
    assert _route_for_grouping_sets(explicit) is explicit
    # A request without a lattice keeps the route the caller asked for.
    for route in (None, "aggregate", "pocket", "raw", "source"):
        plain = _request(force_route=route)
        assert _route_for_grouping_sets(plain) is plain


def test_malformed_grouping_sets_are_refused():
    with pytest.raises(HTTPException) as info:
        _validate_grouping_sets([], force_route="source")
    assert info.value.detail["error_type"] == "grouping_sets_invalid"
    with pytest.raises(HTTPException):
        _validate_grouping_sets(["a"], force_route="source")  # not a list of lists
    with pytest.raises(HTTPException):
        _validate_grouping_sets([[1]], force_route="source")


def test_a_set_naming_a_dimension_outside_the_grain_is_refused():
    """The typed refusal the contract requires. Dropping the unknown name
    instead would delete a whole subtotal family from the client's pivot, and
    the name was never bound, so it was never checked against the persona."""
    body = SimpleNamespace(grouping_sets=[["region"], ["nonesuch"]])
    with pytest.raises(HTTPException) as info:
        _apply_grouping_sets(body, _bound(["region", "channel"]))
    assert info.value.status_code == 422
    assert info.value.detail["error_type"] == "grouping_sets_not_in_grain"
    assert "nonesuch" in info.value.detail["message"]


def test_valid_sets_are_normalised_onto_the_bound_query():
    bound = _bound(["region", "channel"])
    body = SimpleNamespace(grouping_sets=[["REGION"], ["region", "channel"], []])
    _apply_grouping_sets(body, bound)
    # Canonical grain spelling, duplicates removed, empty set preserved.
    assert bound.logical_query.grouping_sets == [
        ["region"], ["region", "channel"], [],
    ]


def test_no_grouping_sets_leaves_the_query_untouched():
    bound = _bound(["region"])
    _apply_grouping_sets(SimpleNamespace(grouping_sets=None), bound)
    assert bound.logical_query.grouping_sets is None


# --------------------------------------------------------------------------
# Rendering
# --------------------------------------------------------------------------

def test_render_emits_the_lattice_and_one_marker_per_grain_column():
    render = _render(["region", "channel"], [["region"], ["channel"], []])
    assert render.group_by_clause == (
        ' GROUP BY GROUPING SETS (("t"."region_col"), ("t"."channel_col"), ())'
    )
    assert render.marker_pieces == [
        f'GROUPING("t"."region_col") AS "{GROUPING_MARKER_PREFIX}region"',
        f'GROUPING("t"."channel_col") AS "{GROUPING_MARKER_PREFIX}channel"',
    ]
    assert grouping_marker_name("region") == "_grouping__region"


def test_ordinary_queries_render_nothing_at_all():
    """No lattice means the plain GROUP BY path is untouched."""
    assert _render(["region"], None) is None
    assert _render(["region"], []) is None


@pytest.mark.parametrize("dialect", ["postgres", "bigquery"])
def test_rendered_lattice_parses_on_each_allowed_dialect(dialect):
    render = _render(["region", "channel"], [["region"], ["channel"], []],
                     dialect=dialect)
    sql = (
        'SELECT "t"."region_col", SUM("t"."amt") AS "amt", '
        + ", ".join(render.marker_pieces)
        + ' FROM "s"."t" AS "t"'
        + render.group_by_clause
    )
    out = sqlglot.transpile(sql, read="postgres", write=dialect)[0]
    assert sqlglot.parse_one(out, read=dialect) is not None
    assert "GROUPING SETS" in out.upper()
    if dialect == "bigquery":
        assert "`" in out and '"' not in out


def test_an_unlisted_dialect_is_refused_so_the_caller_falls_back():
    """The allow-list is the fallback switch: an unlisted dialect gets the typed
    refusal the gateway catches to keep the one-query-per-grain path."""
    with pytest.raises(UnsupportedSQL):
        _render(["region"], [["region"], []], dialect="tsql")


def test_a_grain_column_with_no_physical_expression_is_refused():
    with pytest.raises(SemanticBindingError):
        _render(["region", "channel"], [["region"], ["channel"]],
                exprs={"region": '"t"."region_col"'})


def test_duplicate_grouping_sets_are_refused():
    """PostgreSQL returns a repeated set's group twice; the caller maps rows
    back to grains by their marker vector and would count it twice."""
    with pytest.raises(SemanticBindingError):
        _render(["region", "channel"], [["region"], ["region"]])


def test_a_period_variant_extra_group_by_is_refused():
    """Variant expressions are appended to the grain unconditionally, so they
    would land in every grouping set -- not the requested lattice."""
    with pytest.raises(SemanticBindingError):
        _render(["region"], [["region"], []],
                variant=['DATE_TRUNC(\'month\', "t"."d")'])


def test_a_marker_name_colliding_with_a_projection_is_refused():
    bound = _bound(
        ["region"], [["region"], []],
    )
    bound.logical_query.requested_measures = ["_grouping__region"]
    with pytest.raises(SemanticBindingError):
        _build_grouping_sets_render(
            bound,
            dim_group_expr_by_name={"region": '"t"."region_col"'},
            variant_extra_group_by=[],
            target_dialect="postgres",
            qid=lambda n: '"' + n + '"',
        )


# --------------------------------------------------------------------------
# Why the lattice is a request field and not client SQL
# --------------------------------------------------------------------------

def test_client_sql_grouping_sets_is_still_complex_sql():
    """Pins the premise of the design. Complex SQL routes to passthrough, which
    substitutes the table but never binds semantic column names to physical
    ones, and is refused outright for every persona-scoped caller -- so the
    lattice cannot be expressed in the client's SQL."""
    tree = sqlglot.parse_one(
        'SELECT "region", SUM("amt") FROM "modely" '
        'GROUP BY GROUPING SETS (("region"), ())',
        read="postgres",
    )
    assert _detect_complex_sql(tree) is True
    plain = sqlglot.parse_one(
        'SELECT "region", SUM("amt") FROM "modely" GROUP BY "region"',
        read="postgres",
    )
    assert _detect_complex_sql(plain) is False


def test_grouping_sets_keep_only_their_keys_bound_caption_companions():
    """A declared display is grouped beside its admitted key, never at All."""
    bound = _bound(["parent", "child", "parent_label", "child_label", "other__caption"])
    bound.execute_caption_columns = {"parent": "parent_label", "child": "child_label"}
    body = SimpleNamespace(grouping_sets=[["parent"], ["parent", "child"], []])
    _apply_grouping_sets(body, bound)
    assert bound.logical_query.grouping_sets == [
        ["parent", "parent_label"],
        ["parent", "child", "parent_label", "child_label"],
        [],
    ]
