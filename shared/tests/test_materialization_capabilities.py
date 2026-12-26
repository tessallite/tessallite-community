"""Owner rule (2026-09-26): the build process never branches on connection type; the
per-database facts live in one capability table and callers ask ``supports``."""
from __future__ import annotations

import re
from pathlib import Path

import pytest

from shared.aggregate_quantiles import quantile_materialization_is_exact, quantiles_are_exact
from shared.semantic.materialization_plan import exact_percentiles, supports

ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.parametrize("name,expected", [
    ("postgresql", {"numeric_scale_probe", "atomic_swap", "incremental_delete_insert"}),
    ("postgres", {"numeric_scale_probe", "atomic_swap", "incremental_delete_insert"}),
    ("redshift", {"numeric_scale_probe", "atomic_swap", "incremental_delete_insert"}),
    ("snowflake", {"incremental_delete_insert"}),
    ("bigquery", set()),
    ("sqlserver", set()), ("tsql", set()),
    ("hadoop_spark", set()), ("spark", set()),
    ("databricks", set()),  # full refresh until the incremental DELETE is target-correct (review D-1)
    ("unknown-db", set()), (None, set()),
])
def test_boolean_capabilities_match_the_previous_lists(name, expected):
    features = {"numeric_scale_probe", "atomic_swap", "incremental_delete_insert"}
    assert {f for f in features if supports(name, f)} == expected


def test_percentile_exactness_is_unchanged():
    assert exact_percentiles("postgres") == exact_percentiles("redshift") == "any_target"
    assert exact_percentiles("spark") == "same_engine" and exact_percentiles("bigquery") == "none"
    assert quantiles_are_exact("postgresql") and quantiles_are_exact("spark")
    assert not quantiles_are_exact("bigquery") and not quantiles_are_exact(None)
    assert quantile_materialization_is_exact("postgres", "bigquery")
    assert quantile_materialization_is_exact("spark", "spark")
    assert quantile_materialization_is_exact("hadoop_spark", "spark")
    assert not quantile_materialization_is_exact("spark", "postgres")
    assert not quantile_materialization_is_exact("bigquery", "bigquery")


BUILD_FILES = [
    "services/optimizer/src/lifecycle/creator.py",
    "services/optimizer/src/ddl/postgres_ddl.py",
    "services/scheduler/src/jobs/full_refresh.py",
    "services/scheduler/src/jobs/incremental_refresh.py",
    "services/scheduler/src/ddl/postgres_ddl.py",
    "shared/semantic/aggregate_model_query.py",
    "shared/aggregate_round_trip.py",
]
# A comparison of a connection type / dialect against a literal database name.
_TYPE_BRANCH = re.compile(
    r"""(==|!=|\bin\b|not in)\s*[\(\[{]?\s*["'](postgres|postgresql|redshift|snowflake|bigquery|"""
    r"""spark|hadoop_spark|databricks|sqlserver|tsql)["']"""
)


@pytest.mark.parametrize("path", BUILD_FILES)
def test_build_path_has_no_connection_type_branch(path):
    offenders = [
        f"{path}:{number}: {line.strip()}"
        for number, line in enumerate((ROOT / path).read_text().splitlines(), 1)
        if _TYPE_BRANCH.search(line) and not line.lstrip().startswith("#")
    ]
    assert offenders == []


@pytest.mark.parametrize("name", [None, "unknown-db"])
def test_unknown_build_translation_refuses_before_executable_sql(name):
    from shared.semantic.materialization_plan import translate_canonical

    with pytest.raises(ValueError, match="Unsupported materialisation connector"):
        translate_canonical("SELECT 1", name)


@pytest.mark.parametrize("connector", ["postgresql", "redshift", "bigquery", "hadoop_spark", "snowflake", "sqlserver"])
def test_connector_grammar_matches_build_capability_and_quoted_values(connector):
    import sqlglot
    from shared.connector_qualify import CONNECTOR_TO_SQLGLOT_DIALECT, quote_identifier, quote_literal
    from shared.semantic.materialization_plan import capabilities_of

    dialect = CONNECTOR_TO_SQLGLOT_DIALECT[connector]
    assert capabilities_of(connector).sqlglot_dialect == dialect
    name, value = "a ] spaced", "a\\b's"
    parsed = sqlglot.parse_one(
        f"SELECT {quote_identifier(connector, name)}, {quote_literal(connector, value)}", read=dialect,
    )
    assert parsed.expressions[0].name == name
    assert parsed.expressions[1].this == value
