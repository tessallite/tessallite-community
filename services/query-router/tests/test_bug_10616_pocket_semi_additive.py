"""Bug-10616: the pocket route must not serve a bare semi-additive measure.

The pocket rewrite keeps the caller's SQL and only swaps the model for the
cached pocket table. For ``SELECT region, closing FROM bank GROUP BY region``
that read the cached fact rows with the caller's own GROUP BY: one arbitrary
account row per group on an engine that accepts it (the old row-level method,
120 or 70 instead of 190), an "ungrouped column" error on PostgreSQL. The
source route applies the period rule to per-date totals (Bug-10610: 190).

The pocket rewriter now refuses a bare semi-additive measure with
``PocketRewriteUnsupported``; the router records REWRITE_UNSAFE and serves the
source route, exactly as the aggregate route does. An explicit ``SUM(closing)``
aggregates the column on every route and is still served from the pocket.

Test escape: Bug-10610 guarded the source and aggregate routes; the pocket
rewrite was never run with a semi-additive measure. Guard: this file. Tier: T3.
"""
from __future__ import annotations

import sqlite3
import types
from copy import copy
from datetime import datetime, timezone
from decimal import Decimal
from unittest.mock import AsyncMock, patch

import pytest
import sqlglot

from conftest import attach_fixture_deployed_shape, pocket_columns
from test_bug_10610_semi_additive_per_date_totals import (
    DIMENSIONS,
    MEASURES,
    TWO_ACCOUNTS,
    _FakeDB,
    _bound,
    _binder_patches,
    _execute,
    _source_sql,
)

from src.ir.logical_query import PocketMatchResult
from src.rewrite.calendar_support import bare_semi_additive_measure
from src.rewrite.pocket import PocketRewriteUnsupported, rewrite_for_pocket
from src.routing.pocket_matcher import PocketSkipReason
from src.routing.router import route_query
from label_ids import label_id

pytestmark = pytest.mark.unit

_POCKET = types.SimpleNamespace(
    id="pocket-bank",
    model_id=label_id("m1"),
    status="fresh",
    query_fingerprint="fp-bank",
    last_refresh_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
    predicates=[],
    physical_table_name="pk_bank",
    target_schema=None,
    # The columns of the pocket table built in ``_run_on_pocket``.
    **pocket_columns(
        "snap_date", "snap_month", "account", "region", "closing", "opening",
        "low", "high", "avg_bal", "flow",
    ),
)


def _run_on_pocket(sql: str, *, with_probe=False) -> list[tuple]:
    """Execute pocket SQL on a pocket table holding the model's fact rows,
    with every measure column under its model name (the pocket's columns)."""
    conn = sqlite3.connect(":memory:")
    try:
        conn.execute(
            "CREATE TABLE pk_bank (snap_date TEXT, snap_month TEXT, account TEXT, "
            "region TEXT, closing NUMERIC, opening NUMERIC, low NUMERIC, "
            "high NUMERIC, avg_bal NUMERIC, flow NUMERIC)"
        )
        conn.executemany(
            "INSERT INTO pk_bank VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [(d, d[:7], a, r, v, v, v, v, v, v) for d, a, r, v in TWO_ACCOUNTS],
        )
        if with_probe:
            conn.execute("ALTER TABLE pk_bank ADD COLUMN private_check INTEGER DEFAULT 1")
        return conn.execute(sql).fetchall()
    finally:
        conn.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("measure", ["closing", "opening", "low", "high", "avg_bal"])
@pytest.mark.parametrize("grain", ["region", "snap_month", "account"])
async def test_pocket_rewrite_refuses_a_bare_semi_additive_measure(measure, grain):
    bound = await _bound(f"SELECT {grain}, {measure} FROM bank GROUP BY {grain}")
    with pytest.raises(PocketRewriteUnsupported, match="semi-additive"):
        rewrite_for_pocket(bound, _POCKET, "postgres")


@pytest.mark.asyncio
async def test_bare_semi_additive_beside_an_additive_measure_is_refused():
    bound = await _bound("SELECT region, flow, closing FROM bank GROUP BY region")
    with pytest.raises(PocketRewriteUnsupported):
        rewrite_for_pocket(bound, _POCKET, "postgres")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("projection", "reason"),
    [
        (
            "closing AS defined_value, SUM(closing) AS summed_value",
            "semi-additive",
        ),
        (
            "SUM(closing) AS summed_value, closing AS defined_value",
            "semi-additive",
        ),
        (
            "flow AS defined_flow, COALESCE(SUM(flow), 0) AS summed_flow, "
            "SUM(closing) AS total_closing",
            "not aggregated",
        ),
        (
            "SUM(flow) AS summed_flow, flow AS defined_flow, "
            "SUM(closing) AS total_closing",
            "not aggregated",
        ),
        ("flow + SUM(flow) AS mixed_flow", "not aggregated"),
        ("SUM(flow) + flow AS mixed_flow", "not aggregated"),
        ("closing + SUM(closing) AS mixed_closing", "semi-additive"),
    ],
)
async def test_pocket_checks_each_measure_projection_occurrence(projection, reason):
    """MAIN-04 / Bug-10626: an aggregate occurrence cannot mask a bare
    occurrence of the same measure, including aliases and scalar expressions."""
    bound = await _bound(
        f"SELECT region, {projection} FROM bank GROUP BY region"
    )
    with pytest.raises(PocketRewriteUnsupported, match=reason):
        rewrite_for_pocket(bound, _POCKET, "postgres")


@pytest.mark.asyncio
async def test_router_serves_the_source_known_answer_instead_of_the_pocket():
    """Router level: a matched pocket is skipped as REWRITE_UNSAFE and the
    source route serves the closing balance 190 (both accounts on the last
    date), not a pocket row."""
    raw = "SELECT region, closing FROM bank GROUP BY region"
    bound = await _bound(raw)
    db = _FakeDB()
    await attach_fixture_deployed_shape(bound, db)
    bound.deployed_shape.dimensions = DIMENSIONS
    bound.deployed_shape.measures = MEASURES
    with patch(
        "src.routing.aggregate_matcher.load_active_aggregates",
        new_callable=AsyncMock, return_value=[],
    ), patch(
        "src.routing.router.find_best_pocket", new_callable=AsyncMock,
        return_value=PocketMatchResult(pocket=_POCKET),
    ):
        decision = await route_query(bound, db)
    assert decision.route_type == "source"
    assert decision.pocket_id is None
    assert decision.pocket_skipped_reason == PocketSkipReason.REWRITE_UNSAFE
    assert _execute(decision.rewritten_query, TWO_ACCOUNTS) == [("EU", 190)]


@pytest.mark.asyncio
@pytest.mark.parametrize("sql", [
    "SELECT AVG(flow) FROM bank",
    "SELECT AVG(s.flow) FROM (SELECT ROUND(flow, 2) AS flow FROM bank) s",
    "SELECT AVG(CAST(flow AS DECIMAL(38,20))) FROM bank",
])
async def test_redshift_pocket_average_refusal_falls_back_to_postgres_source(sql):
    """Bug-13423: unbounded and unrepresentable pocket AVG use the PostgreSQL source."""
    bound = await _bound(sql)
    db = _FakeDB()
    await attach_fixture_deployed_shape(bound, db)
    with patch(
        "src.routing.aggregate_matcher.load_active_aggregates",
        new_callable=AsyncMock, return_value=[],
    ), patch(
        "src.routing.router.find_best_pocket", new_callable=AsyncMock,
        return_value=PocketMatchResult(pocket=_POCKET),
    ), patch(
        "src.routing.router._resolve_aggregate_target_dialect",
        new_callable=AsyncMock, return_value="redshift",
    ):
        decision = await route_query(bound, db, render_dialect="postgres")
    assert decision.route_type == "source"
    assert decision.target_dialect == "postgres"
    assert decision.pocket_skipped_reason == PocketSkipReason.REWRITE_UNSAFE
    assert _execute(decision.rewritten_query, TWO_ACCOUNTS) == [(85.0,)]


@pytest.mark.asyncio
async def test_redshift_decimal_division_pocket_average_uses_source_route():
    """Bug-13423: the post-division-guard AVG refusal skips the pocket."""
    bound = await _bound(
        "SELECT AVG(CAST(flow AS DECIMAL(18,2)) / "
        "CAST(closing AS DECIMAL(18,2))) FROM bank"
    )
    db = _FakeDB()
    await attach_fixture_deployed_shape(bound, db)
    with patch(
        "src.routing.aggregate_matcher.load_active_aggregates",
        new_callable=AsyncMock, return_value=[],
    ), patch(
        "src.routing.router.find_best_pocket", new_callable=AsyncMock,
        return_value=PocketMatchResult(pocket=_POCKET),
    ), patch(
        "src.routing.router._resolve_aggregate_target_dialect",
        new_callable=AsyncMock, return_value="redshift",
    ), patch(
        "src.routing.router.rewrite_for_source", new_callable=AsyncMock,
        return_value="SELECT 1",
    ) as source_rewrite:
        decision = await route_query(bound, db)
    assert decision.route_type == "source"
    assert decision.pocket_skipped_reason == PocketSkipReason.REWRITE_UNSAFE
    source_rewrite.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("projection", "expected", "output_names"),
    [
        (
            "closing AS defined_value",
            [("EU", 190)],
            ["region", "defined_value"],
        ),
        (
            "closing AS defined_value, SUM(closing) AS summed_value",
            [("EU", 190, 340)],
            ["region", "defined_value", "summed_value"],
        ),
        (
            "SUM(closing) AS summed_value, closing AS defined_value",
            [("EU", 340, 190)],
            ["region", "summed_value", "defined_value"],
        ),
        (
            "closing AS defined_value, "
            "COALESCE(SUM(closing), 0) AS wrapped_sum",
            [("EU", 190, 340)],
            ["region", "defined_value", "wrapped_sum"],
        ),
        (
            "flow AS defined_flow, SUM(flow) AS summed_flow",
            [("EU", 340, 340)],
            ["region", "defined_flow", "summed_flow"],
        ),
    ],
)
async def test_mixed_measure_occurrences_fall_back_to_source(
    projection, expected, output_names
):
    """MAIN-04 / Bug-10626: a rejected pocket candidate keeps each projected
    measure's own source aggregation and output alias."""
    raw = f"SELECT region, {projection} FROM bank GROUP BY region"
    bound = await _bound(raw)
    assert not bound.has_passthrough_expressions
    db = _FakeDB()
    await attach_fixture_deployed_shape(bound, db)
    bound.deployed_shape.dimensions = DIMENSIONS
    bound.deployed_shape.measures = MEASURES
    with patch(
        "src.routing.aggregate_matcher.load_active_aggregates",
        new_callable=AsyncMock,
        return_value=[],
    ), patch(
        "src.routing.router.find_best_pocket",
        new_callable=AsyncMock,
        return_value=PocketMatchResult(pocket=_POCKET),
    ):
        decision = await route_query(bound, db)
    assert decision.route_type == "source"
    assert decision.pocket_id is None
    assert decision.pocket_skipped_reason == PocketSkipReason.REWRITE_UNSAFE
    assert _execute(decision.rewritten_query, TWO_ACCOUNTS) == expected
    tree = sqlglot.parse_one(decision.rewritten_query, read="postgres")
    assert [item.alias_or_name for item in tree.expressions] == output_names


@pytest.mark.asyncio
async def test_only_bare_grouped_measure_aliases_use_the_grouped_source_path():
    """MAIN-04 / Bug-10626: measure aliases recognized by the parser's bare
    grouped-column inventory use the grouped source renderer; opaque expressions
    and dimension aliases keep the passthrough path."""
    aliased_bare = await _bound(
        "SELECT region, closing AS defined_value FROM bank GROUP BY region"
    )
    assert not aliased_bare.has_passthrough_expressions

    opaque_measure = await _bound(
        "SELECT region, COALESCE(closing, 0) AS displayed_value "
        "FROM bank GROUP BY region"
    )
    assert opaque_measure.has_passthrough_expressions

    bare_and_opaque = await _bound(
        "SELECT region, closing AS defined_value, "
        "COALESCE(closing, 0) AS displayed_value "
        "FROM bank GROUP BY region"
    )
    assert bare_and_opaque.has_passthrough_expressions

    aliased_dimension = await _bound(
        "SELECT region AS area, SUM(closing) AS summed_value "
        "FROM bank GROUP BY region"
    )
    assert aliased_dimension.has_passthrough_expressions


def test_distinct_unicode_measure_names_keep_separate_occurrence_identity():
    """MAIN-04 / Bug-10626: Unicode lowercase is the identity contract.

    ``Straße`` and ``Strasse`` are distinct semantic fields; casefolding would
    let the aggregate on one mask the bare occurrence of the other.
    """
    logical_query = types.SimpleNamespace(
        input_dialect="postgres",
        select_expressions=[
            types.SimpleNamespace(
                raw_text="Straße AS bare_value",
                inner_column="Straße",
                classification="passthrough",
                agg_function=None,
                composable=False,
            ),
            types.SimpleNamespace(
                raw_text="SUM(Strasse) AS total_value",
                inner_column="Strasse",
                classification="analytical",
                agg_function="sum",
                composable=False,
            ),
        ],
    )
    bound_query = types.SimpleNamespace(
        logical_query=logical_query,
        resolved_measures=[
            types.SimpleNamespace(
                name="Strasse", semi_additive_behavior="last_non_empty"
            ),
            types.SimpleNamespace(name="Straße", semi_additive_behavior=None),
        ],
    )

    assert bare_semi_additive_measure(bound_query) is None


@pytest.mark.asyncio
async def test_explicit_sum_is_served_by_the_pocket_and_agrees_with_source():
    """``SUM(closing)`` is a plain SUM of the column on both routes: 340."""
    raw = "SELECT region, SUM(closing) FROM bank GROUP BY region"
    bound = await _bound(raw)
    pocket_sql = rewrite_for_pocket(bound, _POCKET, "postgres")
    assert '"pk_bank"' in pocket_sql
    assert _run_on_pocket(pocket_sql) == [("EU", 340)]
    assert _execute(await _source_sql(raw), TWO_ACCOUNTS) == [("EU", 340)]


@pytest.mark.asyncio
async def test_scalar_wrapped_explicit_aggregate_remains_pocket_safe():
    """A scalar wrapper around an aggregate still represents an aggregated
    occurrence on both the pocket and source routes."""
    raw = (
        "SELECT region, COALESCE(SUM(flow), 0) AS wrapped_flow "
        "FROM bank GROUP BY region"
    )
    bound = await _bound(raw)
    pocket_sql = rewrite_for_pocket(bound, _POCKET, "postgres")
    assert '"pk_bank"' in pocket_sql
    expected = [("EU", 340)]
    assert _run_on_pocket(pocket_sql) == expected
    assert _execute(await _source_sql(raw), TWO_ACCOUNTS) == expected


@pytest.mark.asyncio
async def test_select_star_detail_read_is_still_served_by_the_pocket():
    """``SELECT *`` is a row-level read on every route; the binder lists every
    measure for it, but nothing is aggregated, so it is not refused."""
    bound = await _bound("SELECT * FROM bank WHERE region = 'EU'")
    pocket_sql = rewrite_for_pocket(bound, _POCKET, "postgres")
    assert '"pk_bank"' in pocket_sql
    assert len(_run_on_pocket(pocket_sql)) == len(TWO_ACCOUNTS)


@pytest.mark.asyncio
@pytest.mark.parametrize("grain", ["region", "account"])
async def test_pocket_rewrite_refuses_a_bare_additive_measure(grain):
    """Bug-10626: a bare additive measure is not aggregated by its definition
    on the pocket table either; the router serves the source route."""
    bound = await _bound(f"SELECT {grain}, flow FROM bank GROUP BY {grain}")
    with pytest.raises(PocketRewriteUnsupported, match="not aggregated"):
        rewrite_for_pocket(bound, _POCKET, "postgres")


async def _region_projection_bound(raw, *, renamed):
    """Real binding against a deployed same-ID dimension rename."""
    from src.parsing.sql_parser import parse_sql_to_ir
    from src.semantic import binder

    with _binder_patches():
        shape = binder.resolve_deployed_shape.return_value
        dimensions = [copy(dimension) for dimension in shape.dimensions]
        region = next(dimension for dimension in dimensions if dimension.name == "region")
        if renamed:
            region.name = region.display_name = "reporting_region"
        shape.dimensions = dimensions
        measures = [copy(measure) for measure in shape.measures]
        next(measure for measure in measures if measure.name == "flow").default_agg = "max"
        shape.measures = measures
        bound = await binder.bind_query_to_model(
            parse_sql_to_ir(raw, str(label_id("m1")), protocol="jdbc"),
            AsyncMock(), include_hidden=False,
        )
    db = _FakeDB()
    await attach_fixture_deployed_shape(bound, db)
    bound.deployed_shape.dimensions = dimensions
    bound.deployed_shape.measures = measures
    return bound, db


def _region_projection_pocket(region_column):
    from shared.semantic.artifact_manifest import MANIFEST_VERSION

    pocket = copy(_POCKET)
    pocket.active_refresh_run_id = "run-region-projection"
    pocket.row_manifest = {
        "manifest_version": MANIFEST_VERSION,
        "build_refresh_run_id": pocket.active_refresh_run_id,
        "columns": [
            {"ordinal": ordinal, "logical_name": name, "physical_column": name}
            for ordinal, name in enumerate(
                ["snap_date", "snap_month", "account", region_column,
                 "closing", "opening", "low", "high", "avg_bal", "flow"]
            )
        ],
    }
    return pocket


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "raw,expected",
    [
        (
            "SELECT reporting_region, MAX(flow) AS maximum FROM bank "
            "GROUP BY reporting_region ORDER BY reporting_region",
            [("EU", 120)],
        ),
        (
            "SELECT MAX(flow) AS maximum FROM bank WHERE reporting_region = 'EU'",
            [(120,)],
        ),
    ],
)
async def test_missing_materialised_dimension_uses_governed_source(raw, expected):
    """Bug-11048: a table-only rewrite cannot invent a renamed output column.

    Test escape: explicit aggregates were tested only with matching dimension
    names. Guard: real parse/bind, pocket refusal, router/source SQL and values
    for selected and filter-only same-ID renames. Tier: T3.
    """
    bound, db = await _region_projection_bound(raw, renamed=True)
    dimension = bound.resolved_dimensions_by_name["reporting_region"]
    assert (dimension.id, dimension.source_column_id) == (label_id("d-region"), label_id("c-region"))
    assert bound.deployed_shape.columns_by_id[str(label_id("c-region"))]["column_name"] == "region"
    pocket = _region_projection_pocket("region")
    with pytest.raises(PocketRewriteUnsupported):
        rewrite_for_pocket(bound, pocket, "postgres")
    with patch(
        "src.routing.aggregate_matcher.load_active_aggregates",
        new_callable=AsyncMock, return_value=[],
    ), patch(
        "src.routing.router.find_best_pocket", new_callable=AsyncMock,
        return_value=PocketMatchResult(pocket=pocket),
    ):
        decision = await route_query(bound, db)
    assert decision.route_type == "source"
    assert decision.pocket_id is None
    assert decision.pocket_skipped_reason == PocketSkipReason.REWRITE_UNSAFE
    assert _execute(decision.rewritten_query, TWO_ACCOUNTS) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("renamed", [False, True])
async def test_materialised_dimension_keeps_explicit_aggregate_pocket_values(renamed):
    region = "reporting_region" if renamed else "region"
    raw = (
        f"SELECT {region}, MAX(flow) AS maximum FROM bank "
        f"GROUP BY {region} ORDER BY {region}"
    )
    bound, _ = await _region_projection_bound(raw, renamed=renamed)
    sql = rewrite_for_pocket(bound, _region_projection_pocket(region), "postgres")
    conn = sqlite3.connect(":memory:")
    try:
        conn.execute(f'CREATE TABLE pk_bank ("{region}" TEXT, flow NUMERIC)')
        conn.executemany(
            "INSERT INTO pk_bank VALUES (?, ?)",
            [(r, value) for _, _, r, value in TWO_ACCOUNTS],
        )
        cursor = conn.execute(sql)
        assert [column[0] for column in cursor.description] == [region, "maximum"]
        assert cursor.fetchall() == [("EU", 120)]
    finally:
        conn.close()


@pytest.mark.asyncio
async def test_stored_star_projection_survives_semantic_dimension_rename():
    """A row-fidelity star does not request the renamed semantic identifier."""
    bound, _ = await _region_projection_bound("SELECT * FROM bank", renamed=True)
    pocket = _region_projection_pocket("region")
    pocket.row_manifest["source_binding"] = {"join_key_columns": ["private_check"]}
    sql = rewrite_for_pocket(bound, pocket, "postgres")
    assert _run_on_pocket(sql, with_probe=True) == _run_on_pocket("SELECT * FROM pk_bank")


async def _plain_shared_column_bound(function, *, qualifier="", alias="", relation="bank", field="flow_average", clause="", wrapped=False, expression=None, output_alias="value", measure_first=False):
    from src.parsing.sql_parser import parse_sql_to_ir
    from src.semantic import binder
    with _binder_patches():
        shape = binder.resolve_deployed_shape.return_value
        measures = [copy(m) for m in shape.measures]
        alternate = copy(next(m for m in measures if m.name == "flow"))
        alternate.id = label_id("m-flow-average")
        alternate.name = alternate.display_name = "flow_average"
        alternate.default_agg = "avg"
        measures.append(alternate)
        shape.measures = measures
        relation = f"{relation} AS {alias}" if alias else relation
        column = f"{qualifier}.{field}" if qualifier else field
        region = f"{qualifier}.region" if qualifier else "region"
        value = expression.format(field=column) if expression else f"{function}({column})"
        projection = f"{value} AS {output_alias}" if output_alias else value
        projections = f"{projection},{region}" if measure_first else f"{region},{projection}"
        raw = (f"SELECT {projections} FROM {relation} "
               f"WHERE {region} = 'EU' GROUP BY {region}")
        raw += clause
        if wrapped:
            raw = f"SELECT * FROM ({raw}) q"
        # A request session names its tenant, the JDBC database, which is the
        # catalogue a qualified model relation may name (Bug-13636).
        session = AsyncMock()
        session.info = {"tenant_id": "catalog"}
        bound = await binder.bind_query_to_model(
            parse_sql_to_ir(raw, str(label_id("m1")), protocol="jdbc"), session, include_hidden=False,
        )
    await attach_fixture_deployed_shape(bound, _FakeDB())
    bound.deployed_shape.measures = measures
    return bound


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["flow", "flow_average"])
@pytest.mark.parametrize("wrapped", [False, True])
@pytest.mark.parametrize("expression,clause,values,expected", [
    ("COUNT({field}) / COUNT(*)", "", [1, None], [("EU", 0.5)]),
    ("COUNT({field}) / (COUNT(*) / 2)", "", [1, None], [("EU", 1.0)]),
    ("COUNT({field}) / COUNT({field})", "", [None, None], [("EU", None)]),
    ("COUNT({field}) / COUNT(*)", " HAVING COUNT({field}) / COUNT(*) > 0.25",
     [1, None], [("EU", 0.5)]),
    ("COUNT({field}) / COUNT(*)", " ORDER BY COUNT({field}) / COUNT(*)",
     [1, None], [("EU", 0.5)]),
    ("COUNT({field}) / COUNT(*)", "", [], []),
])
async def test_pocket_and_source_share_numeric_division_in_every_scope(
    field, wrapped, expression, clause, values, expected,
):
    """Counts are integers even when the stored measure is numeric.

    Exercise the real parser, binder, storage-name mapping and both renderers.
    The independently specified fractional/empty answers catch truncation and
    zero-divisor differences, including a transparent wrapper and conditions.
    """
    from src.rewrite.source_sql import rewrite_for_source

    bound = await _plain_shared_column_bound(
        "COUNT", field=field, expression=expression,
        clause=clause.format(field=field), wrapped=wrapped,
    )
    pocket = _region_projection_pocket("region")
    pocket.row_manifest["columns"] = [column for column in pocket.row_manifest["columns"]
                                     if column["logical_name"] in {"region", "flow"}]
    pocket_sql = rewrite_for_pocket(bound, pocket, "postgres")
    source_sql = await rewrite_for_source(bound, _FakeDB())
    rows = [("2026-01-01", "account", "EU", value) for value in values]
    with sqlite3.connect(":memory:") as connection:
        connection.execute("CREATE TABLE pk_bank (region TEXT, flow NUMERIC)")
        connection.executemany("INSERT INTO pk_bank VALUES ('EU', ?)", [(v,) for v in values])
        assert connection.execute(pocket_sql).fetchall() == expected
    assert _execute(source_sql, rows) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("wrapped", [False, True])
@pytest.mark.parametrize("field", ["flow", "flow_average"])
@pytest.mark.parametrize("clause", [" HAVING {field} > 100", " ORDER BY {field}"])
async def test_grouped_pocket_conditions_use_model_aggregation_in_every_scope(wrapped, field, clause):
    """Bare grouped measures require source compilation, including wrappers."""
    bound = await _plain_shared_column_bound(
        "AVG", field=field, clause=clause.format(field=field), wrapped=wrapped,
    )
    pocket = _region_projection_pocket("region")
    with pytest.raises(PocketRewriteUnsupported, match="without an aggregate"):
        rewrite_for_pocket(bound, pocket, "postgres")
    with patch("src.routing.aggregate_matcher.load_active_aggregates", new=AsyncMock(return_value=[])), patch(
        "src.routing.router.find_best_pocket", new=AsyncMock(return_value=PocketMatchResult(pocket=pocket)),
    ):
        decision = await route_query(bound, _FakeDB())
    assert decision.route_type == "source"
    assert decision.pocket_skipped_reason == PocketSkipReason.REWRITE_UNSAFE
    expected = [] if "HAVING" in clause and field == "flow_average" else [("EU", 85)]
    assert _execute(decision.rewritten_query, TWO_ACCOUNTS) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("wrapped", [False, True])
@pytest.mark.parametrize("clause", [" HAVING AVG(flow_average) > 80", " ORDER BY value"])
async def test_explicit_grouped_pocket_conditions_and_output_aliases_remain_eligible(wrapped, clause):
    bound = await _plain_shared_column_bound("AVG", clause=clause, wrapped=wrapped)
    sql = rewrite_for_pocket(bound, _region_projection_pocket("region"), "postgres")
    assert _run_on_pocket(sql) == [("EU", 85)]


@pytest.mark.asyncio
@pytest.mark.parametrize("relation,alias,qualifier", [
    ("bank", "", "bank"), ("bank", "b", "b"),
    ("bank", '"Report Bank"', '"Report Bank"'),
    ("public.bank", "", "public.bank"),
    ('"public"."bank"', "", '"public"."bank"'),
    ("public.bank", "b", "b"),
    ("public.bank", "", "PUBLIC.BANK"),
    ("PUBLIC.BANK", "", "public.bank"),
    ("catalog.public.bank", "", "catalog.public.bank"),
])
@pytest.mark.parametrize("field", ["flow", "flow_average"])
async def test_qualified_shared_column_measure_keeps_its_relation_on_pocket(relation, alias, qualifier, field):
    """Bug-11916/11993: relation swaps keep every input qualifier valid."""
    from src.rewrite.source_sql import rewrite_for_source

    bound = await _plain_shared_column_bound(
        "SUM", qualifier=qualifier, alias=alias, relation=relation, field=field,
    )
    assert not any(f.mandatory for f in bound.resolved_filters)
    pocket = _region_projection_pocket("region")
    pocket.row_manifest["columns"] = [column for column in pocket.row_manifest["columns"]
                                     if column["logical_name"] in {"region", "flow"}]
    pocket_sql = rewrite_for_pocket(bound, pocket, "postgres")
    source_sql = await rewrite_for_source(bound, _FakeDB())
    assert _run_on_pocket(pocket_sql) == _execute(source_sql, TWO_ACCOUNTS) == [("EU", 340)]


@pytest.mark.asyncio
@pytest.mark.parametrize("function", ["SUM", "AVG", "MAX"])
async def test_bug11087_plain_declared_measure_uses_the_stored_column(function):
    bound = await _plain_shared_column_bound(function)
    pocket_sql = rewrite_for_pocket(bound, _region_projection_pocket("region"), "postgres")
    oracle = _run_on_pocket(
        f"SELECT region,{function}(flow) AS value FROM pk_bank WHERE region = 'EU' GROUP BY region"
    )
    assert _run_on_pocket(pocket_sql) == oracle


@pytest.mark.asyncio
async def test_bug11087_ambiguous_stored_column_identity_refuses():
    bound = await _plain_shared_column_bound("AVG")
    # A second model table's same-named column is not proof of the held identity.
    shape = bound.deployed_shape
    source_id = bound.resolved_measures[0].source_column_id
    physical = dict(shape.columns_by_id[str(source_id)])
    physical["id"] = str(label_id("c-foreign-flow"))
    physical["model_table_id"] = str(label_id("foreign-table"))
    physical["column_name"] = "flow"
    shape.columns_by_id[str(label_id("c-foreign-flow"))] = physical
    pocket = _region_projection_pocket("region")
    pocket.row_manifest["columns"] = [column for column in pocket.row_manifest["columns"]
        if column["logical_name"] in {"region", "flow"}]
    with pytest.raises(PocketRewriteUnsupported):
        rewrite_for_pocket(bound, pocket, "postgres")


@pytest.mark.asyncio
@pytest.mark.parametrize("field_name", ["flow", "flow_average"])
async def test_pocket_qualified_stored_identity_resolves_duplicate_physical_names(field_name):
    """Bug-13254, Bug-13280: a stored source id proves the selected column."""
    from src.api.field_surface import pocket_output_source_columns

    bound = await _plain_shared_column_bound("AVG", field=field_name)
    shape = bound.deployed_shape
    source_id = bound.resolved_measures[0].source_column_id
    physical = dict(shape.columns_by_id[str(source_id)])
    physical["id"] = str(label_id("c-foreign-flow"))
    physical["model_table_id"] = str(label_id("foreign-table"))
    physical["column_name"] = "flow"
    shape.columns_by_id[str(label_id("c-foreign-flow"))] = physical
    assert {item["source_column_id"] for item in pocket_output_source_columns(bound)
            if item["output_name"] == field_name} == {str(source_id)}
    pocket = _region_projection_pocket("region")
    pocket.row_manifest["columns"] = [column for column in pocket.row_manifest["columns"]
        if column["logical_name"] in {"region", "flow"}]
    next(column for column in pocket.row_manifest["columns"]
         if column["logical_name"] == "flow")["source_column_id"] = str(source_id)
    sql = rewrite_for_pocket(bound, pocket, "postgres")
    assert _run_on_pocket(sql) == [("EU", 85.0)]


@pytest.mark.asyncio
async def test_stamped_filter_only_column_keeps_pocket_route_and_source_values():
    """A WHERE-only dimension binds even though it is absent from SELECT."""
    from src.rewrite.source_sql import rewrite_for_source

    bound, db = await _region_projection_bound(
        "SELECT SUM(flow) AS total FROM bank WHERE region = 'EU'",
        renamed=False,
    )
    assert not bound.resolved_dimensions
    assert any(item.dimension_name == "region" for item in bound.resolved_filters)
    pocket = _region_projection_pocket("region")
    for column in pocket.row_manifest["columns"]:
        if column["logical_name"] == "region":
            column["source_column_id"] = str(
                bound.resolved_filter_dimensions_by_name["region"].source_column_id
            )
        elif column["logical_name"] == "flow":
            column["source_column_id"] = str(bound.resolved_measures[0].source_column_id)
    pocket_sql = rewrite_for_pocket(bound, pocket, "postgres")
    source_sql = await rewrite_for_source(bound, db)
    assert _run_on_pocket(pocket_sql) == _execute(source_sql, TWO_ACCOUNTS)
    region_column = next(
        column for column in pocket.row_manifest["columns"]
        if column["logical_name"] == "region"
    )
    region_column["source_column_id"] = str(bound.resolved_measures[0].source_column_id)
    with pytest.raises(PocketRewriteUnsupported, match="source-column identity"):
        rewrite_for_pocket(bound, pocket, "postgres")


@pytest.mark.asyncio
@pytest.mark.parametrize("collision", [None, "flow", "account"])
async def test_direct_pocket_names_preserve_restricted_persona_answer(collision):
    """Bug-12350: same names cannot substitute another column's values/filter.

    Test escape: ambiguity was covered only for alternate-name remapping.
    Guard: real binder/router/source/pocket SQL and executed restricted totals.
    Tier: T3.
    """
    from src.ir.logical_query import LogicalFilter

    bound, db = await _region_projection_bound(
        "SELECT region,SUM(flow) AS total FROM bank GROUP BY region", renamed=False,
    )
    # This is the mandatory filter supplied by the persona namespace owner.
    bound.resolved_filters.append(LogicalFilter("account", "eq", "A", mandatory=True))
    if collision:
        bound.deployed_shape.columns_by_id[str(label_id("foreign-column"))] = {
            "id": str(label_id("foreign-column")), "model_table_id": str(label_id("another-table")),
            "column_name": collision, "data_type": "numeric" if collision == "flow" else "text",
        }
    pocket = _region_projection_pocket("region")
    pocket.row_manifest["columns"] = [column for column in pocket.row_manifest["columns"]
                                     if column["logical_name"] in {"region", "flow", "account"}]
    with patch("src.routing.aggregate_matcher.load_active_aggregates", new=AsyncMock(return_value=[])), patch(
        "src.routing.router.find_best_pocket", new=AsyncMock(return_value=PocketMatchResult(pocket=None)),
    ):
        source = await route_query(bound, db)
    with patch("src.routing.aggregate_matcher.load_active_aggregates", new=AsyncMock(return_value=[])), patch(
        "src.routing.router.find_best_pocket", new=AsyncMock(return_value=PocketMatchResult(pocket=pocket)),
    ):
        accelerated = await route_query(bound, db)
    assert source.route_type == "source"
    assert accelerated.route_type == ("source" if collision else "pocket")
    with sqlite3.connect(":memory:") as connection:
        connection.execute("CREATE TABLE bal_fact (snap_date TEXT, snap_month TEXT, "
                           "account TEXT, region TEXT, bal NUMERIC)")
        connection.executemany("INSERT INTO bal_fact VALUES (?,?,?,?,?)",
                               [(d, d[:7], a, r, v) for d, a, r, v in TWO_ACCOUNTS])
        flow = "bal * 10" if collision == "flow" else "bal"
        account = "CASE account WHEN 'A' THEN 'B' ELSE 'A' END" if collision == "account" else "account"
        connection.execute(f"CREATE TABLE pk_bank AS SELECT region,{flow} AS flow,"
                           f"{account} AS account FROM bal_fact")
        expected = [("EU", 220)]
        assert connection.execute(source.rewritten_query).fetchall() == expected
        assert connection.execute(accelerated.rewritten_query).fetchall() == expected
        if collision:
            # The old direct-name acceptance reads 2200 or the other account's
            # 120: these deliberately different values make the proof useful.
            assert connection.execute("SELECT region,SUM(flow) FROM pk_bank "
                                      "WHERE account='A' GROUP BY region").fetchall() != expected


def test_direct_pocket_name_without_source_identity_refuses():
    from src.rewrite.pocket import _column_proof_failure

    bound = types.SimpleNamespace(deployed_shape=None, resolved_dimensions=[], resolved_measures=[])
    assert _column_proof_failure(sqlglot.parse_one("SELECT SUM(flow) FROM bank"), _POCKET, bound)


def test_ambiguous_held_name_cannot_bypass_identity_proof_as_a_group_alias():
    """Bug-12350: a held input name must be proven before alias exceptions."""
    from src.rewrite.pocket import _column_proof_failure

    shape = types.SimpleNamespace(
        columns_by_id={"one": {"column_name": "account"}, "two": {"column_name": "flow"}},
        dimensions=[types.SimpleNamespace(name="flow", source_column_id="one")], measures=[],
    )
    bound = types.SimpleNamespace(
        deployed_shape=shape, resolved_dimensions=shape.dimensions, resolved_measures=[],
    )
    assert _column_proof_failure(
        sqlglot.parse_one("SELECT account AS flow FROM bank GROUP BY flow"), _POCKET, bound,
    ) is not None


@pytest.mark.asyncio
@pytest.mark.parametrize("caller_filter", ["", " WHERE account = 'B'"])
async def test_mandatory_persona_filter_scopes_pocket_input_rows(caller_filter):
    """Bug-11370: a bound default filter governs rows before aggregation."""
    from src.ir.logical_query import LogicalFilter

    bound = await _bound(
        "SELECT region,SUM(flow) AS total FROM bank" + caller_filter + " GROUP BY region"
    )
    bound.resolved_filters.append(LogicalFilter("account", "eq", "A", mandatory=True))
    pocket_sql = rewrite_for_pocket(bound, _POCKET, "postgres")
    oracle_filter = "account = 'A'" + (" AND account = 'B'" if caller_filter else "")
    assert _run_on_pocket(pocket_sql) == _run_on_pocket(
        "SELECT region,SUM(flow) AS total FROM pk_bank WHERE " + oracle_filter + " GROUP BY region"
    )


@pytest.mark.asyncio
async def test_row_security_intersects_the_mandatory_pocket_input_filter():
    from src.ir.logical_query import LogicalFilter
    from src.routing.router import _inject_security_where
    from shared.security.predicate_compiler import CompiledPredicate

    bound = await _bound("SELECT region,SUM(flow) AS total FROM bank GROUP BY region")
    bound.resolved_filters.append(LogicalFilter("account", "eq", "A", mandatory=True))
    sql = rewrite_for_pocket(bound, _POCKET, "postgres")
    secured = _inject_security_where(sql, CompiledPredicate(
        sql_expression='"account" = \'B\'', active_rule_ids=("account-b",),
    ))
    assert _run_on_pocket(secured) == []


@pytest.mark.asyncio
async def test_mandatory_persona_timestamp_filter_on_bigquery_pocket_uses_target_timestamp_semantics():
    """Bug-11422: mandatory timestamp persona filters on a BigQuery-backed pocket
    must pass the target connector and honour the pocket's materialised target
    column type so BigQuery TIMESTAMP comparisons emit TIMESTAMP, not DATETIME."""
    from src.ir.logical_query import LogicalFilter

    bound = await _bound("SELECT region, SUM(flow) AS total FROM bank GROUP BY region")
    bound.dim_type_by_name["snap_date"] = "timestamp"
    bound.resolved_filters.append(
        LogicalFilter("snap_date", "gte", "2026-01-01 00:00:00", mandatory=True)
    )
    bq_sql = rewrite_for_pocket(bound, _POCKET, "bigquery")
    assert "CAST('2026-01-01 00:00:00' AS TIMESTAMP)" in bq_sql
    assert "DATETIME" not in bq_sql

    # Where materialisation changed the target column type recorded in row_manifest,
    # the pocket's actual output_type governs literal rendering.
    bound_changed = await _bound("SELECT region, SUM(flow) AS total FROM bank GROUP BY region")
    bound_changed.dim_type_by_name["snap_date"] = "datetime"
    bound_changed.resolved_filters.append(
        LogicalFilter("snap_date", "gte", "2026-01-01 00:00:00", mandatory=True)
    )
    pocket_with_target_type = copy(_POCKET)
    pocket_with_target_type.row_manifest = {
        **dict(_POCKET.row_manifest),
        "columns": [
            {**col, "output_type": "timestamp"} if col.get("logical_name") == "snap_date" else dict(col)
            for col in _POCKET.row_manifest["columns"]
        ],
    }
    changed_sql = rewrite_for_pocket(bound_changed, pocket_with_target_type, "bigquery")
    assert "CAST('2026-01-01 00:00:00' AS TIMESTAMP)" in changed_sql
    assert "DATETIME" not in changed_sql


@pytest.mark.asyncio
@pytest.mark.integration
@pytest.mark.parametrize("expression,labels,expected", [
    ("SUM({field})", ["sum"], (30,)),
    ("AVG({field})", ["avg"], (15,)),
    ("MIN({field})", ["min"], (10,)),
    ("MAX({field})", ["max"], (20,)),
    ("COUNT({field})", ["count"], (2,)),
    ("SUM({field}), AVG({field})", ["sum", "avg"], (30, 15)),
    ("SUM({field}), SUM({field})", ["sum", "sum"], (30, 30)),
    ("SUM({field}), AVG(FLOW)", ["sum", "avg"], (30, 15)),
    ("AVG(FLOW), SUM({field})", ["avg", "sum"], (15, 30)),
    ("ROUND(AVG({field}) / 7, 2)", ["round"], (Decimal("2.14"),)),
    ("CAST(AVG({field}) AS NUMERIC(12, 1))", ["avg"], (15,)),
    ("ABS(SUM({field})), ROUND(AVG(FLOW) / 7, 2)", ["abs", "round"], (30, Decimal("2.14"))),
])
@pytest.mark.parametrize("output_alias", [None, '"Reported value"'])
@pytest.mark.parametrize("field", ["flow_average", "FLOW_AVERAGE", "FLOW", "FlOw"])
@pytest.mark.parametrize("measure_first", [False, True])
async def test_f1_remapped_aggregate_source_pocket_postgres_schema_parity(expression, labels, expected, output_alias, field, measure_first):
    """F1/F2/F3: real binding/rendering agrees with independent PostgreSQL SQL."""
    import os
    import asyncpg
    from shared.db.models import ModelTable
    from src.rewrite.source_sql import rewrite_for_source

    db_url = os.environ.get("TESSALLITE_VERSIONING_DB_URL")
    if not db_url:
        pytest.skip("requires the disposable PostgreSQL supplied by the query-router job")

    class TempDB(_FakeDB):
        async def execute(self, stmt):
            result = await super().execute(stmt)
            if stmt.column_descriptions[0]["entity"] is ModelTable:
                for table in result._rows:
                    table.physical_name = "pg_temp.bal_fact"
            return result

    bound = await _plain_shared_column_bound(
        "SUM", expression=expression, output_alias=output_alias, field=field,
        measure_first=measure_first,
    )
    db = TempDB()
    await attach_fixture_deployed_shape(bound, db)
    pocket = _region_projection_pocket("region")
    pocket.row_manifest["columns"] = [column for column in pocket.row_manifest["columns"]
                                     if column["logical_name"] in {"region", "flow"}]
    try:
        pocket_sql = rewrite_for_pocket(bound, pocket, "postgres")
    except PocketRewriteUnsupported:
        # The existing pocket owner declines unaliased remapped wrappers;
        # the source must preserve them when it serves that fallback.
        assert any(wrapper in expression for wrapper in ("ABS", "ROUND", "CAST"))
        pocket_sql = None
    source_sql = await rewrite_for_source(bound, db)
    connection = await asyncpg.connect(db_url.replace("postgresql+asyncpg://", "postgresql://"))
    try:
        await connection.execute("CREATE TEMP TABLE bal_fact (region TEXT, bal NUMERIC)")
        await connection.execute("CREATE TEMP TABLE pk_bank (region TEXT, flow NUMERIC)")
        await connection.execute("INSERT INTO bal_fact VALUES ('EU', 10), ('EU', 20), ('EU', NULL)")
        await connection.execute("INSERT INTO pk_bank SELECT region, bal FROM bal_fact")
        observed = []
        oracle_value = expression.format(field="bal").replace("FLOW", "bal")
        if output_alias:
            oracle_value += f" AS {output_alias}"
        oracle_projection = f"{oracle_value}, region" if measure_first else f"region, {oracle_value}"
        oracle_sql = f"SELECT {oracle_projection} FROM bal_fact WHERE region = 'EU' GROUP BY region"
        for sql in [oracle_sql, source_sql, *([pocket_sql] if pocket_sql else [])]:
            statement = await connection.prepare(sql)
            observed.append(([attr.name for attr in statement.get_attributes()],
                             [tuple(row) for row in await statement.fetch()]))
        output_names = labels[:-1] + ["Reported value"] if output_alias else labels
        names = [*output_names, "region"] if measure_first else ["region", *output_names]
        values = (*expected, "EU") if measure_first else ("EU", *expected)
        assert observed[0] == (names, [values])
        assert all(result == observed[0] for result in observed[1:]), observed
    finally:
        await connection.close()
def test_empty_structured_select_list_treats_the_measure_as_bare():
    """MAIN-04 / Bug-10626: a logical query with no SQL SELECT items
    (headless, Excel plugin) names each resolved measure bare, so a
    semi-additive measure is refused by the pocket and aggregate routes.
    Restored by the group 28 review (B-1) when its DAX-override half was removed."""
    bound_query = types.SimpleNamespace(
        logical_query=types.SimpleNamespace(select_expressions=[]),
        resolved_measures=[
            types.SimpleNamespace(name="Amount", semi_additive_behavior="last_non_empty")
        ],
    )
    assert bare_semi_additive_measure(bound_query) == "Amount"
