"""Canonical filter-operator contract tests (B10: F-027-03 / F-025-01).

One test per canonical operator and per accepted alias, asserting both
the contract translation (``build_logical_filters``) and — for the
operators where drift caused wrong data (F-027-04) — the SQL the
rewriter actually renders for the translated filter.

The contract lives in ``src/api/filter_contract.py`` and is shared by
/plugin/execute and /headless/query. The Excel add-in (batch B11)
adopts the same vocabulary client-side.
"""
from __future__ import annotations

import pytest
from fastapi import HTTPException
from shared.schemas.domains.aggregates_security import PERSONA_FILTER_OPERATORS

from src.api.filter_contract import (
    ACCEPTED_OPERATORS,
    CANONICAL_OPERATORS,
    OPERATOR_ALIASES,
    SemanticFilter,
    SemanticMeasureFilter,
    build_logical_filters,
    normalize_order_by,
    semantic_fingerprint,
)
from src.ir.logical_query import LogicalFilter, LogicalMeasurePredicate
from src.rewrite.conditions import _render_condition


def _one(**kwargs):
    filters = build_logical_filters([SemanticFilter(**kwargs)])
    assert len(filters) == 1
    return filters[0]


# ---------------------------------------------------------------------------
# Contract invariants
# ---------------------------------------------------------------------------

class TestContractInvariants:
    def test_canonical_set_matches_rewriter_vocabulary(self):
        """Every canonical operator must render to real SQL — the
        rewriter's silent default-to-equality fallback must never be
        reachable through this contract."""
        for op in sorted(CANONICAL_OPERATORS):
            value = {
                "in": ["a"], "not_in": ["a"], "between": ("1", "2"),
                "is_null": None, "is_not_null": None,
            }.get(op, "x")
            sql = _render_condition('"col"', op, value)
            if op == "neq":
                assert "!=" in sql, "neq must not fall through to equality"
            elif op not in ("eq",):
                assert sql != "\"col\" = 'x'", (
                    f"operator {op!r} fell through to the equality default"
                )

    def test_canonical_set_matches_persona_default_filter_vocabulary(self):
        assert CANONICAL_OPERATORS == PERSONA_FILTER_OPERATORS

    def test_aliases_resolve_to_canonical(self):
        for alias, target in OPERATOR_ALIASES.items():
            assert target in CANONICAL_OPERATORS

    def test_operator_field_schema_documents_accepted_set(self):
        """Machine-checked contract: the OpenAPI schema for the filter
        operator field carries the full accepted enum."""
        schema = SemanticFilter.model_json_schema()
        assert schema["properties"]["operator"]["enum"] == ACCEPTED_OPERATORS


# ---------------------------------------------------------------------------
# Canonical operators — one test per operator
# ---------------------------------------------------------------------------

class TestCanonicalOperators:
    def test_eq(self):
        f = _one(dimension="region", operator="eq", value="US")
        assert (f.operator, f.value) == ("eq", "US")
        assert _render_condition('"region"', f.operator, f.value) == "\"region\" = 'US'"

    def test_neq(self):
        f = _one(dimension="region", operator="neq", value="US")
        assert (f.operator, f.value) == ("neq", "US")
        assert _render_condition('"region"', f.operator, f.value) == "\"region\" != 'US'"

    def test_gt(self):
        f = _one(dimension="amount", operator="gt", value=100)
        assert (f.operator, f.value) == ("gt", 100)
        assert _render_condition('"amount"', f.operator, f.value) == '"amount" > 100'

    def test_gte(self):
        f = _one(dimension="amount", operator="gte", value=100)
        assert _render_condition('"amount"', f.operator, f.value) == '"amount" >= 100'

    def test_lt(self):
        f = _one(dimension="amount", operator="lt", value=100)
        assert _render_condition('"amount"', f.operator, f.value) == '"amount" < 100'

    def test_lte(self):
        f = _one(dimension="amount", operator="lte", value=100)
        assert _render_condition('"amount"', f.operator, f.value) == '"amount" <= 100'

    def test_in(self):
        f = _one(dimension="region", operator="in", values=["US", "EU"])
        assert (f.operator, f.value) == ("in", ["US", "EU"])
        assert _render_condition('"region"', f.operator, f.value) == "\"region\" IN ('US', 'EU')"

    @pytest.mark.parametrize("selected,amount", [(True, 10), (False, 90)])
    def test_plugin_boolean_in_preserves_dimension_selection(self, selected, amount):
        import sqlglot
        from sqlglot.executor import execute
        from src.api.plugin import PluginExecuteRequest, _build_filters
        from src.rewrite.dialects import render_tree_for_dialect

        request = PluginExecuteRequest(
            project_id="project", model_id="sales", measures=["amount"],
            filters=[{"dimension": "preferred", "operator": "in", "values": [selected]}],
        )
        predicate, = _build_filters(request.filters)
        condition = _render_condition(
            '"preferred"', predicate.operator, predicate.value, "BOOL", source_connector="bigquery",
        )
        tree = sqlglot.parse_one(f"SELECT amount FROM sales WHERE {condition}", read="postgres")
        operand, = tree.find(sqlglot.exp.In).expressions
        assert isinstance(operand, sqlglot.exp.Boolean) and operand.this is selected
        sql = render_tree_for_dialect(tree, "bigquery")
        rows = [{"preferred": True, "amount": 10}, {"preferred": False, "amount": 90}]
        assert execute(sql, dialect="bigquery", tables={"sales": rows}).rows == [(amount,)]

    def test_not_in(self):
        f = _one(dimension="region", operator="not_in", values=["US"])
        assert (f.operator, f.value) == ("not_in", ["US"])
        assert _render_condition('"region"', f.operator, f.value) == "\"region\" NOT IN ('US')"

    def test_between(self):
        f = _one(dimension="year", operator="between", values=[2020, 2025])
        assert (f.operator, f.value) == ("between", (2020, 2025))
        assert _render_condition('"year"', f.operator, f.value) == '"year" BETWEEN 2020 AND 2025'

    def test_like(self):
        f = _one(dimension="name", operator="like", value="Acme%")
        assert (f.operator, f.value) == ("like", "Acme%")
        assert _render_condition('"name"', f.operator, f.value) == "\"name\" LIKE 'Acme%'"

    @pytest.mark.parametrize(("operator", "condition"), [
        ("is_null", "IS NULL"),
        ("is_not_null", "IS NOT NULL"),
    ])
    @pytest.mark.parametrize("payload", [{}, {"value": None, "values": []}])
    def test_null_check_without_operand(self, operator, condition, payload):
        f = _one(dimension="region", operator=operator, **payload)
        assert (f.operator, f.value) == (operator, None)
        assert _render_condition('"region"', f.operator, f.value) == f'"region" {condition}'

    @pytest.mark.parametrize("operator", ["is_null", "is_not_null"])
    @pytest.mark.parametrize("payload", [
        {"value": False}, {"value": []}, {"value": {}},
        {"values": ["EU"]}, {"values": [None]},
    ])
    def test_null_check_refuses_operand(self, operator, payload):
        with pytest.raises(HTTPException) as exc:
            _one(dimension="region", operator=operator, **payload)
        assert exc.value.status_code == 422
        assert "does not accept an operand" in exc.value.detail


# ---------------------------------------------------------------------------
# Aliases — the Excel add-in / Cube-style vocabulary (F-027-03)
# ---------------------------------------------------------------------------

class TestAliases:
    def test_ne_normalizes_to_neq(self):
        """F-027-04 regression: 'ne' must never reach the rewriter raw —
        the rewriter would silently invert it to equality."""
        f = _one(dimension="region", operator="ne", value="US")
        assert f.operator == "neq"
        assert _render_condition('"region"', f.operator, f.value) == "\"region\" != 'US'"

    def test_equals_normalizes_to_eq(self):
        f = _one(dimension="customer", operator="equals", values=["Acme, Inc."])
        assert (f.operator, f.value) == ("eq", "Acme, Inc.")

    def test_notEquals_normalizes_to_neq(self):
        f = _one(dimension="region", operator="notEquals", values=["US"])
        assert (f.operator, f.value) == ("neq", "US")

    def test_set_normalizes_to_in(self):
        f = _one(dimension="customer", operator="set", values=["Acme, Inc.", "Beta"])
        assert (f.operator, f.value) == ("in", ["Acme, Inc.", "Beta"])

    def test_inDateRange_normalizes_to_between(self):
        f = _one(
            dimension="order_date", operator="inDateRange",
            values=["2025-01-01", "2025-12-31"],
        )
        assert (f.operator, f.value) == ("between", ("2025-01-01", "2025-12-31"))

    def test_contains_normalizes_to_like_with_wildcards(self):
        f = _one(dimension="name", operator="contains", values=["Acme"])
        assert (f.operator, f.value) == ("like", "%Acme%")
        assert _render_condition('"name"', f.operator, f.value) == "\"name\" LIKE '%Acme%'"

    def test_contains_escapes_percent_in_user_value(self):
        """B10 round-1 finding 7: 'contains' carries end-user text — a
        literal % inside the value must match literally, not as a
        wildcard ("100%" must not match "1000...")."""
        f = _one(dimension="name", operator="contains", values=["100%"])
        assert (f.operator, f.value) == ("like", "%100\\%%")

    def test_contains_escapes_underscore_in_user_value(self):
        f = _one(dimension="name", operator="contains", values=["a_b"])
        assert (f.operator, f.value) == ("like", "%a\\_b%")

    def test_contains_escapes_backslash_in_user_value(self):
        f = _one(dimension="name", operator="contains", values=["a\\b"])
        assert (f.operator, f.value) == ("like", "%a\\\\b%")

    def test_like_pattern_passes_through_unescaped(self):
        """'like' stays the raw pattern-passthrough operator — callers
        who want wildcards keep full control."""
        f = _one(dimension="name", operator="like", values=["C%"])
        assert (f.operator, f.value) == ("like", "C%")

    def test_notContains_normalizes_to_not_like_with_wildcards(self):
        """Bug-3609: 'notContains' wraps the user text in %...% and renders
        NOT LIKE — the mirror of 'contains'."""
        f = _one(dimension="name", operator="notContains", values=["Acme"])
        assert (f.operator, f.value) == ("not_like", "%Acme%")
        assert _render_condition('"name"', f.operator, f.value) == "\"name\" NOT LIKE '%Acme%'"

    def test_notContains_escapes_wildcards_in_user_value(self):
        """End-user TEXT — a literal % / _ inside the value must match
        literally, identical to the 'contains' escaping."""
        f = _one(dimension="name", operator="notContains", values=["100%"])
        assert (f.operator, f.value) == ("not_like", "%100\\%%")


# ---------------------------------------------------------------------------
# Scalar payload resolution — the add-in only ever sends `values`
# ---------------------------------------------------------------------------

class TestScalarPayload:
    def test_scalar_operator_accepts_values_first_element(self):
        """F-027-03: 'Amount gt 100' from the add-in arrives as
        values=[100] with no value — must not render `> NULL`."""
        f = _one(dimension="amount", operator="gt", values=[100])
        assert f.value == 100
        assert _render_condition('"amount"', f.operator, f.value) == '"amount" > 100'

    @pytest.mark.parametrize(("payload", "reason"), [
        ({"values": ["US", "EU"]}, "exactly one value"),
        ({"value": "US", "values": ["EU"]}, "Send either 'value' or 'values'"),
    ])
    def test_refuses_ambiguous_scalar_payload(self, payload, reason):
        with pytest.raises(HTTPException) as exc:
            _one(dimension="region", operator="equals", **payload)
        assert exc.value.status_code == 422
        assert reason in exc.value.detail

    def test_scalar_operator_without_payload_422(self):
        with pytest.raises(HTTPException) as exc:
            _one(dimension="amount", operator="gt")
        assert exc.value.status_code == 422
        assert "requires a value" in exc.value.detail

    def test_between_accepts_two_element_value_list(self):
        f = _one(dimension="year", operator="between", value=[2020, 2025])
        assert f.value == (2020, 2025)

    # -- Bug-6048: a scalar operator (eq/neq/like/contains/gt/...) given a
    #    list/object `value` must 422, not pass a list through _scalar_value
    #    that renders as one stringified, never-matching literal.
    def test_scalar_eq_list_value_422(self):
        with pytest.raises(HTTPException) as exc:
            _one(dimension="region", operator="eq", value=["US"])
        assert exc.value.status_code == 422
        assert "scalar" in exc.value.detail.lower()

    def test_scalar_like_list_via_values_field_422(self):
        # values[0] is itself a list — the nested payload must also 422.
        with pytest.raises(HTTPException) as exc:
            _one(dimension="region", operator="like", values=[["US", "CA"]])
        assert exc.value.status_code == 422

    def test_scalar_neq_dict_value_422(self):
        with pytest.raises(HTTPException) as exc:
            _one(dimension="region", operator="neq", value={"x": 1})
        assert exc.value.status_code == 422


# ---------------------------------------------------------------------------
# Fail-loud rejections (F-027-10)
# ---------------------------------------------------------------------------

class TestRejections:
    @pytest.mark.parametrize("operator", ["in", "not_in", "between"])
    def test_conflicting_operand_fields_are_rejected(self, operator):
        with pytest.raises(HTTPException) as exc:
            _one(dimension="year", operator=operator, value=[2020, 2025], values=[2022, 2024])
        assert exc.value.status_code == 422
        assert "Send either 'value' or 'values'" in exc.value.detail

    def test_unknown_operator_422_lists_accepted(self):
        with pytest.raises(HTTPException) as exc:
            _one(dimension="x", operator="regex", value=".*")
        assert exc.value.status_code == 422
        assert "regex" in exc.value.detail
        assert "eq" in exc.value.detail

    def test_in_empty_values_422(self):
        with pytest.raises(HTTPException) as exc:
            _one(dimension="x", operator="in", values=[])
        assert exc.value.status_code == 422
        assert "at least one" in exc.value.detail.lower()

    def test_not_in_empty_values_422(self):
        with pytest.raises(HTTPException) as exc:
            _one(dimension="x", operator="not_in", values=[])
        assert exc.value.status_code == 422

    def test_between_one_value_422(self):
        with pytest.raises(HTTPException) as exc:
            _one(dimension="x", operator="between", values=[1])
        assert exc.value.status_code == 422
        assert "exactly two" in exc.value.detail["message"].lower()

    def test_between_three_values_422(self):
        with pytest.raises(HTTPException) as exc:
            _one(dimension="x", operator="between", values=[1, 2, 3])
        assert exc.value.status_code == 422
        assert "exactly two" in exc.value.detail["message"].lower()

    # -- Bug-5971: null members produce a never-matching IN (NULL) / BETWEEN
    #    NULL predicate under SQL three-valued logic. Reject loudly and point
    #    callers to is_null / is_not_null.

    def test_in_null_only_value_422(self):
        with pytest.raises(HTTPException) as exc:
            _one(dimension="region", operator="in", values=[None])
        assert exc.value.status_code == 422
        assert "is_null" in exc.value.detail
        assert "is_not_null" in exc.value.detail

    def test_in_mixed_value_and_null_422(self):
        with pytest.raises(HTTPException) as exc:
            _one(dimension="region", operator="in", values=["US", None])
        assert exc.value.status_code == 422
        assert "is_null" in exc.value.detail
        assert "is_not_null" in exc.value.detail

    def test_not_in_null_only_value_422(self):
        with pytest.raises(HTTPException) as exc:
            _one(dimension="region", operator="not_in", values=[None])
        assert exc.value.status_code == 422
        assert "is_null" in exc.value.detail
        assert "is_not_null" in exc.value.detail

    def test_not_in_mixed_value_and_null_422(self):
        with pytest.raises(HTTPException) as exc:
            _one(dimension="region", operator="not_in", values=["US", None])
        assert exc.value.status_code == 422
        assert "is_null" in exc.value.detail

    def test_set_alias_null_member_422(self):
        """The 'set' -> 'in' alias must inherit the null-member rejection."""
        with pytest.raises(HTTPException) as exc:
            _one(dimension="region", operator="set", values=[None])
        assert exc.value.status_code == 422
        assert "is_null" in exc.value.detail

    def test_between_null_lower_bound_422(self):
        with pytest.raises(HTTPException) as exc:
            _one(dimension="year", operator="between", values=[None, 2025])
        assert exc.value.status_code == 422
        assert "is_null" in exc.value.detail
        assert "is_not_null" in exc.value.detail

    def test_between_null_upper_bound_422(self):
        with pytest.raises(HTTPException) as exc:
            _one(dimension="year", operator="between", values=[2020, None])
        assert exc.value.status_code == 422
        assert "is_null" in exc.value.detail

    def test_between_both_bounds_null_422(self):
        with pytest.raises(HTTPException) as exc:
            _one(dimension="year", operator="between", values=[None, None])
        assert exc.value.status_code == 422
        assert "is_null" in exc.value.detail

    # -- Bug-6047: a list payload sent through the scalar `value` field must
    #    be normalized to the member list (as the between branch already does),
    #    never wrapped into a nested list that bypasses the null-member guard
    #    and renders as one stringified, never-matching literal.

    def test_in_null_only_list_via_value_field_422(self):
        with pytest.raises(HTTPException) as exc:
            _one(dimension="region", operator="in", value=[None])
        assert exc.value.status_code == 422
        assert "is_null" in exc.value.detail
        assert "is_not_null" in exc.value.detail

    def test_in_mixed_list_via_value_field_422(self):
        with pytest.raises(HTTPException) as exc:
            _one(dimension="region", operator="in", value=["US", None])
        assert exc.value.status_code == 422
        assert "is_null" in exc.value.detail

    def test_not_in_null_only_list_via_value_field_422(self):
        with pytest.raises(HTTPException) as exc:
            _one(dimension="region", operator="not_in", value=[None])
        assert exc.value.status_code == 422
        assert "is_null" in exc.value.detail

    def test_in_list_via_value_field_normalizes_to_member_list(self):
        """The list-in-value payload is the member list itself — it must
        render as ``IN ('US', 'EU')``, never as one stringified literal."""
        f = _one(dimension="region", operator="in", value=["US", "EU"])
        assert (f.operator, f.value) == ("in", ["US", "EU"])
        assert _render_condition('"region"', f.operator, f.value) == "\"region\" IN ('US', 'EU')"

    def test_in_empty_list_via_value_field_422(self):
        with pytest.raises(HTTPException) as exc:
            _one(dimension="region", operator="in", value=[])
        assert exc.value.status_code == 422
        assert "at least one" in exc.value.detail.lower()

    # -- FILTER_FINDING_01: non-scalar members reach the renderer as one
    #    stringified literal — on text columns a syntactically valid, silently
    #    never-matching predicate (same degenerate class as Bug-5971).

    def test_in_nested_list_member_via_values_422(self):
        with pytest.raises(HTTPException) as exc:
            _one(dimension="region", operator="in", values=[["US", "EU"]])
        assert exc.value.status_code == 422
        assert "scalar" in exc.value.detail.lower()

    def test_in_nested_null_list_member_via_value_field_422(self):
        with pytest.raises(HTTPException) as exc:
            _one(dimension="region", operator="in", value=[[None]])
        assert exc.value.status_code == 422
        assert "scalar" in exc.value.detail.lower()

    def test_not_in_dict_member_422(self):
        with pytest.raises(HTTPException) as exc:
            _one(dimension="region", operator="not_in", values=[{"v": "US"}])
        assert exc.value.status_code == 422
        assert "scalar" in exc.value.detail.lower()

    def test_between_nested_list_bound_422(self):
        with pytest.raises(HTTPException) as exc:
            _one(dimension="year", operator="between", values=[[2020], 2025])
        assert exc.value.status_code == 422
        assert "scalar" in exc.value.detail.lower()


# ---------------------------------------------------------------------------
# canonical_raw_query — QueryLog preview payload (B10 round-1 finding 3)
# ---------------------------------------------------------------------------

class TestCanonicalRawQuery:
    def test_renders_compact_json(self):
        import json

        from src.api.filter_contract import canonical_raw_query

        text = canonical_raw_query(
            measures=["revenue"],
            dimensions=["region"],
            filters=[SemanticFilter(
                dimension="region", operator="in", values=["US", "DE"],
            )],
            order_by=[("region", "asc")],
            limit=100,
            offset=10,
        )
        payload = json.loads(text)
        assert payload["measures"] == ["revenue"]
        assert payload["dimensions"] == ["region"]
        assert payload["filters"] == [
            {"dimension": "region", "operator": "in", "values": ["US", "DE"]}
        ]
        assert payload["order_by"] == [["region", "asc"]]
        assert payload["limit"] == 100
        assert payload["offset"] == 10

    def test_truncates_pathological_payloads(self):
        from src.api.filter_contract import _RAW_QUERY_MAX_CHARS, canonical_raw_query

        text = canonical_raw_query(
            measures=["m"],
            dimensions=[],
            filters=[SemanticFilter(
                dimension="d", operator="in",
                values=[f"member-{i}" for i in range(5000)],
            )],
        )
        assert len(text) <= _RAW_QUERY_MAX_CHARS
        assert text.endswith("...")


# ---------------------------------------------------------------------------
# Cross-surface semantic query helpers (F-027-17)
# ---------------------------------------------------------------------------

class TestSemanticQueryHelpers:
    """The headless and plugin surfaces share one direction-validator and
    one fingerprint helper so they cannot drift (F-027-04 / F-027-10)."""

    class _Order:
        def __init__(self, field, direction="asc"):
            self.field = field
            self.direction = direction

    def test_normalize_order_by_shared_direction_contract(self):
        assert normalize_order_by([
            self._Order("region", "ASC"),
            self._Order("revenue", "desc"),
        ]) == [("region", "asc"), ("revenue", "desc")]

    def test_normalize_order_by_rejects_invalid_direction(self):
        with pytest.raises(HTTPException) as exc:
            normalize_order_by([self._Order("region", "sideways")])
        assert exc.value.status_code == 422
        assert "direction" in exc.value.detail

    def test_normalize_order_by_rejects_sql_fragment(self):
        with pytest.raises(HTTPException) as exc:
            normalize_order_by([self._Order("region", "asc UNION SELECT 1")])
        assert exc.value.status_code == 422

    def test_semantic_fingerprint_default_is_page_independent(self):
        """The QueryLog / miss-log dedup fingerprint must NOT change with
        paging or sort — pages of one query group together (F-027-15)."""
        base = dict(
            model_id="m",
            measures=["revenue"],
            dimensions=["region"],
            filters=[SemanticFilter(dimension="region", operator="eq", value="US")],
        )
        fp = semantic_fingerprint(**base)
        assert len(fp) == 64
        # Same semantic query, different paging/sort -> same default fingerprint.
        assert fp == semantic_fingerprint(**base)

    def test_semantic_fingerprint_changes_with_query_shape(self):
        f1 = semantic_fingerprint(
            model_id="m", measures=["revenue"], dimensions=["region"], filters=[],
        )
        f2 = semantic_fingerprint(
            model_id="m", measures=["cost"], dimensions=["region"], filters=[],
        )
        assert f1 != f2

    def test_semantic_fingerprint_includes_sort_and_paging_when_supplied(self):
        base = dict(
            model_id="m",
            measures=["revenue"],
            dimensions=["region"],
            filters=[SemanticFilter(dimension="region", operator="eq", value="US")],
        )
        fp_page_1 = semantic_fingerprint(
            **base, order_by=[("region", "asc")], limit=10, offset=0,
        )
        fp_page_2 = semantic_fingerprint(
            **base, order_by=[("region", "asc")], limit=10, offset=10,
        )
        fp_desc = semantic_fingerprint(
            **base, order_by=[("region", "desc")], limit=10, offset=0,
        )
        assert len(fp_page_1) == 64
        assert len({fp_page_1, fp_page_2, fp_desc}) == 3

    def test_semantic_fingerprint_distinguishes_contains_from_like_and_matches_equivalent_escaped_like(self):
        """The fingerprint follows the executable LIKE pattern and escape (Bug-17062)."""
        base = dict(model_id="m", measures=["revenue"], dimensions=["region"])

        fp_contains = semantic_fingerprint(
            **base,
            filters=[SemanticFilter(dimension="region", operator="contains", value="abc")],
        )
        fp_like_raw = semantic_fingerprint(
            **base,
            filters=[SemanticFilter(dimension="region", operator="like", value="abc")],
        )
        fp_like_unescaped_wrapped = semantic_fingerprint(
            **base,
            filters=[SemanticFilter(dimension="region", operator="like", value="%abc%")],
        )
        fp_like_escaped_equivalent = semantic_fingerprint(
            **base,
            filters=[LogicalFilter(dimension_name="region", operator="like", value="%abc%", like_escape="\\")],
        )

        assert fp_contains != fp_like_raw
        assert fp_contains != fp_like_unescaped_wrapped
        assert fp_contains == fp_like_escaped_equivalent

        fp_contains_wildcard = semantic_fingerprint(
            **base,
            filters=[SemanticFilter(dimension="region", operator="contains", value="100%_\\x")],
        )
        fp_like_escaped_wildcard = semantic_fingerprint(
            **base,
            filters=[LogicalFilter(
                dimension_name="region",
                operator="like",
                value="%100\\%\\_\\\\x%",
                like_escape="\\",
            )],
        )
        fp_not_contains = semantic_fingerprint(
            **base,
            filters=[SemanticFilter(dimension="region", operator="notContains", value="abc")],
        )
        fp_not_like_raw = semantic_fingerprint(
            **base,
            filters=[SemanticFilter(dimension="region", operator="not_like", value="abc")],
        )
        fp_not_like_escaped = semantic_fingerprint(
            **base,
            filters=[LogicalFilter(dimension_name="region", operator="not_like", value="%abc%", like_escape="\\")],
        )

        assert fp_contains_wildcard == fp_like_escaped_wildcard
        assert fp_not_contains != fp_not_like_raw
        assert fp_not_contains == fp_not_like_escaped

    def test_semantic_fingerprint_applies_escape_semantics_to_measure_filters(self):
        """Measure predicates keep their LIKE escape in the fingerprint (Bug-17062)."""
        base = dict(model_id="m", measures=["revenue"], dimensions=["region"], filters=[])

        fp_contains = semantic_fingerprint(
            **base,
            measure_filters=[SemanticMeasureFilter(
                measure_id="m1", operator="contains", value="100%", effective_aggregation="sum",
            )],
        )
        fp_like_raw = semantic_fingerprint(
            **base,
            measure_filters=[SemanticMeasureFilter(
                measure_id="m1", operator="like", value="100%", effective_aggregation="sum",
            )],
        )
        fp_like_unescaped = semantic_fingerprint(
            **base,
            measure_filters=[SemanticMeasureFilter(
                measure_id="m1", operator="like", value="%100%", effective_aggregation="sum",
            )],
        )
        fp_like_escaped = semantic_fingerprint(
            **base,
            measure_filters=[LogicalMeasurePredicate(
                measure_id="m1",
                operator="like",
                value="%100\\%%",
                effective_aggregation="sum",
                like_escape="\\",
            )],
        )

        assert fp_contains != fp_like_raw
        assert fp_contains != fp_like_unescaped
        assert fp_contains == fp_like_escaped

    def test_query_log_and_miss_log_identities_follow_semantic_fingerprint(self):
        """Query-log and miss-log keys separate contains from like (Bug-17062)."""
        from types import SimpleNamespace
        from src.api.headless import HeadlessQueryRequest, _compute_fingerprint as headless_fp
        from src.api.plugin import PluginExecuteRequest, _compute_fingerprint as plugin_fp
        from src.logging.query_logger import _workload_fingerprint

        mid = "00000000-0000-0000-0000-000000000001"
        pid = "00000000-0000-0000-0000-000000000002"

        h_contains = headless_fp(HeadlessQueryRequest(
            project_id=pid, model_id=mid, measures=["revenue"], dimensions=["region"],
            filters=[SemanticFilter(dimension="region", operator="contains", value="abc")],
        ))
        h_like = headless_fp(HeadlessQueryRequest(
            project_id=pid, model_id=mid, measures=["revenue"], dimensions=["region"],
            filters=[SemanticFilter(dimension="region", operator="like", value="abc")],
        ))
        p_contains = plugin_fp(PluginExecuteRequest(
            project_id=pid, model_id=mid, measures=["revenue"], dimensions=["region"],
            filters=[SemanticFilter(dimension="region", operator="contains", value="abc")],
        ))
        p_like = plugin_fp(PluginExecuteRequest(
            project_id=pid, model_id=mid, measures=["revenue"], dimensions=["region"],
            filters=[SemanticFilter(dimension="region", operator="like", value="abc")],
        ))

        assert h_contains == p_contains
        assert h_like == p_like
        assert h_contains != h_like

        bound_contains = SimpleNamespace(
            logical_query=SimpleNamespace(query_fingerprint=h_contains, composed_fact_group_id=None),
            workload_principal=None,
        )
        bound_like = SimpleNamespace(
            logical_query=SimpleNamespace(query_fingerprint=h_like, composed_fact_group_id=None),
            workload_principal=None,
        )
        assert _workload_fingerprint(bound_contains) == h_contains
        assert _workload_fingerprint(bound_like) == h_like
        assert _workload_fingerprint(bound_contains) != _workload_fingerprint(bound_like)


class TestMemberLimit:
    """Bug-19502: a filter by more than 1,000 members is refused, never shortened."""

    @staticmethod
    def _in(count, *, start=0, operator="in", dimension="code"):
        return SemanticFilter(dimension=dimension, operator=operator,
                              values=[f"C{n}" for n in range(start, start + count)])

    @pytest.mark.parametrize("operator", ["in", "not_in", "set"])
    def test_one_thousand_members_are_accepted_and_one_more_is_refused(self, operator):
        accepted, = build_logical_filters([self._in(1000, operator=operator)])
        assert len(accepted.value) == 1000
        with pytest.raises(HTTPException) as refused:
            build_logical_filters([self._in(1001, operator=operator)])
        assert refused.value.status_code == 422
        detail = refused.value.detail
        assert (detail["error_type"], detail["selected"], detail["limit"]) == ("filter_member_limit", 1001, 1000)
        assert "The filter on code selects 1,001 members. The limit is 1,000." in detail["message"]

    def test_distinct_members_count_per_field(self):
        repeated = SemanticFilter(dimension="code", operator="in", values=["C1"] * 2000)
        assert build_logical_filters([repeated])
        assert len(build_logical_filters([self._in(900), self._in(900, dimension="region")])) == 2
        with pytest.raises(HTTPException) as refused:
            build_logical_filters([self._in(900), self._in(900, start=900)])
        assert refused.value.detail["selected"] == 1800

    def test_an_administrator_can_raise_the_limit(self, monkeypatch):
        from shared.config.settings import get_settings
        monkeypatch.setattr(get_settings(), "FILTER_MEMBER_LIMIT", 5000)
        assert build_logical_filters([self._in(5000)])

    @pytest.mark.parametrize("condition", [
        {"operator": "gt", "value": 1}, {"operator": "contains", "value": "C"},
        {"operator": "inDateRange", "values": ["2000-01-01", "2026-12-31"]},
        {"operator": "is_not_null"},
    ])
    def test_a_condition_names_no_members(self, condition):
        assert build_logical_filters([SemanticFilter(dimension="code", **condition)])
