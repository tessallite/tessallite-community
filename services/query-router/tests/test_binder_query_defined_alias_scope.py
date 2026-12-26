"""Bug-9039 — query-defined projection names must resolve BEFORE model-column
validation.

This file is Bug-9039's regression guard. It carries the issue number because a
guard nobody can find from the issue is not a guard: the tests below already
covered the defect and cited its nine failing e2e queries by their Q-numbers,
but named Bug-9059, Bug-9045 and Bug-9458 only, so a search for Bug-9039 found
nothing and the issue read as unguarded.

The complex-SQL path validated every identifier against the DEPLOYED MODEL's
physical columns without first considering the names the QUERY ITSELF defines.
So the single most common shape a BI client emits —

    SELECT source_system, SUM(transaction_amount) AS total_amount
    FROM modely
    ORDER BY total_amount DESC

THE BOUNDARY THIS FILE PINS. The fix must not make model-column validation
permissive: that validation is what stops complex SQL reading a column the
deployed model never exposed (F-003-02). Alias visibility in SQL is
clause-specific: an alias wins over an input column as a standalone ORDER BY
term, and as a standalone GROUP BY term when the name is not also a modelled
input column (F-003-05 / Bug-9059). HAVING, WHERE, the SELECT list, and
ORDER BY expressions still resolve to input columns.

Test escape: the e2e suite that would have caught this was reporting
"177 skipped ... exit 0" (the Bug-8532 silent-skip class), so nine real product
failures read as green; no unit test drove an ORDER BY over a query-defined
alias at all.
Run from tessallite/services/query-router/:
    pytest tests/test_binder_query_defined_alias_scope.py -v
"""
from __future__ import annotations

import types
from contextlib import ExitStack
from unittest.mock import AsyncMock, patch

import pytest

from src.ir.logical_query import LogicalQuery, SemanticBindingError

# Physical columns of the fake deployed model. ``secret_bonus`` is deliberately
# ABSENT — it stands for a column present in the source table but never modelled.
MODEL_COLUMNS = {
    "source_system",
    "transaction_amount",
    "transaction_currency",
    "payment_reference",
    "payment_status",
    "risk_score",
    "business_date",
}


@pytest.fixture
def _mock_model():
    return types.SimpleNamespace(
        id="model-1",
        slug="modely",
        display_name="ModelY",
        deployed_version_id="v1",
    )


def _shape_with_columns(cols: set[str]):
    from src.semantic.snapshot_resolver import DeployedShape

    lc = {c.lower() for c in cols}
    return DeployedShape(
        measures=[], dimensions=[types.SimpleNamespace(name=name) for name in sorted(lc)],
        hidden_column_ids=set(),
        physical_columns_all=set(lc), physical_columns_visible=set(lc),
        hierarchy_rows=[],
    )


def _patched(mock_model, shape):
    stack = ExitStack()
    stack.enter_context(
        patch("src.semantic.binder._load_model", return_value=mock_model)
    )
    stack.enter_context(
        patch("src.semantic.binder.resolve_deployed_shape", return_value=shape)
    )
    return stack


def _complex_query(raw: str, *, from_tables, cte_aliases=(), select_star=False):
    return LogicalQuery(
        model_id="model-1",
        protocol="jdbc",
        raw_query=raw,
        requested_measures=[],
        requested_dimensions=[],
        filters=[],
        grain=[],
        order_by=[],
        limit=None,
        offset=None,
        query_fingerprint="fp-alias-scope",
        from_tables=list(from_tables),
        cte_aliases=list(cte_aliases),
        has_complex_sql=True,
        select_star=select_star,
    )


async def _bind(
    raw: str,
    *,
    from_tables=("modely",),
    cte_aliases=(),
    model,
    cols=None,
    select_star=False,
):
    from src.semantic.binder import bind_query_to_model

    shape = _shape_with_columns(MODEL_COLUMNS if cols is None else cols)
    query = _complex_query(
        raw,
        from_tables=from_tables,
        cte_aliases=cte_aliases,
        select_star=select_star,
    )
    db = AsyncMock()
    with _patched(model, shape):
        return await bind_query_to_model(query, db)


@pytest.mark.parametrize("sql", [
    "SELECT m.x FROM modely AS m(x)",
    "SELECT m.source_system FROM modely AS m(source_system)",
    "WITH q AS (SELECT m.x FROM modely AS m(x)) SELECT x FROM q",
    "SELECT x FROM (SELECT m.x FROM modely AS m(x)) q",
    "WITH q AS (SELECT source_system FROM modely) "
    "SELECT q.source_system FROM q JOIN modely AS m(source_system) ON TRUE",
])
async def test_model_table_positional_alias_list_is_refused(_mock_model, sql):
    """Bug-11941: a renamed physical ordinal is not a model field proof."""
    with pytest.raises(SemanticBindingError, match="Column-alias lists on model tables"):
        await _bind(sql, model=_mock_model, cte_aliases=("q",))


@pytest.mark.parametrize("sql,ctes", [
    ("WITH q(x) AS (SELECT source_system FROM modely) SELECT x FROM q", ("q",)),
    ("SELECT q.x FROM (SELECT source_system FROM modely) AS q(x)", ()),
    ("WITH modely AS (SELECT source_system FROM modely) SELECT m.x FROM modely AS m(x)", ("modely",)),
    ("SELECT m.source_system, v.x FROM modely m CROSS JOIN (VALUES (1)) AS v(x)", ()),
])
async def test_query_owned_relation_column_lists_still_bind(_mock_model, sql, ctes):
    assert await _bind(sql, model=_mock_model, cte_aliases=ctes) is not None


class TestQueryDefinedAliasResolves:

    @pytest.mark.parametrize("first,second,order,denied", [
        ("source_system", "source_system", "ordered_value", False),
        ("secret_bonus", "source_system", "ordered_value", True),
        ("source_system", "secret_bonus", "ordered_value", True),
        ("source_system", "source_system", "unpublished_value", True),
    ])
    async def test_union_output_order_keeps_branch_containment(
        self, _mock_model, first, second, order, denied,
    ):
        """Bug-12482: output ordering cannot authorize a hidden branch read."""
        sql = (f"SELECT {first} AS ordered_value FROM modely UNION ALL "
               f"SELECT {second} FROM modely ORDER BY {order}")
        if denied:
            with pytest.raises(SemanticBindingError):
                await _bind(sql, model=_mock_model)
        else:
            assert await _bind(sql, model=_mock_model) is not None

    async def test_aggregate_alias_in_order_by(self, _mock_model):
        # Q14.09 / Q15.03 / Q15.04 shape, single scope.
        bound = await _bind(
            "SELECT source_system, SUM(transaction_amount) AS total_amount "
            "FROM modely GROUP BY source_system ORDER BY total_amount DESC",
            model=_mock_model,
        )
        assert bound is not None
        assert "total_amount" in bound.complex_projection_names

    async def test_case_expression_alias_in_order_by(self, _mock_model):
        # Q15.05 shape, single scope.
        bound = await _bind(
            "SELECT CASE WHEN risk_score >= 90 THEN '90_PLUS' ELSE 'UNDER_90' END "
            "AS risk_band, COUNT(*) AS txn_count FROM modely ORDER BY risk_band",
            model=_mock_model,
        )
        assert bound is not None
        assert {"risk_band", "txn_count"} <= bound.complex_projection_names

    async def test_window_function_alias_in_order_by(self, _mock_model):
        # Q18.02 / Q18.03 / Q18.04 / Q18.12 shape.
        bound = await _bind(
            "SELECT payment_reference, transaction_currency, "
            "ROW_NUMBER() OVER (PARTITION BY transaction_currency "
            "ORDER BY transaction_amount DESC) AS rn_in_currency "
            "FROM modely ORDER BY transaction_currency, rn_in_currency",
            model=_mock_model,
        )
        assert bound is not None
        assert "rn_in_currency" in bound.complex_projection_names

    async def test_derived_table_output_name_projected_and_audited(self, _mock_model):
        bound = await _bind(
            "SELECT source_system, total_amount FROM ("
            "SELECT source_system, SUM(transaction_amount) AS total_amount "
            "FROM modely GROUP BY source_system) s "
            "WHERE total_amount > 0 ORDER BY total_amount DESC, source_system",
            model=_mock_model,
        )
        assert "total_amount" in bound.complex_projection_names

    async def test_cte_output_name_projected_and_audited(self, _mock_model):
        # Q15.05 as written: CASE alias defined in a CTE, projected by the outer
        # query, grouped and ordered by the CTE's output name.
        bound = await _bind(
            "WITH risk_bands AS (SELECT CASE WHEN risk_score >= 90 THEN 'HI' "
            "ELSE 'LO' END AS risk_band FROM modely) "
            "SELECT risk_band, COUNT(*) AS txn_count FROM risk_bands "
            "GROUP BY risk_band ORDER BY risk_band",
            from_tables=("modely", "risk_bands"),
            cte_aliases=("risk_bands",),
            model=_mock_model,
        )
        assert {"risk_band", "txn_count"} <= bound.complex_projection_names

    async def test_alias_in_order_by_with_nulls_last(self, _mock_model):
        # Q15.04: ordering modifiers must not defeat the standalone-term rule.
        bound = await _bind(
            "SELECT source_system, SUM(transaction_amount) AS total_amount "
            "FROM modely GROUP BY source_system "
            "ORDER BY total_amount DESC NULLS LAST, source_system",
            model=_mock_model,
        )
        assert bound is not None


class TestContainmentStillFailsClosed:
    """The negative boundary: model-column validation must NOT have become
    permissive. Each of these is a bare name that is NOT a modelled column."""

    async def test_unknown_column_still_rejected_with_existing_message(
        self, _mock_model,
    ):
        with pytest.raises(SemanticBindingError) as exc:
            await _bind(
                "SELECT source_system, secret_bonus FROM modely "
                "ORDER BY source_system",
                model=_mock_model,
            )
        assert "Unknown column(s) secret_bonus in model 'modely'" in str(exc.value)
        assert "only reference columns exposed by the deployed model" in str(exc.value)

    async def test_unknown_column_in_order_by_still_rejected(self, _mock_model):
        # No alias of that name exists, so ORDER BY resolves it to an input
        # column — an unmodelled physical read.
        with pytest.raises(SemanticBindingError, match="secret_bonus"):
            await _bind(
                "SELECT source_system FROM modely ORDER BY secret_bonus",
                model=_mock_model,
            )

    async def test_alias_is_not_visible_in_where(self, _mock_model):
        # PostgreSQL resolves a bare WHERE name to an INPUT column, never to an
        # output alias. Exempting it would authorise reading an unmodelled
        # ``secret_bonus`` column merely because the query aliased something to
        # that name.
        with pytest.raises(SemanticBindingError, match="secret_bonus"):
            await _bind(
                "SELECT SUM(transaction_amount) AS secret_bonus FROM modely "
                "WHERE secret_bonus > 100",
                model=_mock_model,
            )

    async def test_alias_does_not_win_in_group_by(self, _mock_model):
        """F-003-05 / Bug-9059: GROUP BY of a SELECT alias that is NOT a
        modelled input column is output grouping, not a physical read."""
        bound = await _bind(
            "SELECT source_system AS secret_bonus, COUNT(*) FROM modely "
            "GROUP BY secret_bonus",
            model=_mock_model,
        )
        assert bound is not None

    async def test_group_by_modelled_input_is_physical_read(self, _mock_model):
        """GROUP BY of a modelled column name is a physical read of that input."""
        bound = await _bind(
            "SELECT source_system, COUNT(*) FROM modely GROUP BY source_system",
            model=_mock_model,
        )
        assert bound is not None

    async def test_f003_04_values_alias_list_binds(self, _mock_model):
        """Bug-9045 / F-003-04: LATERAL VALUES AS x(a, b) published names bind."""
        bound = await _bind(
            "SELECT m.source_system, x.component_name, x.component_amount "
            "FROM modely AS m CROSS JOIN LATERAL ("
            "VALUES ('transaction_amount', COALESCE(m.transaction_amount, 0))"
            ") AS x(component_name, component_amount)",
            model=_mock_model,
        )
        assert bound is not None

    async def test_f003_04_mixed_star_named_alias_binds(self, _mock_model):
        """Bug-9045: mixed star + named alias on a CTE is a named output."""
        bound = await _bind(
            "WITH q AS (SELECT *, 1 AS extra FROM modely) SELECT extra FROM q",
            from_tables=("modely",),
            cte_aliases=("q",),
            model=_mock_model,
        )
        assert bound is not None

    async def test_f003_04_star_cte_unmodelled_salary_still_rejected(self, _mock_model):
        """F-003-02 / Bug-9045 regression: star CTE cannot disclose salary."""
        with pytest.raises(SemanticBindingError, match="salary"):
            await _bind(
                "WITH q AS (SELECT * FROM modely) SELECT salary FROM q",
                from_tables=("modely",),
                cte_aliases=("q",),
                model=_mock_model,
            )

    async def test_alias_is_not_visible_in_having(self, _mock_model):
        with pytest.raises(SemanticBindingError, match="secret_bonus"):
            await _bind(
                "SELECT source_system, SUM(transaction_amount) AS secret_bonus "
                "FROM modely GROUP BY source_system HAVING secret_bonus > 0",
                model=_mock_model,
            )

    async def test_alias_is_not_visible_to_a_sibling_select_item(self, _mock_model):
        # A select-list alias is not in scope for other select-list items.
        with pytest.raises(SemanticBindingError, match="secret_bonus"):
            await _bind(
                "SELECT SUM(transaction_amount) AS secret_bonus, secret_bonus "
                "FROM modely",
                model=_mock_model,
            )

    async def test_alias_inside_an_order_by_expression_is_not_exempt(
        self, _mock_model,
    ):
        # An output name must STAND ALONE: ``ORDER BY x`` resolves to the output
        # column, ``ORDER BY x + 1`` does not.
        with pytest.raises(SemanticBindingError, match="secret_bonus"):
            await _bind(
                "SELECT SUM(transaction_amount) AS secret_bonus FROM modely "
                "ORDER BY secret_bonus + 1",
                model=_mock_model,
            )

    async def test_qualified_alias_reference_is_not_exempt(self, _mock_model):
        # ``modely.secret_bonus`` names a COLUMN OF THE TABLE, never the alias.
        with pytest.raises(SemanticBindingError, match="secret_bonus"):
            await _bind(
                "SELECT SUM(transaction_amount) AS secret_bonus FROM modely "
                "ORDER BY modely.secret_bonus",
                model=_mock_model,
            )



class TestBug9458DerivedScopeContainment:
    """The supported derived-relation shapes must bind through production code.
    """

    async def test_q34_nested_star_wrappers_publish_count_alias(self, _mock_model):
        bound = await _bind(
            "SELECT * FROM ("
            "SELECT * FROM ("
            "SELECT * FROM ("
            "SELECT payment_status, COUNT(*) AS cnt FROM modely "
            "GROUP BY payment_status"
            ") AS l1"
            ") AS l2"
            ") AS l3 ORDER BY cnt DESC",
            model=_mock_model,
            select_star=True,
        )
        assert bound is not None

    async def test_q44_nested_star_wrappers_publish_rate_alias(self, _mock_model):
        bound = await _bind(
            "SELECT * FROM ("
            "SELECT * FROM ("
            "SELECT payment_status, SUM(fee_amount) / "
            "NULLIF(SUM(transaction_amount), 0) AS rate FROM modely "
            "GROUP BY payment_status"
            ") AS inner_rates WHERE rate > 0"
            ") AS outer_rates ORDER BY rate DESC",
            model=_mock_model,
            cols=MODEL_COLUMNS | {"fee_amount"},
            select_star=True,
        )
        assert bound is not None

    async def test_q39_values_alias_list_publishes_multiplier(self, _mock_model):
        bound = await _bind(
            # This is the JDBC gateway's normalized form: it removes relation
            # qualifiers from expressions but retains the VALUES alias list.
            "SELECT payment_reference, transaction_amount, multiplier, "
            "transaction_amount * multiplier AS scaled "
            "FROM modely CROSS JOIN (VALUES (1.0), (1.1), (1.25)) "
            "AS v(multiplier) ORDER BY payment_reference, multiplier LIMIT 30",
            model=_mock_model,
            cols=MODEL_COLUMNS | {"fee_amount"},
        )
        assert bound is not None
        assert {"multiplier", "scaled"} <= bound.complex_projection_names

    async def test_q34_mutation_to_unknown_outer_name_is_rejected(self, _mock_model):
        with pytest.raises(SemanticBindingError, match="secret_bonus"):
            await _bind(
                "SELECT * FROM ("
                "SELECT * FROM ("
                "SELECT * FROM ("
                "SELECT payment_status, COUNT(*) AS cnt FROM modely "
                "GROUP BY payment_status"
                ") AS l1"
                ") AS l2"
                ") AS l3 ORDER BY secret_bonus DESC",
                model=_mock_model,
                select_star=True,
            )

    async def test_q39_mutation_to_unpublished_values_name_is_rejected(
        self, _mock_model,
    ):
        with pytest.raises(SemanticBindingError, match="secret_bonus"):
            await _bind(
                "SELECT payment_reference, transaction_amount, secret_bonus, "
                "transaction_amount * secret_bonus AS scaled "
                "FROM modely CROSS JOIN (VALUES (1.0), (1.1), (1.25)) "
                "AS v(multiplier) ORDER BY payment_reference, secret_bonus LIMIT 30",
                model=_mock_model,
            )


class TestBug10286ModelFieldNamesInComplexSql:
    """Bug-10286: a model FIELD (calendar part, joined dimension) is part of the
    governed surface of complex SQL; an unmodelled column is still refused."""

    def _shape(self):
        from src.semantic.snapshot_resolver import DeployedShape

        lc = {c.lower() for c in MODEL_COLUMNS}
        dims = [types.SimpleNamespace(name="business_date_calendar_day"),
                types.SimpleNamespace(name="channel_name")]
        return DeployedShape(
            measures=[], dimensions=dims, hidden_column_ids=set(),
            physical_columns_all=set(lc), physical_columns_visible=set(lc),
            hierarchy_rows=[],
        )

    async def _bind_with_fields(self, raw, model):
        from src.semantic.binder import bind_query_to_model

        query = _complex_query(raw, from_tables=("modely",))
        with _patched(model, self._shape()):
            return await bind_query_to_model(query, AsyncMock())

    async def test_calendar_part_and_joined_dimension_bind(self, _mock_model):
        for field in ("business_date_calendar_day", "channel_name"):
            bound = await self._bind_with_fields(
                f"SELECT COUNT(1) FROM (SELECT 1 AS one FROM modely GROUP BY {field}) t",
                _mock_model,
            )
            assert bound is not None

    async def test_unmodelled_column_is_still_refused(self, _mock_model):
        with pytest.raises(SemanticBindingError, match="secret_bonus"):
            await self._bind_with_fields(
                "SELECT COUNT(1) FROM (SELECT secret_bonus FROM modely) t",
                _mock_model,
            )
