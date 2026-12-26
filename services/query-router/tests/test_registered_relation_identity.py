"""Governed FROM clauses read the registered table's own relation.

Table preview and registered-table profiling resolve a stored physical name
through ``registered_relation``. The joined FROM builder serves the governed
routes and must address that same relation, also when a name part carries literal bracket or backtick characters and a plain table of
the same bare name exists beside it.
"""
from __future__ import annotations

import types

import pytest
import sqlglot
from sqlglot import exp

from shared.connector_qualify import registered_relation_sql
from src.rewrite.joins import _build_joined_from_clause


def _relation_parts(from_sql: str) -> dict[str, tuple[str, ...]]:
    """Each relation the FROM text reads, by its query alias."""
    tree = sqlglot.parse_one(f"SELECT * FROM {from_sql}", read="postgres")
    return {table.alias: tuple(part.name for part in table.parts) for table in tree.find_all(exp.Table)}


def _fixture(fact_name: str, dim_name: str) -> dict:
    return dict(
        base_table_id="fact",
        required_table_ids={"fact", "dim"},
        joins=[types.SimpleNamespace(
            left_table_id="fact", right_table_id="dim",
            left_column_id="fact_customer", right_column_id="dim_id", join_type="left",
        )],
        tables_by_id={
            "fact": types.SimpleNamespace(id="fact", physical_name=fact_name, alias="o"),
            "dim": types.SimpleNamespace(id="dim", physical_name=dim_name, alias="c"),
        },
        columns_by_id={
            "fact_customer": types.SimpleNamespace(model_table_id="fact", column_name="customer_id"),
            "dim_id": types.SimpleNamespace(model_table_id="dim", column_name="id"),
        },
        alias_by_table_id={"fact": "o", "dim": "c"},
    )


@pytest.mark.parametrize(
    "fact_name,dim_name,expected",
    [
        ("public.[orders]", "public.customers", {"o": ("public", "[orders]"), "c": ("public", "customers")}),
        ("public.orders", "public.`customers`", {"o": ("public", "orders"), "c": ("public", "`customers`")}),
    ],
    ids=["literal-base", "literal-joined"],
)
def test_governed_from_reads_the_relation_preview_reads(fact_name, dim_name, expected):
    from_sql = _build_joined_from_clause(**_fixture(fact_name, dim_name))

    assert _relation_parts(from_sql) == expected
    preview = {
        alias: _relation_parts(f"{registered_relation_sql(name)} AS {alias}")[alias]
        for alias, name in (("o", fact_name), ("c", dim_name))
    }
    assert preview == expected


@pytest.mark.parametrize("key", ["[id]", "`id`", '"id"'])
def test_a_join_reads_the_registered_column_name_exactly(key):
    """Bug-19442: brackets or quotes that belong to a stored key name are part of it."""
    fixture = _fixture("public.orders", "public.customers")
    fixture["columns_by_id"]["dim_id"].column_name = key

    tree = sqlglot.parse_one(f"SELECT 1 FROM {_build_joined_from_clause(**fixture)}", read="postgres")

    assert {column.name for column in tree.find(exp.Join).args["on"].find_all(exp.Column)} == {"customer_id", key}
