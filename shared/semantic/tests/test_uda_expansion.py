"""A UDA may use another UDA of its table as an ordinary attribute (Bug-10639)."""
from __future__ import annotations

import types
import uuid

import pytest

from shared.semantic.uda_expansion import UdaReferenceError, expand_uda_expression

T = uuid.uuid4()
OTHER = uuid.uuid4()


def _uda(name, expression, table=T):
    return types.SimpleNamespace(id=uuid.uuid4(), table_id=table, name=name, expression=expression)


def _col(name, table=T):
    return types.SimpleNamespace(model_table_id=table, column_name=name)


COLUMNS = [_col("business_date"), _col("year")]


def test_an_expression_naming_no_other_attribute_is_unchanged():
    u = _uda("y", 'EXTRACT(YEAR FROM "business_date")')
    assert expand_uda_expression(u, [u], COLUMNS) == u.expression


def test_references_expand_recursively_to_physical_columns():
    year = _uda("d_year", "EXTRACT(YEAR FROM business_date)")
    month = _uda("d_month", "EXTRACT(MONTH FROM business_date)")
    key = _uda("d_ym", "d_year * 100 + d_month")
    label = _uda("d_ym_label", "CAST(d_ym AS TEXT)")
    out = expand_uda_expression(label, [year, month, key, label], COLUMNS)
    assert "d_year" not in out and "d_month" not in out and "d_ym" not in out
    assert out.count("business_date") == 2


def test_a_physical_column_wins_over_an_attribute_of_the_same_name():
    # A generated attribute named "year" whose expression is the physical
    # column "year" is not a reference to itself.
    year = _uda("year", '"year"')
    assert expand_uda_expression(year, [year], COLUMNS) == '"year"'


def test_legacy_attribute_keeps_its_exact_source_identity_with_case_distinct_columns():
    lower, upper = _col("amount"), _col("Amount")
    lower.id, upper.id = "lower-column", "upper-column"
    attribute = _uda("derived", "Amount * 2")
    dependencies = set()

    expand_uda_expression(attribute, [attribute], [lower, upper], dependencies=dependencies)

    assert ("physical_column", upper.id) in dependencies
    assert ("physical_column", lower.id) not in dependencies
    with pytest.raises(UdaReferenceError, match="ambiguous ignoring letter case"):
        expand_uda_expression(_uda("derived", "AMOUNT * 2"), [], [lower, upper])


def test_qualified_sibling_expansion_keeps_and_checks_table_identity():
    table = types.SimpleNamespace(
        alias="fact",
        display_name="Fact",
        physical_name="warehouse.public.orders",
    )
    amount = _uda("net", "amount * 0.9")
    owner_columns = [*COLUMNS, _col("amount")]

    for expression in (
        "fact.net",
        "Fact.net",
        "orders.net",
        "public.orders.net",
        "warehouse.public.orders.net",
    ):
        label = _uda("label", expression)
        expanded = expand_uda_expression(
            label, [amount, label], owner_columns, owner_table=table
        )
        assert "amount" in expanded and "net" not in expanded

    for expression in (
        "public.net",
        "public.amount",
        "warehouse.net",
        "other.orders.net",
        "evil.public.orders.net",
    ):
        wrong_table = _uda("label", expression)
        with pytest.raises(UdaReferenceError, match="qualifier"):
            expand_uda_expression(
                wrong_table, [amount, wrong_table], owner_columns, owner_table=table
            )

    label = _uda("label", "public.orders.net")
    with pytest.raises(UdaReferenceError, match="qualifier"):
        expand_uda_expression(label, [amount, label], owner_columns)


def test_attributes_of_other_tables_are_not_references():
    elsewhere = _uda("d_year", "1", table=OTHER)
    u = _uda("x", "d_year + 1")
    assert expand_uda_expression(u, [u, elsewhere], COLUMNS) == "d_year + 1"


def test_a_cycle_is_refused():
    a = _uda("a", "b + 1")
    b = _uda("b", "a + 1")
    with pytest.raises(UdaReferenceError, match="cycle"):
        expand_uda_expression(a, [a, b], COLUMNS)
    self_ref = _uda("s", "s + 1")
    with pytest.raises(UdaReferenceError, match="cycle"):
        expand_uda_expression(self_ref, [self_ref], COLUMNS)


def test_complete_dependency_collection_uses_existing_resolution_and_physical_precedence():
    raw_date = types.SimpleNamespace(id=uuid.uuid4(), model_table_id=T, column_name="business_date")
    physical_year = types.SimpleNamespace(id=uuid.uuid4(), model_table_id=T, column_name="year")
    date_attribute = _uda("effective_date", 'CAST("business_date" AS DATE)')
    key = _uda("key", 'EXTRACT(YEAR FROM "effective_date") + "year"')
    shadowed = _uda("year", "999")
    dependencies = set()
    rendered = expand_uda_expression(key, [key, date_attribute, shadowed], [raw_date, physical_year], dependencies=dependencies)
    assert "999" not in rendered
    assert dependencies == {("user_defined_attribute", str(key.id)), ("user_defined_attribute", str(date_attribute.id)),
                            ("physical_column", str(raw_date.id)), ("physical_column", str(physical_year.id))}


@pytest.mark.parametrize("expression", ["missing_operand + 1", 'other.business_date', "x + 1"])
def test_dependency_collection_never_certifies_unknown_cross_table_or_cycle(expression):
    root = _uda("x", expression)
    with pytest.raises(UdaReferenceError):
        expand_uda_expression(root, [root], COLUMNS, owner_table={"alias": "facts"}, dependencies=set())


def test_dependency_collection_rejects_ambiguous_sibling_identity():
    first, second, root = _uda("sibling", "1"), _uda("SIBLING", "2"), _uda("root", "sibling + 1")
    with pytest.raises(UdaReferenceError, match="Ambiguous user-defined attribute operand"):
        expand_uda_expression(root, [first, second, root], COLUMNS, dependencies=set())
