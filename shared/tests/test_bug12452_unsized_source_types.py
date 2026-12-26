"""Bug-12452: an unsized source type family never shortens an aggregate column.

Schema discovery records ``information_schema.columns.data_type``: ``character``
for a ``char(2)`` country code, ``character varying`` for any ``varchar(n)``.
Written back as a column type, ``character`` is ``char(1)`` and T-SQL's bare
``VARCHAR`` is ``varchar(1)``, so every longer value failed the aggregate build
("value too long for type character(1)"). The aggregate column is unbounded.

Guard: this module (and the demo reseed on a fresh stack). Tier: T2.
"""
from __future__ import annotations

import pytest

from shared.aggregate_type_mapping import grain_column_type

pytestmark = pytest.mark.unit

#: Each target's unbounded text type (a bare Snowflake VARCHAR is its maximum).
_UNBOUNDED = {
    "postgresql": "text", "redshift": "VARCHAR(MAX)", "sqlserver": "NVARCHAR(MAX)",
    "snowflake": "VARCHAR", "bigquery": "STRING", "hadoop_spark": "STRING", "databricks": "STRING",
}


@pytest.mark.parametrize("source_type", ["character varying", "varchar"])
@pytest.mark.parametrize("target", sorted(_UNBOUNDED))
def test_an_unsized_varying_family_is_unbounded_on_every_target(source_type, target):
    assert grain_column_type(target, source_type, "postgresql") == _UNBOUNDED[target]


@pytest.mark.parametrize("source_type", ["character", "CHARACTER", "char", "bpchar"])
@pytest.mark.parametrize("target", sorted(_UNBOUNDED))
def test_an_unsized_fixed_family_is_unbounded_and_blank_insensitive_on_postgresql(source_type, target):
    """Review D-6: ``bpchar`` keeps char(n)'s comparison ("US" = "US ")."""
    expected = "bpchar" if target == "postgresql" else _UNBOUNDED[target]
    assert grain_column_type(target, source_type, "postgresql") == expected


@pytest.mark.parametrize(("target", "expected"), [("postgresql", "BIT"), ("databricks", "BOOLEAN")])
def test_a_sql_server_bit_stays_a_boolean(target, expected):
    """Review D-2: SQL Server's ``bit`` is a boolean, not a bit string."""
    assert grain_column_type(target, "bit", "sqlserver") == expected


@pytest.mark.parametrize(("source_type", "target", "expected"), [
    ("character(2)", "postgresql", "character(2)"),
    ("varchar(20)", "sqlserver", "VARCHAR(20)"),
    ("integer", "postgresql", "integer"),
])
def test_a_sized_or_non_character_type_is_unchanged(source_type, target, expected):
    assert grain_column_type(target, source_type, "postgresql") == expected


@pytest.mark.parametrize(("target", "text"), [
    ("postgresql", "BPCHAR"), ("redshift", "VARCHAR(MAX)"), ("snowflake", "VARCHAR"),
    ("databricks", "STRING"), ("hadoop_spark", "STRING"), ("bigquery", "STRING"),
    ("sqlserver", "NVARCHAR(MAX)"),
])
@pytest.mark.parametrize("sized", [False, True])
def test_a_char_grain_aggregate_creates_a_type_the_target_has(target, text, sized):
    """Sized and unsized PostgreSQL bpchar use a target-supported text type."""
    from shared.semantic.materialization_plan import MaterializationPlan, render_materialization_plan

    canonical = (
        "BPCHAR(8)" if sized
        else grain_column_type("postgresql", "character", "postgresql")
    )
    expected = f"{text}(8)" if sized and target == "postgresql" else text
    rendered = render_materialization_plan(
        MaterializationPlan(
            drop_sql='DROP TABLE IF EXISTS "s"."t__staging"',
            create_sql=f'CREATE TABLE "s"."t__staging" ("code" {canonical}, "n" BIGINT)',
            select_sql='SELECT "code", COUNT(*) FROM x GROUP BY 1',
            column_defs=(("code", canonical), ("n", "BIGINT")),
        ),
        target_connector=target, source_connector="postgresql",
    )
    create = rendered.statements[-1].replace("\n", " ")
    assert f" {expected}" in create.upper()
    assert ("BPCHAR" in create.upper()) == (target == "postgresql")
    assert dict(rendered.column_defs)["code"].upper() == expected


def test_sqlserver_unbounded_text_is_unicode_in_ddl_and_column_metadata():
    """Bug-12512: the materialised SQL Server grain must preserve Unicode."""
    import sqlglot
    from sqlglot import exp
    from shared.semantic.materialization_plan import (
        MaterializationPlan,
        render_materialization_plan,
    )

    rendered = render_materialization_plan(
        MaterializationPlan(
            drop_sql='DROP TABLE IF EXISTS "s"."t__staging"',
            create_sql='CREATE TABLE "s"."t__staging" ("label" TEXT)',
            column_defs=(("label", "TEXT"),),
        ),
        target_connector="sqlserver",
    )
    create = sqlglot.parse_one(rendered.statements[-1], read="tsql")
    column = next(
        item for item in create.find_all(exp.ColumnDef)
        if item.this.name == "label"
    )
    ddl_type = column.args["kind"]
    metadata_type = exp.DataType.build(
        dict(rendered.column_defs)["label"], dialect="tsql",
    )

    def signature(data_type):
        return (
            data_type.this,
            tuple(param.name.upper() for param in data_type.expressions),
        )

    expected = (exp.DataType.Type.NVARCHAR, ("MAX",))
    assert signature(ddl_type) == expected
    assert signature(metadata_type) == expected
