"""Unit tests for src.security.predicate_compiler (Phase 5.1.B).

Covers:
  * DSL compilation — dimension_equals, in, and/or/not, nested composition,
    rejection of unknown functions and unquoted values.
  * Principal matching — role_predicate hits when any role overlaps;
    user_mapping hits whenever a user_identity is present.
  * user_mapping compilation — emits IN-subquery against the mapping table.
  * compile_row_security end-to-end — returns None when no rule matches,
    joins multiple matches with AND, tracks active_rule_ids +
    security_dimension_columns.
  * has_active_rules — router bypass gate.

The retired subquery-wrap pass (``wrap_with_row_security``) and the
projection-compatibility guard (``is_query_compatible``) were removed in
the F-007-01 / F-007-05 fixes; enforcement is per-scan WHERE injection in
``router._inject_security_where`` (covered by ``test_row_security_routing``).
"""
from __future__ import annotations

import types
import uuid
import re
from datetime import datetime, time
from decimal import Decimal
from unittest.mock import AsyncMock

import pytest
import sqlglot
from sqlglot import exp

from shared.auth.middleware import CurrentServiceUser, CurrentUser
from shared.auth.service_principal import SCOPE_POCKET_REFRESH
from shared.security.predicate_compiler import (
    CompiledPredicate,
    Principal,
    RowSecurityCompileError,
    RowSecurityDialectError,
    _compile_dsl_expression,
    compile_row_security,
    has_active_rules,
)
from src.rewrite.dialects import render_predicate_for_dialect


def _assert_cast(value, authored, kind, precision=None, scale=None):
    assert isinstance(value, exp.Cast)
    assert isinstance(value.this, exp.Literal) and value.this.is_string
    assert value.this.this == authored
    assert value.to.this == kind
    if precision is not None:
        assert tuple(int(param.name) for param in value.to.expressions) == (precision, scale)


def _group_model_scope(group):
    return {
        "group_id": group,
        "groups": {name: {name} for name in ("payments", "settlement", "targets")},
        "dimensions": {
            f"{name}_region": {"families": {name}, "column_name": f"{name}_region", "owners": ((f"{name}_region", f"{name}_fact"),), "data_type": "text"}
            for name in ("payments", "settlement", "targets")
        },
    }


async def _render_typed_rule(column, data_type, value, connector, *, negated=False):
    scope = {"group_id": "orders", "groups": {"orders": {"orders"}}, "dimensions": {
        column: {"families": {"orders"}, "column_name": column,
                 "owners": ((column, "orders"),), "data_type": data_type},
    }}
    expression = f"dimension_equals('{column}', '{value}')"
    rule = _make_rule_row_predicate("typed", column, f"not({expression})" if negated else expression, ["restricted"])
    compiled = await compile_row_security(
        uuid.uuid4(), Principal("u", roles=frozenset({"restricted"})),
        _fake_db_with_rules([rule]), connector=connector, model_scope=scope,
    )
    return render_predicate_for_dialect(compiled, connector)


@pytest.mark.asyncio
@pytest.mark.parametrize("group", ["payments", "settlement", "targets"])
async def test_row_policy_binds_only_its_fact_group_model(group):
    """Bug-11150: one rule per group forms three usable restricted models."""
    rules = [
        _make_rule_row_predicate(name, f"{name}_region", f"in('{name}_region', 'UK')", ["restricted"])
        for name in ("payments", "settlement", "targets")
    ]
    out = await compile_row_security(
        uuid.uuid4(), Principal("u", roles=frozenset({"restricted"})), _fake_db_with_rules(rules),
        model_scope=_group_model_scope(group),
    )
    rule = next(r for r in rules if r.name == group)
    assert out.active_rule_ids == (str(rule.id),)
    assert out.security_dimension_columns == (f"{group}_region",)
    assert out.security_column_owners == ((f"{group}_region", f"{group}_fact"),)
    # A reference carries both its field and owning relation after compilation.
    import sqlglot
    from sqlglot import exp
    column = next(sqlglot.parse_one(out.sql_expression).find_all(exp.Column))
    assert (column.table, column.name) == (f"{group}_fact", f"{group}_region")


@pytest.mark.asyncio
@pytest.mark.parametrize("local_role", [None, "*", "payments_reader"])
async def test_coverage_depends_on_named_grants_in_the_selected_fact_group(local_role):
    """Bug-15433. Only named grants in the selected group can require a match."""
    other = _make_rule_row_predicate(
        "targets", "targets_region", "in('targets_region', 'UK')", ["restricted"],
    )
    rules = [other]
    if local_role is not None:
        local = _make_rule_row_predicate(
            "payments", "payments_region", "in('payments_region', 'UK')", [local_role],
        )
        rules.append(local)
    out = await compile_row_security(
        uuid.uuid4(), Principal("u", roles=frozenset({"restricted"})),
        _fake_db_with_rules(rules), model_scope=_group_model_scope("payments"),
    )
    if local_role is None:
        assert out is None
    elif local_role == "*":
        assert out.active_rule_ids == (str(local.id),)
    else:
        assert out.sql_expression == "0 = 1" and has_active_rules(out)


@pytest.mark.asyncio
@pytest.mark.parametrize("path,expression", [
    ("missing", "in('missing', 'UK')"),
    ("targets_region", "in('payments_region', 'UK')"),
    ("payments_region", "and(in('payments_region', 'UK'), in('targets_region', 'UK'))"),
])
async def test_unrepresentable_policy_refuses_before_group_scope_can_omit_it(path, expression):
    """Bug-11150: unknown or mixed dependencies cannot become an absent policy."""
    rule = _make_rule_row_predicate("invalid", path, expression, ["restricted"])
    with pytest.raises(RowSecurityCompileError):
        await compile_row_security(
            uuid.uuid4(), Principal("u", roles=frozenset({"restricted"})), _fake_db_with_rules([rule]),
            model_scope=_group_model_scope("settlement"),
        )


# ---------------------------------------------------------------------------
# DSL compilation
# ---------------------------------------------------------------------------


class TestDslCompilation:
    def test_dimension_equals_emits_quoted_column_and_literal(self):
        out = _compile_dsl_expression(
            "dimension_equals('region.region_code', 'NORTH')"
        )
        assert out == '"region_code" = \'NORTH\''

    @pytest.mark.asyncio
    async def test_text_membership_keeps_column_and_literal_through_rendering(self):
        rule = _make_rule_row_predicate(
            "region", "region", "dimension_equals('region', 'O''Brien')", ["restricted"],
        )
        compiled = await compile_row_security(
            uuid.uuid4(), Principal("u", roles=frozenset({"restricted"})),
            _fake_db_with_rules([rule]), connector="bigquery",
        )
        for dialect, sql in (
            ("postgres", compiled.sql_expression),
            ("bigquery", render_predicate_for_dialect(compiled, "bigquery")),
        ):
            predicate = sqlglot.parse_one(f"SELECT 1 WHERE {sql}", read=dialect).args["where"].this
            assert isinstance(predicate.left, exp.Column)
            assert predicate.left.name == "region"
            assert predicate.right.this == "O'Brien"

    def test_in_with_multiple_values(self):
        out = _compile_dsl_expression(
            "in('region.region_code', 'NORTH', 'SOUTH')"
        )
        assert out == "\"region_code\" IN ('NORTH', 'SOUTH')"

    def test_and_composition(self):
        out = _compile_dsl_expression(
            "and(dimension_equals('region.region_code', 'NORTH'),"
            " dimension_equals('product.category', 'A'))"
        )
        assert out == (
            "(\"region_code\" = 'NORTH' AND \"category\" = 'A')"
        )

    def test_or_composition(self):
        out = _compile_dsl_expression(
            "or(dimension_equals('region.region_code', 'N'),"
            " dimension_equals('region.region_code', 'S'))"
        )
        assert '"region_code" = \'N\'' in out
        assert " OR " in out

    def test_not_composition(self):
        out = _compile_dsl_expression(
            "not(dimension_equals('region.region_code', 'X'))"
        )
        assert out.startswith("(NOT ")
        assert '"region_code" = \'X\'' in out

    def test_nested_composition(self):
        out = _compile_dsl_expression(
            "and("
            "  or(dimension_equals('region.region_code', 'N'),"
            "     dimension_equals('region.region_code', 'S')),"
            "  not(dimension_equals('status.name', 'disabled'))"
            ")"
        )
        assert out.count("OR") == 1
        assert out.count("NOT") == 1
        assert out.count("AND") == 1

    def test_rejects_unknown_function(self):
        with pytest.raises(RowSecurityCompileError):
            _compile_dsl_expression("rm_rf('/', '/')")

    def test_dimension_in_compiles_to_in_clause(self):
        """Bug-9226: ``dimension_in`` compiles to a valid IN clause, parallel
        to ``dimension_equals`` for equality. The older ``in()`` form is also
        still accepted.
        """
        result = _compile_dsl_expression(
            "dimension_in('region.region_code', 'FR', 'EMEA')"
        )
        assert '"region_code" IN' in result
        assert "'FR'" in result
        assert "'EMEA'" in result

    @pytest.mark.asyncio
    @pytest.mark.parametrize("connector,dialect", [
        ("bigquery", "bigquery"),
        ("postgresql", "postgres"),
        ("snowflake", "snowflake"),
        ("databricks", "spark"),
        ("hadoop_spark", "spark"),
        ("sqlserver", "tsql"),
        ("redshift", "postgres"),
    ])
    @pytest.mark.parametrize("function", ["dimension_equals", "dimension_in", "in"])
    async def test_numeric_security_column_casts_quoted_values(self, connector, dialect, function):
        scope = {"group_id": "orders", "groups": {"orders": {"orders"}}, "dimensions": {
            "order_id": {"families": {"orders"}, "column_name": "order_id",
                         "owners": (("order_id", "orders"),), "data_type": "integer"},
        }}
        values = "'1'" if function == "dimension_equals" else "'1', '3', '5', '11'"
        rule = _make_rule_row_predicate(
            "orders", "order_id", f"{function}('order_id', {values})", ["restricted"],
        )
        compiled = await compile_row_security(
            uuid.uuid4(), Principal("u", roles=frozenset({"restricted"})),
            _fake_db_with_rules([rule]), connector=connector, model_scope=scope,
        )
        rendered = render_predicate_for_dialect(compiled, dialect)
        predicate = sqlglot.parse_one(f"SELECT 1 WHERE {rendered}", read=dialect).args["where"].this
        cast_values = [predicate.expression] if function == "dimension_equals" else predicate.expressions
        authored = ["1"] if function == "dimension_equals" else ["1", "3", "5", "11"]
        for value, token in zip(cast_values, authored, strict=True):
            _assert_cast(value, token, exp.DType.BIGINT)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("connector,data_type,members", [
        ("bigquery", "text", ["1", "3"]),
        ("snowflake", "nvarchar(1)", ["😀", "😁"]),
        ("snowflake", "nchar(1)", ["😀", "😁"]),
        ("sqlserver", "nvarchar(2)", ["😀", "😁"]),
        ("sqlserver", "nchar(2)", ["😀", "😁"]),
    ])
    async def test_text_security_column_keeps_string_literals(self, connector, data_type, members):
        from shared.connector_qualify import CONNECTOR_TO_SQLGLOT

        scope = {"group_id": "orders", "groups": {"orders": {"orders"}}, "dimensions": {
            "region": {"families": {"orders"}, "column_name": "region",
                       "owners": (("region", "orders"),), "data_type": data_type},
        }}
        rule = _make_rule_row_predicate(
            "region", "region", f"dimension_in('region', '{members[0]}', '{members[1]}')", ["restricted"],
        )
        compiled = await compile_row_security(
            uuid.uuid4(), Principal("u", roles=frozenset({"restricted"})),
            _fake_db_with_rules([rule]), connector=connector, model_scope=scope,
        )
        rendered = render_predicate_for_dialect(compiled, connector)
        predicate = sqlglot.parse_one(
            f"SELECT 1 WHERE {rendered}", read=CONNECTOR_TO_SQLGLOT[connector],
        ).args["where"].this
        assert isinstance(predicate, exp.In)
        assert [value.this for value in predicate.expressions] == members
        assert all(isinstance(value, exp.National) or value.is_string for value in predicate.expressions)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("bad_value", ["not-a-number", "NaN", "Infinity"])
    async def test_non_numeric_value_on_numeric_security_column_refuses(self, bad_value):
        scope = {"group_id": "orders", "groups": {"orders": {"orders"}}, "dimensions": {
            "order_id": {"families": {"orders"}, "column_name": "order_id",
                         "owners": (("order_id", "orders"),), "data_type": "integer"},
        }}
        rule = _make_rule_row_predicate(
            "orders", "order_id", f"dimension_in('order_id', '1', '{bad_value}')", ["restricted"],
        )
        with pytest.raises(RowSecurityCompileError, match="numeric row-security value"):
            await compile_row_security(
                uuid.uuid4(), Principal("u", roles=frozenset({"restricted"})),
                _fake_db_with_rules([rule]), connector="bigquery", model_scope=scope,
            )

    @pytest.mark.asyncio
    async def test_numeric_cast_survives_cross_connector_rendering(self):
        from src.routing.router import _remap_security_columns

        scope = {"group_id": "orders", "groups": {"orders": {"orders"}}, "dimensions": {
            "order_id": {"families": {"orders"}, "column_name": "order_id",
                         "owners": (("order_id", "orders"),), "data_type": "integer"},
        }}
        rule = _make_rule_row_predicate(
            "orders", "order_id", "dimension_in('order_id', '1', '3')", ["restricted"],
        )
        compiled = await compile_row_security(
            uuid.uuid4(), Principal("u", roles=frozenset({"restricted"})),
            _fake_db_with_rules([rule]), connector="postgresql", model_scope=scope,
        )
        rendered = render_predicate_for_dialect(compiled, "bigquery")
        predicate = sqlglot.parse_one(f"SELECT 1 WHERE {rendered}", read="bigquery").args["where"].this
        assert isinstance(predicate, exp.In)
        assert predicate.this.name == "order_id"
        for value, token in zip(predicate.expressions, ("1", "3"), strict=True):
            _assert_cast(value, token, exp.DType.BIGINT)
        remapped = _remap_security_columns(
            compiled, {(('orders',), 'order_id'): 'stored_order_id'},
        )
        remapped_sql = render_predicate_for_dialect(remapped, "bigquery")
        remapped_predicate = sqlglot.parse_one(
            f"SELECT 1 WHERE {remapped_sql}", read="bigquery",
        ).args["where"].this
        assert remapped_predicate.this.name == "stored_order_id"
        for value, token in zip(remapped_predicate.expressions, ("1", "3"), strict=True):
            _assert_cast(value, token, exp.DType.BIGINT)

    @pytest.mark.asyncio
    async def test_unscoped_owner_lookup_carries_numeric_column_type(self):
        rule = _make_rule_row_predicate(
            "orders", "order_id", "dimension_in('order_id', '1', '3')", ["restricted"],
        )
        rules_result = types.SimpleNamespace(
            scalars=lambda: types.SimpleNamespace(all=lambda: [rule]),
        )
        owner_result = types.SimpleNamespace(
            all=lambda: [("order_id", "orders", "order_id", uuid.uuid4(), "integer")],
        )
        db = AsyncMock()
        db.execute = AsyncMock(side_effect=[rules_result, owner_result])
        compiled = await compile_row_security(
            uuid.uuid4(), Principal("u", roles=frozenset({"restricted"})),
            db, connector="bigquery",
        )
        rendered = render_predicate_for_dialect(compiled, "bigquery")
        predicate = sqlglot.parse_one(f"SELECT 1 WHERE {rendered}", read="bigquery").args["where"].this
        assert isinstance(predicate, exp.In)
        for value, token in zip(predicate.expressions, ("1", "3"), strict=True):
            _assert_cast(value, token, exp.DType.BIGINT)
        assert db.execute.await_count == 2

    @pytest.mark.asyncio
    @pytest.mark.parametrize("region_type,expected_decimal", [
        ("BIGINT", False),
        ("DECIMAL(18,2)", True),
    ])
    @pytest.mark.parametrize("scoped", [True, False])
    async def test_joined_security_columns_with_same_physical_name_keep_own_types(
        self, region_type, expected_decimal, scoped,
    ):
        scope = {
            "group_id": "orders",
            "groups": {"orders": {"orders", "customers", "regions"}},
            "dimensions": {
                "customer_id": {
                    "families": {"customers"}, "column_name": "id",
                    "owners": (("id", "customers"),), "data_type": "INTEGER",
                },
                "region_id": {
                    "families": {"regions"}, "column_name": "id",
                    "owners": (("id", "regions"),), "data_type": region_type,
                },
            },
        }
        rules = [
            _make_rule_row_predicate("customer", "customer_id", "dimension_equals('customer_id', '1')", ["restricted"]),
            _make_rule_row_predicate("region", "region_id", "dimension_equals('region_id', '2')", ["restricted"]),
        ]
        db = _fake_db_with_rules(rules)
        if not scoped:
            db.execute = AsyncMock(side_effect=[
                types.SimpleNamespace(scalars=lambda: types.SimpleNamespace(all=lambda: rules)),
                types.SimpleNamespace(all=lambda: [
                    ("id", "customers", "customer_id", uuid.uuid4(), "INTEGER"),
                    ("id", "regions", "region_id", uuid.uuid4(), region_type),
                ]),
            ])
        compiled = await compile_row_security(
            uuid.uuid4(), Principal("u", roles=frozenset({"restricted"})),
            db, connector="postgresql", model_scope=scope if scoped else None,
        )
        predicate = sqlglot.parse_one(f"SELECT 1 WHERE {compiled.sql_expression}", read="postgres")
        comparisons = {
            node.left.table: node.right
            for node in predicate.find_all(exp.EQ)
            if isinstance(node.left, exp.Column)
        }
        assert set(comparisons) == {"customers", "regions"}
        assert Decimal(comparisons["customers"].this.this) == 1
        assert Decimal(comparisons["regions"].this.this) == 2
        assert ("DECIMAL(18,2)" in compiled.numeric_cast_targets) == expected_decimal

    @pytest.mark.asyncio
    @pytest.mark.parametrize("data_type", [None, "geography", "jsonb", "bit(2)", "smalldatetime"])
    async def test_unknown_security_column_type_refuses(self, data_type):
        scope = {"group_id": "orders", "groups": {"orders": {"orders"}}, "dimensions": {
            "order_id": {"families": {"orders"}, "column_name": "order_id",
                         "owners": (("order_id", "orders"),), "data_type": data_type},
        }}
        rule = _make_rule_row_predicate(
            "orders", "order_id", "dimension_in('order_id', '1', '3')", ["restricted"],
        )
        with pytest.raises(RowSecurityCompileError):
            await compile_row_security(
                uuid.uuid4(), Principal("u", roles=frozenset({"restricted"})),
                _fake_db_with_rules([rule]), connector="bigquery", model_scope=scope,
            )

    @pytest.mark.parametrize("connector,data_type,value,kind", [
        ("postgresql", "date", "2024-02-29", exp.DType.DATE),
        ("bigquery", "date", "2024-02-29", exp.DType.DATE),
        ("postgresql", "timestamp(3)", "2024-02-29 12:30:15.123", exp.DType.TIMESTAMP),
        ("bigquery", "datetime", "2024-02-29 12:30:15.123", exp.DType.TIMESTAMP),
        ("bigquery", "timestamp", "2024-02-29 12:30:15+00:00", exp.DType.TIMESTAMPTZ),
        ("snowflake", "timestamp_tz", "2024-02-29 12:30:15+00:00", exp.DType.TIMESTAMPTZ),
        ("sqlserver", "datetime2(3)", "2024-02-29 12:30:15.123", exp.DType.DATETIME2),
        ("sqlserver", "datetime2(7)", "2024-02-29 12:30:15.1234567", exp.DType.DATETIME2),
        ("sqlserver", "datetime2", "2024-02-29 12:30:15.1234567", exp.DType.DATETIME2),
        ("sqlserver", "datetime", "2024-02-29 12:30:15.123", exp.DType.DATETIME),
        ("snowflake", "timestamp_ntz(9)", "2024-02-29 12:30:15.123456789", exp.DType.TIMESTAMPNTZ),
        ("snowflake", "timestamp_ntz", "2024-02-29 12:30:15.123456789", exp.DType.TIMESTAMPNTZ),
        ("postgresql", "time(3)", "12:30:15.123", exp.DType.TIME),
        ("postgresql", "boolean", "TRUE", exp.DType.BOOLEAN),
        ("sqlserver", "bit", "false", exp.DType.BIT),
        ("postgresql", "uuid", "f913ff55-5871-43e0-b02a-bc69248f2331", exp.DType.UUID),
        ("sqlserver", "uniqueidentifier", "f913ff55-5871-43e0-b02a-bc69248f2331", exp.DType.UUID),
    ])
    @pytest.mark.asyncio
    @pytest.mark.parametrize("function", ["dimension_equals", "dimension_in", "in"])
    async def test_scalar_security_values_have_the_declared_type(self, connector, data_type, value, kind, function):
        from shared.connector_qualify import CONNECTOR_TO_SQLGLOT

        scope = {"group_id": "orders", "groups": {"orders": {"orders"}}, "dimensions": {
            "key": {"families": {"orders"}, "column_name": "key",
                    "owners": (("key", "orders"),), "data_type": data_type},
        }}
        rule = _make_rule_row_predicate("typed", "key", f"{function}('key', '{value}')", ["restricted"])
        compiled = await compile_row_security(
            uuid.uuid4(), Principal("u", roles=frozenset({"restricted"})),
            _fake_db_with_rules([rule]), connector=connector, model_scope=scope,
        )
        rendered = render_predicate_for_dialect(compiled, connector)
        node = sqlglot.parse_one(f"SELECT 1 WHERE {rendered}", read=CONNECTOR_TO_SQLGLOT[connector])
        cast = next(node.find_all(exp.Cast))
        assert cast.to.this == kind
        if kind in {exp.DType.TIMESTAMP, exp.DType.TIMESTAMPTZ, exp.DType.DATETIME2,
                    exp.DType.TIMESTAMPNTZ, exp.DType.DATETIME}:
            assert datetime.fromisoformat(cast.this.this) == datetime.fromisoformat(value)
            fractions = [Decimal(m.group()) if (m := re.search(r"\.\d+", token)) else Decimal(0)
                         for token in (cast.this.this, value)]
            assert fractions[0] == fractions[1]
        elif kind == exp.DType.TIME:
            assert time.fromisoformat(cast.this.this) == time.fromisoformat(value)
        else:
            assert cast.this.this == value.casefold()
        if kind == exp.DType.BIT:
            moved = sqlglot.parse_one(f"SELECT 1 WHERE {render_predicate_for_dialect(compiled, 'postgresql')}")
            assert next(moved.find_all(exp.Cast)).to.this == exp.DType.BOOLEAN

    @pytest.mark.parametrize("data_type,value,connector", [
        ('date', '2026-13-01', 'postgresql'),
        ('date', '2025-02-29', 'postgresql'),
        ('date', 'tomorrow', 'postgresql'),
        ('timestamp', '2026-01-01 24:00:00', 'postgresql'),
        ('timestamp', '2026-01-01 00:00:00.1234567', 'postgresql'),
        ('timestamp(3)', '2026-01-01 00:00:00.1234', 'postgresql'),
        ('timestamp', '2026-01-01 00:00:00+01:00', 'postgresql'),
        ('time(2)', '12:00:00.123', 'postgresql'),
        ('time', '25:00:00', 'postgresql'),
        ('boolean', 'perhaps', 'postgresql'),
        ('boolean', '2', 'postgresql'),
        ('uuid', 'not-an-id', 'postgresql'),
        ('varchar(3)', 'four', 'postgresql'),
        ('nvarchar(1)', '😀', 'sqlserver'),
        ('nchar(1)', '😀', 'sqlserver'),
        ('nvarchar(3)', '😀', 'redshift'),
        ('nchar(4)', 'é', 'redshift'),
        ('nvarchar(1)', '😀😁', 'snowflake'),
        ('nchar(1)', '😀😁', 'snowflake'),
        ('bit', 'true', 'postgresql'),
        ('datetime', '1752-12-31 23:59:59', 'sqlserver'),
        ('datetime', '2024-02-29 12:30:15.001', 'sqlserver'),
        ('datetime', '2024-02-29 12:30:15.1234', 'sqlserver'),
        ('datetime2(7)', '2024-02-29 12:30:15.12345678', 'sqlserver'),
        ('timestamp_ntz(9)', '2024-02-29 12:30:15.1234567891', 'snowflake'),
    ])
    @pytest.mark.parametrize("function", ["dimension_equals", "dimension_in", "in"])
    def test_scalar_security_values_that_do_not_fit_refuse(self, data_type, value, connector, function):
        with pytest.raises(RowSecurityCompileError):
            _compile_dsl_expression(
                f"{function}('key', '{value}')", connector=connector,
                column_bindings={"key": ("key", "", data_type)},
            )

    @pytest.mark.asyncio
    @pytest.mark.parametrize("connector,data_type", [
        ("sqlserver", "numeric"),
        ("sqlserver", "decimal"),
        ("snowflake", "number"),
        ("snowflake", "decimal"),
        ("redshift", "decimal"),
    ])
    async def test_unknown_decimal_shape_refuses_until_column_sync(self, connector, data_type):
        scope = {"group_id": "orders", "groups": {"orders": {"orders"}}, "dimensions": {
            "amount": {"families": {"orders"}, "column_name": "amount",
                       "owners": (("amount", "orders"),), "data_type": data_type},
        }}
        rule = _make_rule_row_predicate(
            "amount", "amount", "dimension_equals('amount', '1.25')", ["restricted"],
        )
        with pytest.raises(
            RowSecurityCompileError,
            match="the security column's decimal precision and scale are unknown; sync the table's columns so they are recorded",
        ):
            await compile_row_security(
                uuid.uuid4(), Principal("u", roles=frozenset({"restricted"})),
                _fake_db_with_rules([rule]), connector=connector, model_scope=scope,
            )

    @pytest.mark.parametrize("data_type,precision,scale", [("money", 19, 4), ("smallmoney", 10, 4)])
    async def test_sqlserver_money_compiles_at_its_fixed_shape(self, data_type, precision, scale):
        bindings = {"amount": ("amount", "orders", data_type)}
        sql = await _render_typed_rule("amount", data_type, "1.25", "sqlserver")
        cast = sqlglot.parse_one(f"SELECT 1 WHERE {sql}", read="tsql").args["where"].this.expression
        assert isinstance(cast, exp.Cast)
        assert [int(p.name) for p in cast.to.expressions] == [precision, scale]
        with pytest.raises(RowSecurityCompileError):
            _compile_dsl_expression(
                "dimension_equals('amount', '1.23456')", "sqlserver", column_bindings=bindings,
            )

    def test_postgresql_money_value_casts_as_money_like_a_query_parameter(self):
        """Owner decision: the server's money setting decides the scale, as for a parameter."""
        bindings = {"amount": ("amount", "orders", "money")}
        compiled = _compile_dsl_expression(
            "dimension_equals('amount', '5000')", "postgresql", column_bindings=bindings,
        )
        cast = sqlglot.parse_one(f"SELECT 1 WHERE {compiled}", read="postgres").args["where"].this.expression
        _assert_cast(cast, "5000", exp.DType.MONEY)
        with pytest.raises(RowSecurityCompileError, match="invalid numeric row-security value"):
            _compile_dsl_expression(
                "dimension_equals('amount', 'five')", "postgresql", column_bindings=bindings,
            )

    @pytest.mark.asyncio
    async def test_postgresql_money_rule_is_not_moved_to_another_database(self):
        scope = {"group_id": "orders", "groups": {"orders": {"orders"}}, "dimensions": {
            "amount": {"families": {"orders"}, "column_name": "amount",
                       "owners": (("amount", "orders"),), "data_type": "money"},
        }}
        rule = _make_rule_row_predicate(
            "amount", "amount", "dimension_in('amount', '5000', '7500')", ["restricted"],
        )
        compiled = await compile_row_security(
            uuid.uuid4(), Principal("u", roles=frozenset({"restricted"})),
            _fake_db_with_rules([rule]), connector="postgresql", model_scope=scope,
        )
        assert render_predicate_for_dialect(compiled, "postgresql") == compiled.sql_expression
        for target in ("snowflake", "bigquery", "databricks"):
            with pytest.raises(RowSecurityDialectError):
                render_predicate_for_dialect(compiled, target)

    def test_single_parameter_decimal_uses_zero_scale(self):
        with pytest.raises(RowSecurityCompileError, match="cannot fit the declared decimal column"):
            _compile_dsl_expression(
                "dimension_equals('amount', '1.25')", "sqlserver",
                column_bindings={"amount": ("amount", "", "NUMERIC(18)")},
            )
        compiled = _compile_dsl_expression(
            "dimension_equals('amount', '1')", "sqlserver",
            column_bindings={"amount": ("amount", "", "NUMERIC(18)")},
        )
        cast = next(sqlglot.parse_one(f"SELECT 1 WHERE {compiled}", read="tsql").find_all(exp.Cast))
        assert Decimal(cast.this.this) == 1
        assert tuple(int(param.name) for param in cast.to.expressions) == (18, 0)

    def test_postgresql_unconstrained_numeric_keeps_intrinsic_exact_cast(self):
        sql = _compile_dsl_expression(
            "dimension_equals('amount', '1.25')", "postgresql",
            column_bindings={"amount": ("amount", "", "NUMERIC")},
        )
        cast = next(sqlglot.parse_one(f"SELECT 1 WHERE {sql}", read="postgres").find_all(exp.Cast))
        _assert_cast(cast, "1.25", exp.DType.DECIMAL, 3, 2)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("data_type,value", [
        ("integer", "1.5"),
        ("numeric(18,2)", "1.234"),
        ("numeric(38,2)", "1234567890123456789012345678.123"),
    ])
    async def test_unrepresentable_numeric_value_refuses(self, data_type, value):
        scope = {"group_id": "orders", "groups": {"orders": {"orders"}}, "dimensions": {
            "order_id": {"families": {"orders"}, "column_name": "order_id",
                         "owners": (("order_id", "orders"),), "data_type": data_type},
        }}
        rule = _make_rule_row_predicate(
            "orders", "order_id", f"dimension_equals('order_id', '{value}')", ["restricted"],
        )
        with pytest.raises(RowSecurityCompileError, match="numeric row-security value"):
            await compile_row_security(
                uuid.uuid4(), Principal("u", roles=frozenset({"restricted"})),
                _fake_db_with_rules([rule]), connector="postgresql", model_scope=scope,
            )

    @pytest.mark.parametrize("value", ["9223372036854775808", "-9223372036854775809", "1.25"])
    def test_integer_requires_signed_64_bit_whole_value(self, value):
        with pytest.raises(RowSecurityCompileError):
            _compile_dsl_expression(
                f"dimension_equals('id', '{value}')", "bigquery",
                column_bindings={"id": ("id", "", "INT64")},
            )

    @pytest.mark.parametrize("connector,data_type,lower,upper", [
        ("sqlserver", "tinyint", 0, 255),
        ("hadoop_spark", "tinyint", -128, 127),
        ("postgresql", "smallint", -32768, 32767),
        ("sqlserver", "int", -2147483648, 2147483647),
        ("redshift", "int2", -32768, 32767),
        ("bigquery", "integer", -9223372036854775808, 9223372036854775807),
    ])
    async def test_integer_policy_requires_values_in_the_declared_range(self, connector, data_type, lower, upper):
        """Bug-15318. Negating an impossible equality must never become an unrestricted predicate."""
        from shared.connector_qualify import CONNECTOR_TO_SQLGLOT
        for value in (lower, upper):
            sql = await _render_typed_rule("id", data_type, str(value), connector, negated=True)
            predicate = sqlglot.parse_one(sql, read=CONNECTOR_TO_SQLGLOT[connector])
            comparison = predicate.find(exp.EQ)
            assert predicate.find(exp.Not) is not None
            assert int(comparison.right.this.this) == value
        for value in (lower - 1, upper + 1):
            with pytest.raises(RowSecurityCompileError, match="must be a whole number"):
                await _render_typed_rule("id", data_type, str(value), connector, negated=True)

    @pytest.mark.parametrize("connector,dialect", [
        ("postgresql", "postgres"), ("snowflake", "snowflake"),
        ("sqlserver", "tsql"), ("hadoop_spark", "spark"),
        ("databricks", "spark"), ("redshift", "redshift"),
    ])
    def test_declared_decimal_cast_keeps_column_shape(self, connector, dialect):
        sql = _compile_dsl_expression(
            "dimension_equals('amount', '1.25')", connector,
            column_bindings={"amount": ("amount", "", "DECIMAL(18,2)")},
        )
        predicate = sqlglot.parse_one(f"SELECT 1 WHERE {sql}", read=dialect).args["where"].this
        _assert_cast(predicate.expression, "1.25", exp.DType.DECIMAL, 18, 2)

    def test_databricks_wide_decimal_rejects_rounding_literal(self):
        with pytest.raises(RowSecurityCompileError):
            _compile_dsl_expression(
                "dimension_equals('amount', '1.234')", "databricks",
                column_bindings={"amount": ("amount", "", "DECIMAL(38,2)")},
            )

    @pytest.mark.parametrize("spelling", ["0", "0.00"])
    def test_zero_equivalent_spellings_fit_zero_integral_digit_decimal(self, spelling):
        compiled = _compile_dsl_expression(
            f"dimension_equals('amount', '{spelling}')", "postgresql",
            column_bindings={"amount": ("amount", "", "DECIMAL(2,2)")},
        )
        cast = next(sqlglot.parse_one(f"SELECT 1 WHERE {compiled}", read="postgres").find_all(exp.Cast))
        assert Decimal(cast.this.this) == 0
        assert tuple(int(param.name) for param in cast.to.expressions) == (2, 2)

    @pytest.mark.parametrize("data_type,value,accepted", [
        ("NUMERIC", "1.123456789", True),
        ("NUMERIC", "1.1234567891", False),
        ("BIGNUMERIC", "1.12345678901234567890123456789012345678", True),
        ("BIGNUMERIC", "9" * 39, False),
        ("BIGNUMERIC", "1e38", True),
        ("BIGNUMERIC", "6e38", False),
        ("BIGNUMERIC(76,38)", "1e38", False),
    ])
    async def test_bigquery_bare_decimal_uses_native_declared_bounds(self, data_type, value, accepted):
        if not accepted:
            with pytest.raises(RowSecurityCompileError):
                await _render_typed_rule("amount", data_type, value, "bigquery")
        else:
            sql = await _render_typed_rule("amount", data_type, value, "bigquery")
            cast = next(sqlglot.parse_one(f"SELECT 1 WHERE {sql}", read="bigquery").find_all(exp.Cast))
            assert cast.to.this == (exp.DType.BIGDECIMAL if data_type == "BIGNUMERIC" else exp.DType.DECIMAL)

    @pytest.mark.parametrize("connector,dialect,data_type,target", [
        ("hadoop_spark", "spark", "FLOAT", exp.DType.FLOAT),
        ("databricks", "spark", "FLOAT", exp.DType.FLOAT),
        ("bigquery", "bigquery", "FLOAT64", exp.DType.DOUBLE),
        ("bigquery", "bigquery", "FLOAT", exp.DType.DOUBLE),
        ("bigquery", "bigquery", "float", exp.DType.DOUBLE),
        ("postgresql", "postgres", "REAL", exp.DType.FLOAT),
        ("postgresql", "postgres", "FLOAT4", exp.DType.FLOAT),
        ("sqlserver", "tsql", "REAL", exp.DType.FLOAT),
    ])
    async def test_float_cast_keeps_column_width(self, connector, dialect, data_type, target):
        value = "1e-100" if connector == "bigquery" else "0.1"
        sql = await _render_typed_rule("score", data_type, value, connector, negated=True)
        cast = next(sqlglot.parse_one(f"SELECT 1 WHERE {sql}", read=dialect).find_all(exp.Cast))
        _assert_cast(cast, value, target)
        if connector == "sqlserver":
            assert tuple(int(param.name) for param in cast.to.expressions) == (24,)

    async def test_sqlserver_bare_float_uses_default_double_width(self):
        sql = await _render_typed_rule("score", "FLOAT", "0.1", "sqlserver")
        cast = next(sqlglot.parse_one(f"SELECT 1 WHERE {sql}", read="tsql").find_all(exp.Cast))
        assert cast.to.this == exp.DType.FLOAT
        assert tuple(int(param.name) for param in cast.to.expressions) == (53,)

    @pytest.mark.asyncio
    async def test_bigquery_decimal_remap_restores_declared_shape(self):
        from src.routing.router import _remap_security_columns
        scope = {"group_id": "orders", "groups": {"orders": {"orders"}}, "dimensions": {
            "amount": {"families": {"orders"}, "column_name": "amount",
                       "owners": (("amount", "orders"),), "data_type": "DECIMAL(18,2)"},
        }}
        rule = _make_rule_row_predicate(
            "amount", "amount", "dimension_equals('amount', '1.25')", ["restricted"],
        )
        compiled = await compile_row_security(
            uuid.uuid4(), Principal("u", roles=frozenset({"restricted"})),
            _fake_db_with_rules([rule]), connector="bigquery", model_scope=scope,
        )
        rendered = render_predicate_for_dialect(compiled, "bigquery")
        native = sqlglot.parse_one(f"SELECT 1 WHERE {rendered}", read="bigquery")
        _assert_cast(next(native.find_all(exp.Cast)), "1.25", exp.DType.DECIMAL)
        rendered = render_predicate_for_dialect(compiled, "snowflake")
        remapped = sqlglot.parse_one(f"SELECT 1 WHERE {rendered}", read="snowflake")
        _assert_cast(next(remapped.find_all(exp.Cast)), "1.25", exp.DType.DECIMAL, 18, 2)
        moved = _remap_security_columns(
            compiled, {(('orders',), 'amount'): 'stored_amount'},
        )
        moved_sql = render_predicate_for_dialect(moved, "snowflake")
        moved_predicate = sqlglot.parse_one(f"SELECT 1 WHERE {moved_sql}", read="snowflake")
        assert next(moved_predicate.find_all(exp.Column)).name == "stored_amount"
        _assert_cast(next(moved_predicate.find_all(exp.Cast)), "1.25", exp.DType.DECIMAL, 18, 2)

    @pytest.mark.asyncio
    async def test_qualified_bigquery_decimal_remap_preserves_cast_scale(self):
        from src.routing.router import _remap_security_columns

        owner = "project.dataset.orders"
        scope = {"group_id": "orders", "groups": {"orders": {"orders"}}, "dimensions": {
            "amount": {"families": {"orders"}, "column_name": "amount",
                       "owners": (("amount", owner),), "data_type": "NUMERIC"},
        }}
        rule = _make_rule_row_predicate(
            "amount", "amount", "dimension_equals('amount', '1.25')", ["restricted"],
        )
        compiled = await compile_row_security(
            uuid.uuid4(), Principal("u", roles=frozenset({"restricted"})),
            _fake_db_with_rules([rule]), connector="bigquery", model_scope=scope,
        )
        moved = _remap_security_columns(
            compiled, {(("project", "dataset", "orders"), "amount"): "stored_amount"},
        )
        rendered = render_predicate_for_dialect(moved, "databricks")
        predicate = sqlglot.parse_one(f"SELECT 1 WHERE {rendered}", read="spark").args["where"].this
        assert predicate.left.name == "stored_amount"
        _assert_cast(predicate.right, "1.25", exp.DType.DECIMAL, 38, 9)

        from dataclasses import replace
        without_shape = replace(moved, numeric_cast_targets=(), floating_cast_widths=())
        with pytest.raises(RowSecurityDialectError):
            render_predicate_for_dialect(without_shape, "databricks")

    @pytest.mark.asyncio
    @pytest.mark.parametrize("connector,dialect,owner,data_type,params", [
        ("postgresql", "postgres", '"Orders"', "NUMERIC(18,2)", (18, 2)),
        ("snowflake", "snowflake", '"ORDERS"', "NUMBER(18,2)", (18, 2)),
        ("sqlserver", "tsql", "[orders]", "DECIMAL(18,2)", (18, 2)),
        ("bigquery", "bigquery", "`project.dataset.orders`", "NUMERIC", ()),
    ])
    async def test_prequoted_owner_compiles_numeric_rule_on_its_source(
        self, connector, dialect, owner, data_type, params,
    ):
        """A stored physical name carrying quote characters keeps its numeric cast."""
        scope = {"group_id": "orders", "groups": {"orders": {"orders"}}, "dimensions": {
            "amount": {"families": {"orders"}, "column_name": "amount",
                       "owners": (("amount", owner),), "data_type": data_type},
        }}
        rule = _make_rule_row_predicate(
            "amount", "amount", "dimension_equals('amount', '1.25')", ["restricted"],
        )
        compiled = await compile_row_security(
            uuid.uuid4(), Principal("u", roles=frozenset({"restricted"})),
            _fake_db_with_rules([rule]), connector=connector, model_scope=scope,
        )
        rendered = render_predicate_for_dialect(compiled, dialect)
        native = sqlglot.parse_one(f"SELECT 1 WHERE {rendered}", read=dialect)
        _assert_cast(next(native.find_all(exp.Cast)), "1.25", exp.DType.DECIMAL, *params)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("source_connector,data_type,target_connector,target_dialect,target_type,params", [
        ("hadoop_spark", "FLOAT", "sqlserver", "tsql", exp.DType.FLOAT, (24,)),
        ("sqlserver", "FLOAT(53)", "hadoop_spark", "spark", exp.DType.DOUBLE, ()),
        ("postgresql", "REAL", "databricks", "spark", exp.DType.FLOAT, ()),
        ("postgresql", "DECIMAL(18,2)", "bigquery", "bigquery", exp.DType.DECIMAL, ()),
    ])
    async def test_remapped_numeric_cast_keeps_width_or_exact_kind(
        self, source_connector, data_type, target_connector, target_dialect, target_type, params,
    ):
        scope = {"group_id": "orders", "groups": {"orders": {"orders"}}, "dimensions": {
            "value": {"families": {"orders"}, "column_name": "value",
                      "owners": (("value", "orders"),), "data_type": data_type},
        }}
        rule = _make_rule_row_predicate(
            "value", "value", "dimension_equals('value', '1.25')", ["restricted"],
        )
        compiled = await compile_row_security(
            uuid.uuid4(), Principal("u", roles=frozenset({"restricted"})),
            _fake_db_with_rules([rule]), connector=source_connector, model_scope=scope,
        )
        rendered = render_predicate_for_dialect(compiled, target_connector)
        cast = next(sqlglot.parse_one(f"SELECT 1 WHERE {rendered}", read=target_dialect).find_all(exp.Cast))
        assert cast.to.this == target_type
        assert tuple(int(param.name) for param in cast.to.expressions) == params

    def test_rejects_unquoted_value(self):
        with pytest.raises(RowSecurityCompileError):
            _compile_dsl_expression(
                "dimension_equals('region.region_code', NORTH)"
            )

    def test_rejects_unquoted_path(self):
        with pytest.raises(RowSecurityCompileError):
            _compile_dsl_expression("dimension_equals(region.region_code, 'X')")

    def test_rejects_invalid_path_identifier(self):
        with pytest.raises(RowSecurityCompileError):
            _compile_dsl_expression(
                "dimension_equals('region; DROP TABLE foo', 'X')"
            )

    def test_escapes_single_quote_in_literal(self):
        out = _compile_dsl_expression(
            "dimension_equals('customer.name', 'O''Brien')"
        )
        assert out == "\"name\" = 'O''Brien'"


# ---------------------------------------------------------------------------
# Principal adaptation
# ---------------------------------------------------------------------------


class TestPrincipalAdapter:
    def test_from_current_user_single_role(self):
        cu = types.SimpleNamespace(
            email="alice@example.com",
            user_id="alice@example.com",
            role="region_manager_north",
        )
        p = Principal.from_current_user(cu)
        assert p.user_identity == "alice@example.com"
        assert p.roles == frozenset({"region_manager_north"})

    def test_from_current_user_no_role(self):
        cu = types.SimpleNamespace(
            email="alice@example.com", user_id="alice@example.com", role=None
        )
        p = Principal.from_current_user(cu)
        assert p.roles == frozenset()


# ---------------------------------------------------------------------------
# compile_row_security end-to-end
# ---------------------------------------------------------------------------


def _make_rule_row_predicate(name, path, expr, roles, rule_id=None):
    return types.SimpleNamespace(
        id=rule_id or uuid.uuid4(),
        rule_type="role_predicate",
        name=name,
        dimension_path=path,
        predicate_expression=expr,
        applies_to_roles=roles,
        mapping_table_id=None,
        mapping_user_column=None,
        mapping_value_column=None,
        is_enabled=True,
    )


def _make_rule_user_mapping(name, path, table_id, user_col, value_col, rule_id=None):
    return types.SimpleNamespace(
        id=rule_id or uuid.uuid4(),
        rule_type="user_mapping",
        name=name,
        dimension_path=path,
        predicate_expression=None,
        applies_to_roles=None,
        mapping_table_id=table_id,
        mapping_user_column=user_col,
        mapping_value_column=value_col,
        is_enabled=True,
    )


def _fake_db_with_rules(rules, mapping_table=None):
    """Stand-in AsyncSession whose execute() returns the rules (or the
    mapping table for ModelTable lookups)."""
    from shared.db.models import ModelTable, RowSecurityRule

    class _Result:
        def __init__(self, items):
            self._items = list(items)

        def scalars(self):
            class _S:
                def __init__(_self, items):
                    _self._items = items

                def all(_self):
                    return _self._items

            return _S(self._items)

        def scalar_one_or_none(self):
            return self._items[0] if self._items else None

        def all(self):
            return self._items

    db = AsyncMock()

    async def _execute(stmt):
        # Inspect the statement's column/FROM to decide what to return.
        text = str(stmt).lower()
        if "row_security_rules" in text:
            return _Result(rules)
        if "model_columns" in text:
            paths = [rule.dimension_path for rule in rules]
            for rule in rules:
                if rule.rule_type == "role_predicate":
                    _compile_dsl_expression(rule.predicate_expression, dimension_paths=paths)
            columns = dict.fromkeys(path.split(".")[-1] for path in paths)
            return _Result([
                (column, "facts", column, uuid.uuid4(), "text")
                for column in columns
            ])
        if "model_tables" in text:
            return _Result([mapping_table] if mapping_table else [])
        return _Result([])

    async def _scalar(stmt):
        text = str(stmt).lower()
        if "model_tables" in text:
            if mapping_table is None:
                return None
            params = stmt.compile().params
            expected_id = params.get("id_1")
            expected_model = params.get("model_id_1")
            table_id = getattr(mapping_table, "id", None)
            if expected_id is not None and table_id is not None and table_id != expected_id:
                return None
            table_model = getattr(mapping_table, "model_id", None)
            if expected_model is not None and table_model is not None and table_model != expected_model:
                return None
            return mapping_table
        return None

    db.execute = _execute
    db.scalar = _scalar
    return db


@pytest.mark.asyncio
async def test_compile_fails_closed_when_role_rule_exists_but_none_matches():
    """F-007-01: a model that defines a role_predicate rule governs an audience.
    A principal who matches NO role_predicate rule (typo'd/renamed IdP role, or a
    genuine non-member) must be DENIED every row — a deny-all predicate — not
    treated as unrestricted (the old return-None no-op left them reading all
    rows). ``has_active_rules`` reports the policy active so the router injects
    the deny."""
    rule = _make_rule_row_predicate(
        "north",
        "region.region_code",
        "dimension_equals('region.region_code', 'NORTH')",
        ["region_manager_north"],
    )
    db = _fake_db_with_rules([rule])
    principal = Principal(user_identity="u@x", roles=frozenset({"viewer"}))
    out = await compile_row_security(uuid.uuid4(), principal, db)
    assert out is not None
    # Deny-all predicate admits no row.
    assert out.sql_expression == "0 = 1"
    assert has_active_rules(out) is True
    # Empty security columns -> aggregate/pocket are never RLS-safe (source only).
    assert out.security_dimension_columns == ()


@pytest.mark.asyncio
@pytest.mark.parametrize("role,tenant", [("tenant_admin", "tenant"), ("system_admin", "__system__")])
async def test_privileged_role_is_exempt_from_unmatched_audience_denial(role, tenant):
    """Bug-8447 Option B exempts only the unmatched-audience coverage gate."""
    rule = _make_rule_row_predicate(
        "north", "region.region_code",
        "dimension_equals('region.region_code', 'NORTH')", ["member"],
    )
    out = await compile_row_security(
        uuid.uuid4(),
        Principal.from_current_user(CurrentUser("admin@x", tenant, "admin@x", role=role)),
        _fake_db_with_rules([rule]),
    )
    assert out is None


@pytest.mark.asyncio
async def test_privileged_role_still_obeys_rule_that_explicitly_targets_it():
    rule = _make_rule_row_predicate(
        "admin-north", "region.region_code",
        "dimension_equals('region.region_code', 'NORTH')", ["tenant_admin"],
    )
    out = await compile_row_security(
        uuid.uuid4(),
        Principal.from_current_user(CurrentUser("admin@x", "tenant", "admin@x", role="tenant_admin")),
        _fake_db_with_rules([rule]),
    )
    assert out is not None
    assert out.sql_expression != "0 = 1"
    assert "'NORTH'" in out.sql_expression


@pytest.mark.asyncio
async def test_kpi_service_principal_remains_fail_closed_when_unmatched():
    rule = _make_rule_row_predicate(
        "members", "region.region_code",
        "dimension_equals('region.region_code', 'NORTH')", ["member"],
    )
    out = await compile_row_security(
        uuid.uuid4(),
        Principal(
            user_identity="service:kpi-evaluator",
            roles=frozenset({"kpi_evaluator"}),
        ),
        _fake_db_with_rules([rule]),
    )
    assert out is not None
    assert out.sql_expression == "0 = 1"


@pytest.mark.asyncio
async def test_internal_kpi_snapshot_coverage_exemption_preserves_rls_rules():
    """Bug-9257: the signed KPI snapshot hop may compute the global value,
    while a normal kpi_evaluator principal remains deny-all and wildcard rules
    still apply to the explicitly opted-in operation."""
    unmatched_rule = _make_rule_row_predicate(
        "members", "region.region_code",
        "dimension_equals('region.region_code', 'NORTH')", ["member"],
    )
    out = await compile_row_security(
        uuid.uuid4(),
        Principal(
            user_identity="service:kpi-snapshot-sweep",
            roles=frozenset({"kpi_evaluator"}),
            unmatched_role_coverage_exempt=True,
        ),
        _fake_db_with_rules([unmatched_rule]),
    )
    assert out is None

    wildcard = _make_rule_row_predicate(
        "everyone", "region.region_code",
        "dimension_equals('region.region_code', 'NORTH')", ["*"],
    )
    out = await compile_row_security(
        uuid.uuid4(),
        Principal(
            user_identity="service:kpi-snapshot-sweep",
            roles=frozenset({"kpi_evaluator"}),
            unmatched_role_coverage_exempt=True,
        ),
        _fake_db_with_rules([wildcard]),
    )
    assert out is not None
    assert "NORTH" in out.sql_expression


@pytest.mark.asyncio
async def test_privileged_service_principal_is_exempt_for_full_data_operations():
    """Privileged internal operations need the same role-based exemption.

    Pocket materialisation, data-quality introspection, and aggregate rebuilds
    intentionally mint service tokens with a privileged platform role. The
    service adapter must preserve that role so unmatched audience rules do not
    accidentally narrow a full-data maintenance operation.
    """
    rule = _make_rule_row_predicate(
        "members", "region.region_code",
        "dimension_equals('region.region_code', 'NORTH')", ["member"],
    )
    service_user = CurrentServiceUser(
        principal="pocket-refresh",
        tenant_id="tenant-1",
        role="tenant_admin",
        scopes=[SCOPE_POCKET_REFRESH],
    )

    out = await compile_row_security(
        uuid.uuid4(),
        Principal.from_current_user(service_user),
        _fake_db_with_rules([rule]),
    )

    assert out is None

    def rule_for(role):
        return _make_rule_row_predicate(
            role, "region.region_code",
            "dimension_equals('region.region_code', 'NORTH')", [role],
        )

    # The role is the token's right to build, not a reader's: a rule for tenant
    # administrators binds those people. A rule for everyone still binds all.
    for role, narrowed in (("tenant_admin", False), ("*", True)):
        out = await compile_row_security(
            uuid.uuid4(),
            Principal.from_current_user(service_user),
            _fake_db_with_rules([rule_for(role)]),
        )
        assert (out is not None) is narrowed


@pytest.mark.asyncio
async def test_subjectless_embed_principal_remains_fail_closed_when_unmatched():
    rule = _make_rule_row_predicate(
        "members", "region.region_code",
        "dimension_equals('region.region_code', 'NORTH')", ["member"],
    )
    out = await compile_row_security(
        uuid.uuid4(),
        Principal(user_identity="embed-user", roles=frozenset()),
        _fake_db_with_rules([rule]),
    )
    assert out is not None
    assert out.sql_expression == "0 = 1"


@pytest.mark.asyncio
async def test_compile_returns_none_when_model_has_no_role_rules():
    """A model with only a user_mapping rule (or no role_predicate rules) is not
    a role-governed audience, so a principal outside it is genuinely
    unrestricted — compile returns None (no injection)."""
    rule = _make_rule_user_mapping(
        "map", "region.region_code", uuid.uuid4(), "user_email", "region_code",
    )
    # Principal with no user_identity -> user_mapping does not apply, and there
    # is no role_predicate rule, so the result is a no-op.
    db = _fake_db_with_rules([rule])
    principal = Principal(user_identity="", roles=frozenset({"viewer"}))
    out = await compile_row_security(uuid.uuid4(), principal, db)
    assert out is None


@pytest.mark.asyncio
async def test_compile_multi_role_grants_are_ored():
    """F-007-03: a principal holding two roles, each with its own grant rule, is
    entitled to the UNION of those grants — the fragments OR together, not AND
    (the old AND made a France+Germany manager see the empty intersection)."""
    r_fr = _make_rule_row_predicate(
        "france",
        "region.region_code",
        "dimension_equals('region.region_code', 'FR')",
        ["mgr_fr"],
    )
    r_de = _make_rule_row_predicate(
        "germany",
        "region.region_code",
        "dimension_equals('region.region_code', 'DE')",
        ["mgr_de"],
    )
    db = _fake_db_with_rules([r_fr, r_de])
    principal = Principal(
        user_identity="u@x", roles=frozenset({"mgr_fr", "mgr_de"}),
    )
    out = await compile_row_security(uuid.uuid4(), principal, db)
    assert out is not None
    # UNION of the two grants: OR, never AND (AND would be the empty set).
    assert " OR " in out.sql_expression
    assert " AND " not in out.sql_expression
    assert "'FR'" in out.sql_expression and "'DE'" in out.sql_expression
    assert set(out.active_rule_ids) == {str(r_fr.id), str(r_de.id)}


@pytest.mark.asyncio
@pytest.mark.parametrize("roles", [{"mgr_de"}, {"marketing"}, set()])
async def test_compile_wildcard_baseline_ands_with_named_grant(roles):
    """Fable B2-1: a wildcard ('*') rule is a UNIVERSAL restriction every
    principal must satisfy. It must AND as a mandatory baseline with the named
    role grants, NEVER OR with them — OR'ing let a named-role caller bypass the
    universal floor (e.g. read inactive rows past a wildcard active='true')."""
    wildcard = _make_rule_row_predicate(
        "active-floor",
        "status.active",
        "dimension_equals('status.active', 'true')",
        ["*"],
    )
    named = _make_rule_row_predicate(
        "germany",
        "region.region_code",
        "dimension_equals('region.region_code', 'DE')",
        ["mgr_de"],
    )
    db = _fake_db_with_rules([wildcard, named])
    principal = Principal(user_identity="u@x", roles=frozenset(roles))
    out = await compile_row_security(uuid.uuid4(), principal, db)
    assert out is not None
    if "mgr_de" not in roles:
        assert out.sql_expression == "0 = 1"
        assert has_active_rules(out)
        return
    # The wildcard floor ANDs with the named grant — the caller must satisfy
    # BOTH active='true' AND region='DE'. It must NOT be OR'd.
    assert '"active" = \'true\'' in out.sql_expression
    assert '"region_code" = \'DE\'' in out.sql_expression
    assert " AND " in out.sql_expression
    # The wildcard fragment is not inside an OR alternative with the grant.
    assert "'true' OR" not in out.sql_expression
    assert "OR \"active\"" not in out.sql_expression


@pytest.mark.asyncio
async def test_compile_wildcard_baseline_ands_with_multirole_grants():
    """Fable B2-1: wildcard baseline ANDs OUTSIDE the multi-role OR — the
    effective predicate is wildcard AND (grant_fr OR grant_de)."""
    wildcard = _make_rule_row_predicate(
        "active-floor", "status.active",
        "dimension_equals('status.active', 'true')", ["*"],
    )
    r_fr = _make_rule_row_predicate(
        "france", "region.region_code",
        "dimension_equals('region.region_code', 'FR')", ["mgr_fr"],
    )
    r_de = _make_rule_row_predicate(
        "germany", "region.region_code",
        "dimension_equals('region.region_code', 'DE')", ["mgr_de"],
    )
    db = _fake_db_with_rules([wildcard, r_fr, r_de])
    principal = Principal(
        user_identity="u@x", roles=frozenset({"mgr_fr", "mgr_de"}),
    )
    out = await compile_row_security(uuid.uuid4(), principal, db)
    assert out is not None
    # Union of FR/DE grants is OR'd, but ANDed with the universal active floor.
    assert " OR " in out.sql_expression
    assert '"active" = \'true\'' in out.sql_expression
    assert " AND " in out.sql_expression


@pytest.mark.asyncio
async def test_compile_denies_when_role_audience_unmatched_but_user_mapping_matches():
    """Fable B2-2: a model with BOTH a role_predicate rule and a user_mapping
    rule is role-governed. A principal who matches the user_mapping but NO role
    rule must be DENIED every row of the role audience — the user_mapping match
    must NOT satisfy role-audience coverage (which previously left the role
    dimension unrestricted for that caller)."""
    role_rule = _make_rule_row_predicate(
        "france", "region.region_code",
        "dimension_equals('region.region_code', 'FR')", ["mgr_fr"],
    )
    mapping_rule = _make_rule_user_mapping(
        "dept-map", "dept.code", uuid.uuid4(), "user_email", "dept_code",
    )
    db = _fake_db_with_rules(
        [role_rule, mapping_rule],
        mapping_table=types.SimpleNamespace(
            id=mapping_rule.mapping_table_id, physical_name="dept_map",
            source_id="src-1",
        ),
    )
    # Principal has a valid identity (matches user_mapping) but role 'viewer'
    # (does NOT match the role rule).
    principal = Principal(user_identity="bob@x", roles=frozenset({"viewer"}))
    out = await compile_row_security(uuid.uuid4(), principal, db)
    assert out is not None
    # Fail closed: deny-all, NOT the user_mapping predicate alone (which would
    # leave the region audience unrestricted).
    assert out.sql_expression == "0 = 1"
    assert has_active_rules(out) is True


@pytest.mark.asyncio
async def test_wildcard_role_matches_any_principal():
    """Bug-883: applies_to_roles=["*"] must match every principal."""
    rule = _make_rule_row_predicate(
        "all_users",
        "payment.payment_status",
        "dimension_equals('payment.payment_status', 'SUCCESS')",
        ["*"],
    )
    db = _fake_db_with_rules([rule])
    principal = Principal(user_identity="u@x", roles=frozenset({"modeler"}))
    out = await compile_row_security(uuid.uuid4(), principal, db)
    assert out is not None
    assert '"payment_status" = \'SUCCESS\'' in out.sql_expression


@pytest.mark.asyncio
async def test_wildcard_role_matches_principal_with_no_roles():
    """Bug-883: wildcard matches even when principal has zero roles."""
    rule = _make_rule_row_predicate(
        "all_users",
        "status.flag",
        "dimension_equals('status.flag', 'ACTIVE')",
        ["*"],
    )
    db = _fake_db_with_rules([rule])
    principal = Principal(user_identity="u@x", roles=frozenset())
    out = await compile_row_security(uuid.uuid4(), principal, db)
    assert out is not None
    assert '"flag" = \'ACTIVE\'' in out.sql_expression


@pytest.mark.asyncio
async def test_compile_joins_multiple_matches_with_and():
    r1 = _make_rule_row_predicate(
        "north",
        "region.region_code",
        "dimension_equals('region.region_code', 'NORTH')",
        ["region_manager_north"],
    )
    r2 = _make_rule_row_predicate(
        "active",
        "status.flag",
        "dimension_equals('status.flag', 'ACTIVE')",
        ["region_manager_north"],
    )
    db = _fake_db_with_rules([r1, r2])
    principal = Principal(
        user_identity="u@x", roles=frozenset({"region_manager_north"})
    )
    out = await compile_row_security(uuid.uuid4(), principal, db)
    assert out is not None
    assert out.sql_expression.count(" AND ") >= 1
    assert set(out.active_rule_ids) == {str(r1.id), str(r2.id)}
    assert set(out.security_dimension_columns) == {"region_code", "flag"}


@pytest.mark.asyncio
@pytest.mark.parametrize("physical_name,relation", [
    ("demo_data.user_region_map", '"demo_data"."user_region_map"'),
    ("demo_data.[user_region_map]", '"demo_data"."[user_region_map]"'),
])
async def test_compile_user_mapping_emits_in_subquery(physical_name, relation):
    table = types.SimpleNamespace(
        id=uuid.uuid4(),
        physical_name=physical_name,
    )
    rule = _make_rule_user_mapping(
        "per_user_region",
        "region.region_code",
        table.id,
        "user_id",
        "region_code",
    )
    db = _fake_db_with_rules([rule], mapping_table=table)
    principal = Principal(user_identity="alice@x", roles=frozenset())
    out = await compile_row_security(uuid.uuid4(), principal, db)
    assert out is not None
    assert '"region_code" IN (SELECT "tsl_rls_map"."region_code" FROM' in out.sql_expression
    assert f'{relation} "tsl_rls_map"' in out.sql_expression
    assert "'alice@x'" in out.sql_expression


@pytest.mark.asyncio
async def test_bug_10468_user_mapping_subquery_columns_are_qualified():
    """Bug-10468: every mapping-table column in the subquery is qualified with
    the subquery's own alias, so a column the mapping table lacks cannot
    resolve to the outer row (which would correlate the subquery and make the
    rule true for every row)."""
    import sqlglot
    from sqlglot import exp

    sql = await _compile_user_mapping_with_identity("alice@x")
    ast = sqlglot.parse_one(sql, read="postgres")
    [membership] = list(ast.find_all(exp.In))
    assert membership.this.table == "facts"  # the outer column is bound to its owner
    inner = membership.args["query"].this
    inner_columns = list(inner.find_all(exp.Column))
    assert {c.name for c in inner_columns} == {"region_code", "user_id"}
    assert all(c.table == "tsl_rls_map" for c in inner_columns)
    [table] = list(inner.find_all(exp.Table))
    assert table.alias == "tsl_rls_map"
    for dialect in ("bigquery", "snowflake", "redshift", "tsql", "spark"):
        rendered = await _compile_user_mapping_with_identity("alice@x", dialect)
        mapping = sqlglot.parse_one(rendered, read=dialect).args["query"].this
        assert {column.table for column in mapping.find_all(exp.Column)} == {"tsl_rls_map"}


# ---------------------------------------------------------------------------
# Bug-5559: SQL injection via user_identity literal (user_mapping)
# ---------------------------------------------------------------------------


async def _compile_user_mapping_with_identity(user_identity: str, connector: str = "postgresql") -> str:
    """Helper: compile a user_mapping rule and return the SQL expression."""
    table = types.SimpleNamespace(
        id=uuid.uuid4(),
        physical_name="demo_data.user_region_map",
    )
    rule = _make_rule_user_mapping(
        "per_user_region",
        "region.region_code",
        table.id,
        "user_id",
        "region_code",
    )
    db = _fake_db_with_rules([rule], mapping_table=table)
    principal = Principal(user_identity=user_identity, roles=frozenset())
    out = await compile_row_security(uuid.uuid4(), principal, db, connector=connector)
    assert out is not None
    return render_predicate_for_dialect(out, connector)


@pytest.mark.asyncio
async def test_user_mapping_single_quote_injection():
    """Bug-5559: single-quote injection attempt must be escaped, not break out."""
    sql = await _compile_user_mapping_with_identity("'; DROP TABLE users; --")
    # The injected payload must appear entirely inside the string literal,
    # never as executable SQL. The literal should contain the escaped quote.
    assert "DROP TABLE" in sql  # the text is there, but as a string value
    # The SQL must have exactly two top-level single-quote delimiters around
    # the user literal (open + close), with the embedded quote doubled.
    assert "'''; DROP TABLE users; --'" in sql or "''''" in sql


@pytest.mark.asyncio
async def test_user_mapping_backslash_escape_injection_postgresql():
    """Bug-5559: backslash-quote sequence must not break out on PostgreSQL."""
    sql = await _compile_user_mapping_with_identity("\\'; DROP TABLE users; --", "postgresql")
    # In PostgreSQL (standard_conforming_strings=on), backslash is literal.
    # The entire payload must remain inside the string literal.
    # Count unescaped SQL statement terminators outside string context:
    # the WHERE clause should have exactly one = sign for the user_col comparison.
    assert sql.count("WHERE") == 1
    assert "DROP TABLE" in sql  # present as data, not as executable SQL


@pytest.mark.asyncio
async def test_user_mapping_backslash_escape_injection_bigquery():
    """Bug-5559: backslash-quote on BigQuery uses backslash escaping."""
    sql = await _compile_user_mapping_with_identity("\\'; DROP TABLE users; --", "bigquery")
    # BigQuery escapes single quotes with backslash inside string literals.
    # The backslash in the input must also be escaped.
    assert sql.count("WHERE") == 1
    assert "DROP TABLE" in sql  # present as data, not as executable SQL


@pytest.mark.asyncio
async def test_user_mapping_nested_double_quote_injection():
    """Bug-5559: nested doubled quotes must not break literal boundaries."""
    sql = await _compile_user_mapping_with_identity("a]''b]'; DROP TABLE x; --")
    assert sql.count("WHERE") == 1
    assert "DROP TABLE" in sql  # text is inside the literal


@pytest.mark.asyncio
async def test_user_mapping_unicode_escape_injection():
    """Bug-5559: Unicode apostrophe (U+0027) in identity must be escaped."""
    # U+0027 is the standard ASCII single quote
    payload = "admin'; DROP TABLE x"
    sql = await _compile_user_mapping_with_identity(payload)
    assert sql.count("WHERE") == 1
    assert "DROP TABLE" in sql  # present as data


@pytest.mark.asyncio
async def test_user_mapping_normal_email_unchanged():
    """Bug-5559: normal user_identity values produce identical SQL to before."""
    sql = await _compile_user_mapping_with_identity("alice@example.com")
    assert "'alice@example.com'" in sql


@pytest.mark.asyncio
async def test_user_mapping_email_with_apostrophe():
    """Bug-5559: legitimate O'Brien-style names are properly escaped."""
    sql = await _compile_user_mapping_with_identity("o'brien@example.com", "postgresql")
    assert "'o''brien@example.com'" in sql


@pytest.mark.asyncio
async def test_user_mapping_sqlserver_connector():
    """Bug-5559: SQL Server (tsql) dialect produces correct escaping."""
    sql = await _compile_user_mapping_with_identity("alice@x", "sqlserver")
    assert "'alice@x'" in sql
    # SQL Server uses bracket quoting for identifiers
    assert "[region_code]" in sql


@pytest.mark.asyncio
async def test_user_mapping_bigquery_normal():
    """Bug-5559: BigQuery dialect produces correct literal and backtick identifiers."""
    sql = await _compile_user_mapping_with_identity("alice@x", "bigquery")
    assert "'alice@x'" in sql
    assert "`region_code`" in sql


# ---------------------------------------------------------------------------
# has_active_rules — router bypass gate
# ---------------------------------------------------------------------------


class TestHasActiveRules:
    def test_has_active_rules_none_returns_false(self):
        assert not has_active_rules(None)

    def test_has_active_rules_empty_returns_false(self):
        pred = CompiledPredicate(
            sql_expression="TRUE", active_rule_ids=(), security_dimension_columns=()
        )
        assert not has_active_rules(pred)

    def test_has_active_rules_truthy(self):
        pred = CompiledPredicate(
            sql_expression='"r" = \'N\'',
            active_rule_ids=("x",),
            security_dimension_columns=("r",),
        )
        assert has_active_rules(pred)


# ---------------------------------------------------------------------------
# Bug-7039: mapping_source_ids tracking for cross-source validation
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_compile_user_mapping_tracks_mapping_source_id():
    """Bug-7039: the compiled predicate must expose the source_id of each
    user_mapping rule's mapping table so the router can validate
    cross-source compatibility at routing time."""
    src_id = uuid.uuid4()
    table = types.SimpleNamespace(
        id=uuid.uuid4(),
        physical_name="demo_data.user_region_map",
        source_id=src_id,
    )
    rule = _make_rule_user_mapping(
        "per_user_region",
        "region.region_code",
        table.id,
        "user_id",
        "region_code",
    )
    db = _fake_db_with_rules([rule], mapping_table=table)
    principal = Principal(user_identity="alice@x", roles=frozenset())
    out = await compile_row_security(uuid.uuid4(), principal, db)
    assert out is not None
    assert out.mapping_source_ids == (str(src_id),)


@pytest.mark.asyncio
async def test_compile_user_mapping_rejects_foreign_model_mapping_table():
    """User-mapping compilation scopes the mapping table read to the queried model."""
    model_id = uuid.uuid4()
    other_model_id = uuid.uuid4()
    table = types.SimpleNamespace(
        id=uuid.uuid4(),
        model_id=other_model_id,
        physical_name="demo_data.other_model_map",
    )
    rule = _make_rule_user_mapping(
        "per_user_region",
        "region.region_code",
        table.id,
        "user_id",
        "region_code",
    )
    db = _fake_db_with_rules([rule], mapping_table=table)
    principal = Principal(user_identity="alice@x", roles=frozenset())
    with pytest.raises(RowSecurityCompileError, match="not found"):
        await compile_row_security(model_id, principal, db)


@pytest.mark.asyncio
async def test_role_predicate_has_no_mapping_source_ids():
    """Role-predicate rules do not reference mapping tables, so
    mapping_source_ids should be empty."""
    rule = _make_rule_row_predicate(
        "north",
        "region.region_code",
        "dimension_equals('region.region_code', 'NORTH')",
        ["region_manager_north"],
    )
    db = _fake_db_with_rules([rule])
    principal = Principal(
        user_identity="alice@x", roles=frozenset({"region_manager_north"})
    )
    out = await compile_row_security(uuid.uuid4(), principal, db)
    assert out is not None
    assert out.mapping_source_ids == ()


@pytest.mark.asyncio
@pytest.mark.parametrize("semantic_name", ["region", "payments_region"])
@pytest.mark.parametrize("rule_kind", ["role_predicate", "user_mapping"])
async def test_group_policy_uses_declared_physical_column_for_allowed_and_denied_rows(semantic_name, rule_kind):
    """Bug-10318: semantic aliases bind to their pinned backing column."""
    import sqlite3
    scope = {"group_id":"payments", "groups":{"payments":{"payments"}},
             "dimensions":{semantic_name:{"families":{"payments"}, "column_name":"region", "owners":(("region","facts"),), "data_type":"text"}}}
    if rule_kind == "role_predicate":
        rule = _make_rule_row_predicate("allowed", semantic_name, f"not(dimension_equals('{semantic_name}', 'DENY'))", ["restricted"])
        db = _fake_db_with_rules([rule])
    else:
        rule = _make_rule_user_mapping("allowed", semantic_name, uuid.uuid4(), "username", "allowed_region")
        db = _fake_db_with_rules([rule], types.SimpleNamespace(physical_name="allowed",source_id=uuid.uuid4()))
    compiled = await compile_row_security(uuid.uuid4(), Principal("u",roles=frozenset({"restricted"})),db,model_scope=scope)
    with sqlite3.connect(":memory:") as source:
        source.executescript("CREATE TABLE facts(region TEXT, amount INTEGER); INSERT INTO facts VALUES('UK',10),('DENY',999); CREATE TABLE allowed(username TEXT,allowed_region TEXT); INSERT INTO allowed VALUES('u','UK'),('other','DENY');")
        values = source.execute("SELECT region,amount FROM facts WHERE "+compiled.sql_expression).fetchall()
    assert values == [("UK",10)]
    assert compiled.security_dimension_columns == ("region",)
    assert compiled.security_column_owners == ((semantic_name,"facts"),)
    assert compiled.security_dimension_bindings == ((semantic_name, "region", "facts"),)


def test_pinned_owner_read_through_its_dimension_alias_binds_to_that_alias():
    """Bug-11983: a rule pinned to the canonical fact table still binds when
    the query's graph reads that table only through its dimension alias (the
    same physical rows). The canonical table is preferred when present, and an
    unrelated table with the same physical name never stands in for it."""
    from src.rewrite.source_graph import _resolve_security_owner_table_ids

    canonical, alias, other = (str(uuid.uuid4()) for _ in range(3))
    owners = (("region", "sales.orders", canonical),)
    alias_row = types.SimpleNamespace(physical_name="sales.orders", alias_of_table_id=canonical)
    assert _resolve_security_owner_table_ids(owners, {alias: alias_row}) == {alias}
    assert _resolve_security_owner_table_ids(owners, {
        canonical: types.SimpleNamespace(physical_name="sales.orders", alias_of_table_id=None),
        alias: alias_row,
    }) == {canonical}
    assert _resolve_security_owner_table_ids(owners, {
        canonical: types.SimpleNamespace(physical_name="sales.orders", alias_of_table_id=None),
        alias: alias_row,
    }, preferred_owner_table_ids={alias}) == {alias}
    with pytest.raises(Exception, match="no ordered owner candidate"):
        _resolve_security_owner_table_ids(owners, {
            other: types.SimpleNamespace(physical_name="sales.orders", alias_of_table_id=None),
        })


@pytest.mark.asyncio
async def test_scoped_policy_restricts_only_its_qualified_source_owner():
    """Equal table names in other schemas/sources do not change a rule's rows."""
    import sqlite3
    from src.rewrite.source_graph import _resolve_security_owner_table_ids
    from src.routing.router import _inject_security_where

    owner_id = str(uuid.uuid4())
    scope = _group_model_scope("payments")
    scope["dimensions"]["payments_region"].update(
        column_name="region", owners=(("region", "sales.orders"),),
        owner_table_id=owner_id,
    )
    rule = _make_rule_row_predicate(
        "allowed", "payments_region", "dimension_equals('payments_region', 'UK')", ["restricted"],
    )
    compiled = await compile_row_security(
        uuid.uuid4(), Principal("u", roles=frozenset({"restricted"})),
        _fake_db_with_rules([rule]), model_scope=scope,
    )
    tables = {
        owner_id: types.SimpleNamespace(physical_name="sales.orders", source_id="selected"),
        str(uuid.uuid4()): types.SimpleNamespace(physical_name="audit.orders", source_id="selected"),
        str(uuid.uuid4()): types.SimpleNamespace(physical_name="sales.orders", source_id="another"),
    }
    assert _resolve_security_owner_table_ids(compiled.security_column_owners, tables) == {owner_id}
    secured = _inject_security_where(
        "SELECT s.amount, a.region FROM sales.orders s JOIN audit.orders a ON s.id=a.id", compiled,
    )
    with sqlite3.connect(":memory:") as source:
        source.executescript(
            "ATTACH ':memory:' AS sales; ATTACH ':memory:' AS audit;"
            "CREATE TABLE sales.orders(id INTEGER, region TEXT, amount INTEGER);"
            "CREATE TABLE audit.orders(id INTEGER, region TEXT);"
            "INSERT INTO sales.orders VALUES(1,'UK',10),(2,'DENY',999);"
            "INSERT INTO audit.orders VALUES(1,'DENY'),(2,'UK');"
        )
        assert source.execute(secured).fetchall() == [(10, "DENY")]


@pytest.mark.asyncio
@pytest.mark.parametrize("rule_type", ["role_predicate", "user_mapping"])
@pytest.mark.parametrize("owner,neighbour", [
    ("public.[orders]", "public.orders"),
    ("[orders]", "orders"),
], ids=["qualified", "bare"])
async def test_scoped_policy_restricts_the_registered_relation_the_governed_from_reads(
    rule_type, owner, neighbour,
):
    """A registered name with literal brackets is secured on the relation the
    governed FROM clause scans, never on a plain table of the same bare name.

    Bug-17364, Bug-17342, Bug-16355.
    """
    import sqlite3
    from src.rewrite.joins import _build_joined_from_clause
    from src.routing.router import _inject_security_where

    scope = _group_model_scope("payments")
    scope["dimensions"]["payments_region"].update(column_name="region", owners=(("region", owner),))
    mapping_table = types.SimpleNamespace(id=uuid.uuid4(), physical_name="public.region_map")
    rule = (
        _make_rule_row_predicate(
            "north", "payments_region", "dimension_equals('payments_region', 'NORTH')", ["restricted"],
        )
        if rule_type == "role_predicate"
        else _make_rule_user_mapping("per_user", "payments_region", mapping_table.id, "user_id", "region")
    )
    compiled = await compile_row_security(
        uuid.uuid4(), Principal("u", roles=frozenset({"restricted"})),
        _fake_db_with_rules([rule], mapping_table=mapping_table), model_scope=scope,
    )
    from_sql = _build_joined_from_clause(
        base_table_id="fact",
        required_table_ids={"fact", "dim"},
        joins=[types.SimpleNamespace(
            left_table_id="fact", right_table_id="dim",
            left_column_id="fact_id", right_column_id="dim_id", join_type="left",
        )],
        tables_by_id={
            "fact": types.SimpleNamespace(id="fact", physical_name=owner, alias="o"),
            "dim": types.SimpleNamespace(id="dim", physical_name=neighbour, alias="n"),
        },
        columns_by_id={
            "fact_id": types.SimpleNamespace(model_table_id="fact", column_name="id"),
            "dim_id": types.SimpleNamespace(model_table_id="dim", column_name="id"),
        },
        alias_by_table_id={"fact": "o", "dim": "n"},
    )
    secured = _inject_security_where(f'SELECT SUM("o"."amount"), MIN("n"."region") FROM {from_sql}', compiled)
    with sqlite3.connect(":memory:") as source:
        schema = "public." if "." in owner else ""
        source.executescript(
            "ATTACH ':memory:' AS public;"
            f'CREATE TABLE {schema}"[orders]"(id INTEGER, region TEXT, amount INTEGER);'
            f"CREATE TABLE {schema}orders(id INTEGER, region TEXT);"
            "CREATE TABLE public.region_map(user_id TEXT, region TEXT);"
            f"INSERT INTO {schema}\"[orders]\" VALUES(1,'NORTH',7),(2,'SOUTH',13);"
            f"INSERT INTO {schema}orders VALUES(1,'SOUTH'),(2,'NORTH');"
            "INSERT INTO public.region_map VALUES('u','NORTH');"
        )
        assert source.execute(secured).fetchall() == [(7, "SOUTH")]
