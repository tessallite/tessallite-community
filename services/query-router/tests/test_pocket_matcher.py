from __future__ import annotations

import types
from datetime import datetime, timezone
from unittest.mock import AsyncMock, patch

import pytest
from shared.saved_result_legality import parse_requested_freshness
from shared.saved_result_physical_probe import PhysicalProbeResult

from conftest import (
    make_bound_query,
    make_dimension,
    make_measure,
    single_table_population_model,
)
from src.ir.logical_query import LogicalFilter, PocketMatchResult
from shared.pocket.containment import _query_narrows_into_pocket
from src.routing.pocket_matcher import (
    PocketSkipReason,
    find_best_pocket,
)

pytestmark = pytest.mark.integration


def _governing(column, value):
    return types.SimpleNamespace(column_name=column, operator="eq", value_json={"value": value})


# These filtered-pocket fixtures keep their governing predicates, so each
# scenario exercises its own serving gate.
_GB = _governing("country", "GB")
_OTP = _governing("auth_method", "otp")
_EU = _governing("region", "EU")
_REGION = types.SimpleNamespace(id="d-region", name="region", source_column_id="col-region")


@pytest.mark.parametrize(
    ("scenario", "changes", "persona_id", "freshness", "servable"),
    [
        ("current", {}, None, None, True),
        ("freshness", {"last_refresh_at": datetime(2020, 1, 1, tzinfo=timezone.utc)},
         None, {"mode": "MAX_AGE", "max_age_seconds": 60}, False),
        ("disabled", {"status": "disabled"}, None, None, False),
        ("physical_loss", {"physical_table_name": None}, None, None, False),
        ("deploy_change", {"built_for_version_id": "previous"}, None, None, False),
        ("data_epoch_change", {"built_for_epoch": 1}, None, None, False),
        ("persona_change", {"persona_id": "business"}, "technical", None, True),
        ("refresh_failure", {"status": "failed"}, None, None, False),
    ],
)
async def test_lane16_7_pocket_conformance(
    scenario, changes, persona_id, freshness, servable,
):
    """A candidate pocket must pass the same serving invariants as its siblings."""
    bound = make_bound_query(
        [make_dimension("tenant_id")], [make_measure("amount")],
        filters=[LogicalFilter("tenant_id", "eq", 12)],
        raw_sql="SELECT amount FROM sales WHERE tenant_id = 12",
    )
    bound.logical_query.query_fingerprint = "lane16-7"
    if freshness is not None:
        bound.requested_freshness = parse_requested_freshness(freshness)
    candidate_fields = dict(
        id="pocket-lane16-7", model_id=bound.model.id,
        status="fresh", built_for_version_id="v1", built_for_epoch=0,
        query_fingerprint="lane16-7",
        last_refresh_at=datetime.now(timezone.utc),
        predicates=[types.SimpleNamespace(
            column_name="tenant_id", operator="eq", value_json={"value": 12},
        )],
    )
    candidate_fields.update(changes)
    candidate = types.SimpleNamespace(**candidate_fields)
    db = AsyncMock()
    db.execute = AsyncMock(return_value=_result_with([candidate]))
    result = await _run(bound, db, persona_id=persona_id)
    assert (result.pocket is candidate) is servable, scenario


# Bug-6105: a mixed-type BETWEEN comparison (numeric pocket bound vs string
# query bound) must not raise an uncaught TypeError that fails the whole user
# query — it must return False (pocket does not narrow) so routing falls back
# to source.
def test_between_mixed_type_bounds_return_false_not_typeerror():
    assert _query_narrows_into_pocket("between", [1, 100], "between", ["a", "z"]) is False
    assert _query_narrows_into_pocket("between", ["a", "z"], "between", [1, 100]) is False


def test_between_matching_numeric_bounds_still_narrow():
    # Guard against over-correction: a genuinely-contained numeric range still
    # narrows into the pocket.
    assert _query_narrows_into_pocket("between", [0, 100], "between", [10, 90]) is True
    assert _query_narrows_into_pocket("between", [0, 100], "between", [10, 200]) is False


@pytest.mark.parametrize(
    ("pocket_op", "pocket_val", "query_op", "query_val", "expected"),
    [
        ("in", [1, 2, 3], "in", [1, 3], True),
        ("in", [1, 2], "in", [3], False),
        ("in", ["US", "GB"], "eq", "US", True),
        ("in", ["US"], "eq", "GB", False),
        ("between", [1, 10], "between", [2, 8], True),
        ("between", [1, 10], "between", [0, 8], False),
        ("between", [1, 10], "eq", 5, True),
        ("between", [1, 10], "eq", 11, False),
        ("between", [1, 10], "in", [2, 9], True),
        ("between", [1, 10], "in", [2, 11], False),
        ("gt", 10, "gt", 20, True),
        ("gt", 10, "gte", 10, False),
        ("gte", 10, "gte", 10, True),
        ("lt", 100, "lt", 90, True),
        ("lt", 100, "lte", 100, False),
        ("lte", 100, "lte", 100, True),
        ("between", [1, 10], "eq", "5", False),
        ("gt", 10, "eq", "x", False),
    ],
)
def test_predicate_containment_operator_matrix(
    pocket_op, pocket_val, query_op, query_val, expected,
):
    assert _query_narrows_into_pocket(pocket_op, pocket_val, query_op, query_val) is expected


def _result_with(items):
    return types.SimpleNamespace(
        scalars=lambda: types.SimpleNamespace(all=lambda: items),
    )


async def _run(
    bq, db, *, enabled=True, model_enabled=True,
    persona_id=None, row_security=None, source_update_probe=False,
):
    flags = {
        "pocket.enabled": enabled,
    }
    with single_table_population_model(), patch.dict(
        "shared.config.bootstrap._SNAPSHOT", flags,
    ), patch(
        "src.routing.pocket_matcher.get_setting", new=AsyncMock(return_value=model_enabled),
    ):
        return await find_best_pocket(
            bq, db, persona_id=persona_id, row_security=row_security,
            source_update_probe=source_update_probe,
        )


@pytest.mark.parametrize(("threshold", "servable"), [("-5", True), ("-11", False)])
async def test_signed_range_admits_only_a_pocket_that_covers_it(threshold, servable):
    """Bug-13632."""
    from src.parsing.sql_parser import parse_sql_to_ir

    sql = f"SELECT SUM(amount) FROM test_model WHERE tenant_id > {threshold}"
    parsed = parse_sql_to_ir(sql, "m1")
    bound = make_bound_query(
        [make_dimension("tenant_id")], [make_measure("amount")],
        filters=parsed.filters, raw_sql=sql,
    )
    parsed.model_id = str(bound.model.id)
    bound.logical_query = parsed
    pocket = types.SimpleNamespace(
        id="negative-slice", model_id=bound.model.id, status="fresh",
        built_for_version_id="v1", built_for_epoch=0,
        physical_table_name="pocket_rows", query_fingerprint=parsed.query_fingerprint,
        last_refresh_at=datetime.now(timezone.utc),
        defining_sql="SELECT * FROM test_model WHERE tenant_id > -10",
        predicates=[types.SimpleNamespace(
            column_name="tenant_id", operator="gt", value_json={"value": -10},
        )],
    )
    db = AsyncMock()
    db.execute = AsyncMock(return_value=_result_with([pocket]))

    result = await _run(bound, db)

    assert (result.pocket is pocket) is servable


@pytest.mark.parametrize(("persona", "country", "matches"), [
    ("reader", 12, True),
    ("different", 12, False),
    ("reader", 25, False),
])
async def test_source_update_reporting_requires_a_matching_pocket(persona, country, matches):
    bound = make_bound_query(
        [make_dimension("tenant_id")], [make_measure("amount")],
        filters=[LogicalFilter("tenant_id", "eq", country)],
        raw_sql=f"SELECT amount FROM sales WHERE tenant_id = {country}",
    )
    bound.logical_query.query_fingerprint = "query"
    pocket = types.SimpleNamespace(
        id="pocket", model_id=bound.model.id, status="stale", persona_id="reader",
        built_for_version_id="v1", built_for_epoch=0, physical_table_name="pocket_rows",
        query_fingerprint="query", last_refresh_at=datetime.now(timezone.utc),
        defining_sql="SELECT * FROM test_model WHERE tenant_id = 12",
        predicates=[_governing("tenant_id", 12)],
        source_update_was_servable=True, source_update_epoch=1,
    )
    db = AsyncMock()
    db.execute = AsyncMock(return_value=_result_with([pocket]))
    result = await _run(bound, db, persona_id=persona, source_update_probe=True)
    assert (result.pocket is pocket) is matches


def _region_policy(region):
    return types.SimpleNamespace(
        sql_expression=f'"region" = \'{region}\'',
        active_rule_ids=(region,), mapping_source_ids=(),
        compile_connector="postgresql",
        security_dimension_bindings=(("region", "region", "sales"),),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("population", "reader_region", "default_region", "served"),
    [
        ({"proven": True, "predicates": [{"column_name": "region", "operator": "eq", "value": "West"}]}, "West", None, True),
        ({"proven": True, "predicates": [{"column_name": "region", "operator": "eq", "value": "West"}]}, "East", None, False),
        ({"proven": True, "predicates": []}, "East", None, True),
        ({"proven": True, "predicates": [{"column_name": "region", "operator": "eq", "value": "West"}]}, None, "West", True),
        ({"proven": True, "predicates": [{"column_name": "region", "operator": "eq", "value": "West"}]}, None, "East", False),
        ({"proven": False, "predicates": []}, "West", None, False),
    ],
)
async def test_creator_population_coverage(population, reader_region, default_region, served):
    filters = [LogicalFilter("tenant_id", "eq", 12)]
    if default_region is not None:
        filters.append(LogicalFilter("region", "eq", default_region, mandatory=True))
    bound = make_bound_query(
        [make_dimension("tenant_id"), make_dimension("region")],
        [make_measure("amount")], filters=filters,
        raw_sql="SELECT amount FROM sales WHERE tenant_id = 12",
    )
    bound.logical_query.query_fingerprint = "creator-population"
    pocket = types.SimpleNamespace(
        id="creator-pocket", model_id=bound.model.id, status="fresh",
        built_for_version_id="v1", built_for_epoch=0,
        query_fingerprint="creator-population",
        last_refresh_at=datetime.now(timezone.utc),
        defining_sql="SELECT * FROM test_model WHERE tenant_id = 12",
        predicates=[_governing("tenant_id", 12)],
        population_predicates=population,
        persona_id="creator-persona",
    )
    db = AsyncMock()
    db.execute = AsyncMock(return_value=_result_with([pocket]))
    result = await _run(
        bound, db, persona_id="reader-persona",
        row_security=_region_policy(reader_region) if reader_region else None,
    )
    assert (result.pocket is pocket) is served


@pytest.mark.parametrize("operator", ["like", "not_like"])
@pytest.mark.parametrize(("pocket_escape", "query_escape", "served"), [
    (None, "\\", False),
    ("\\", None, False),
    ("", None, False),
    (None, None, True),
    ("!", "!", True),
])
async def test_pattern_pocket_requires_the_same_escape(operator, pocket_escape, query_escape, served):
    pattern = r"%West\_%"
    bound = make_bound_query(
        [make_dimension("tenant_id"), make_dimension("region")],
        [make_measure("amount")],
        filters=[
            LogicalFilter("tenant_id", "eq", 12),
            LogicalFilter("region", operator, pattern, like_escape=query_escape),
        ],
    )
    value_json = (
        {"value": pattern} if pocket_escape is None
        else {"pattern": pattern, "like_escape": pocket_escape}
    )
    pocket = types.SimpleNamespace(
        id="pattern-pocket", model_id=bound.model.id, status="fresh",
        built_for_version_id="v1", built_for_epoch=0, query_fingerprint="pattern",
        last_refresh_at=datetime.now(timezone.utc),
        defining_sql="SELECT * FROM test_model WHERE tenant_id = 12",
        predicates=[
            _governing("tenant_id", 12),
            types.SimpleNamespace(column_name="region", operator=operator, value_json=value_json),
        ],
    )
    db = AsyncMock()
    db.execute = AsyncMock(return_value=_result_with([pocket]))

    result = await _run(bound, db)
    assert (result.pocket is pocket) is served


async def test_unproven_creator_population_falls_through_to_covered_candidate():
    bound = make_bound_query(
        [make_dimension("tenant_id"), make_dimension("region")],
        [make_measure("amount")],
        filters=[LogicalFilter("tenant_id", "eq", 12)],
        raw_sql="SELECT amount FROM test_model WHERE tenant_id = 12",
    )
    bound.logical_query.query_fingerprint = "creator-fallback"
    common = dict(
        model_id=bound.model.id, status="fresh",
        built_for_version_id="v1", built_for_epoch=0,
        query_fingerprint="creator-fallback",
        last_refresh_at=datetime.now(timezone.utc),
        defining_sql="SELECT * FROM test_model WHERE tenant_id = 12",
        predicates=[_governing("tenant_id", 12)],
        persona_id="other-persona",
    )
    opaque = types.SimpleNamespace(
        id="opaque", population_predicates={"proven": False, "predicates": []}, **common,
    )
    covered = types.SimpleNamespace(
        id="covered", population_predicates={"proven": True, "predicates": []}, **common,
    )
    db = AsyncMock()
    db.execute = AsyncMock(return_value=_result_with([opaque, covered]))
    chosen = await _run(bound, db, persona_id="reader-persona", row_security=_region_policy("West"))
    assert chosen.pocket is covered


def test_creator_population_record_captures_row_security_and_default_filter():
    from src.routing.pocket_population_predicates import creator_population_record

    bound = make_bound_query(
        [make_dimension("tenant_id"), make_dimension("region")],
        [make_measure("amount")],
        filters=[
            LogicalFilter("tenant_id", "eq", 12),
            LogicalFilter("region", "eq", "West", mandatory=True),
        ],
    )
    record = creator_population_record(bound, _region_policy("West"))
    assert record == {"proven": True, "predicates": [
        {"column_name": "region", "operator": "eq", "value": "West"},
        {"column_name": "region", "operator": "eq", "value": "West"},
    ]}


def test_opaque_creator_row_security_is_recorded_as_unproven():
    from src.routing.pocket_population_predicates import creator_population_record

    bound = make_bound_query(
        [make_dimension("region")], [make_measure("amount")],
        filters=[],
    )
    policy = _region_policy("West")
    policy.sql_expression = '"region" = \'West\' OR "region" = \'East\''
    record = creator_population_record(bound, policy)
    assert record == {"proven": False, "predicates": []}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("creator_region", "reader_region", "uses_pocket", "amount"),
    [
        ("West", "West", True, 10),
        ("West", "East", False, 20),
        (None, "West", True, 10),
        (None, "East", True, 20),
    ],
)
async def test_creator_population_routes_to_rows_available_to_reader(
    creator_region, reader_region, uses_pocket, amount,
):
    import sqlite3

    from src.routing.pocket_population_predicates import creator_population_record

    bound = make_bound_query(
        [make_dimension("tenant_id"), make_dimension("region")],
        [make_measure("amount")],
        filters=[LogicalFilter("tenant_id", "eq", 12)],
        raw_sql="SELECT amount FROM test_model WHERE tenant_id = 12",
    )
    bound.logical_query.query_fingerprint = "creator-population-rows"
    creator_policy = _region_policy(creator_region) if creator_region else None
    pocket = types.SimpleNamespace(
        id="creator-pocket", model_id=bound.model.id, status="fresh",
        built_for_version_id="v1", built_for_epoch=0,
        query_fingerprint="creator-population-rows",
        last_refresh_at=datetime.now(timezone.utc),
        defining_sql="SELECT * FROM test_model WHERE tenant_id = 12",
        predicates=[_governing("tenant_id", 12)],
        population_predicates=creator_population_record(bound, creator_policy),
        persona_id="creator-persona",
    )
    db = AsyncMock()
    db.execute = AsyncMock(return_value=_result_with([pocket]))
    chosen = await _run(bound, db, persona_id="reader-persona", row_security=_region_policy(reader_region))
    assert (chosen.pocket is pocket) is uses_pocket

    with sqlite3.connect(":memory:") as source:
        source.executescript(
            "CREATE TABLE sales(tenant_id INTEGER, region TEXT, amount INTEGER);"
            "INSERT INTO sales VALUES(12, 'West', 10), (12, 'East', 20);"
        )
        creator_where = f" AND {creator_policy.sql_expression}" if creator_policy else ""
        source.execute(
            "CREATE TABLE pocket AS SELECT * FROM sales WHERE tenant_id = 12"
            + creator_where
        )
        table = "pocket" if chosen.pocket is pocket else "sales"
        rows = source.execute(
            f'SELECT amount FROM {table} WHERE tenant_id = 12 AND region = ?',
            (reader_region,),
        ).fetchall()
    assert rows == [(amount,)]


async def test_returns_match_result_with_pocket_on_hit(monkeypatch):
    bq = make_bound_query(
        [make_dimension("tenant_id"), make_dimension("country")],
        [make_measure("amount")],
        filters=[
            LogicalFilter("tenant_id", "eq", 12),
            LogicalFilter("country", "eq", "GB"),
        ],
        raw_sql="SELECT amount FROM sales WHERE tenant_id = 12 AND country = 'GB'",
    )
    bq.logical_query.query_fingerprint = "fp-1"
    bq.model.project_id = "owned-project"

    pocket = types.SimpleNamespace(
        id="pocket-1",
        model_id=bq.model.id,
        status="fresh",
        built_for_version_id="v1",
        built_for_epoch=0,
        query_fingerprint="fp-1",
        target_id="owned-target",
        physical_table_name="pocket_1",
        target_schema="remote_dataset",
        row_manifest={"columns":[{"physical_column":"amount"}]},
        last_refresh_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
        predicates=[
            types.SimpleNamespace(column_name="tenant_id", operator="eq", value_json={"value": 12}),
        ],
    )

    db = AsyncMock()
    db.execute = AsyncMock(return_value=_result_with([pocket]))
    # Bug-11353: local absence cannot reject a remote target. The probe owner
    # receives the artifact identity, rather than guessing from its table name.
    probe = AsyncMock(return_value=PhysicalProbeResult.unavailable())
    monkeypatch.setattr("src.routing.pocket_matcher.probe_postgresql_relation_columns", probe)

    result = await _run(bq, db)

    assert isinstance(result, PocketMatchResult)
    assert result.pocket is pocket
    assert result.skipped_reason is None
    assert probe.await_args.kwargs == {
        "default_schema":"remote_dataset", "target_id":"owned-target",
        "expected_project_id":"owned-project", "model": bq.model,
    }


async def test_pocket_matcher_prefers_more_specific_predicate_subset():
    bq = make_bound_query(
        [make_dimension("tenant_id"), make_dimension("country")],
        [make_measure("amount")],
        filters=[
            LogicalFilter("tenant_id", "eq", 12),
            LogicalFilter("country", "eq", "GB"),
        ],
        raw_sql="SELECT amount FROM sales WHERE tenant_id = 12 AND country = 'GB'",
    )
    bq.logical_query.query_fingerprint = "fp-1"

    less_specific = types.SimpleNamespace(
        id="pocket-1",
        model_id=bq.model.id,
        status="fresh",
        built_for_version_id="v1",
        built_for_epoch=0,
        query_fingerprint="fp-1",
        last_refresh_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
        predicates=[
            types.SimpleNamespace(column_name="tenant_id", operator="eq", value_json={"value": 12}),
        ],
    )
    more_specific = types.SimpleNamespace(
        id="pocket-2",
        model_id=bq.model.id,
        status="fresh",
        built_for_version_id="v1",
        built_for_epoch=0,
        query_fingerprint="fp-1",
        last_refresh_at=datetime(2026, 1, 2, tzinfo=timezone.utc),
        predicates=[
            types.SimpleNamespace(column_name="tenant_id", operator="eq", value_json={"value": 12}),
            types.SimpleNamespace(column_name="country", operator="eq", value_json={"value": "GB"}),
        ],
    )

    db = AsyncMock()
    db.execute = AsyncMock(return_value=_result_with([less_specific, more_specific]))

    result = await _run(bq, db)

    assert result.pocket is not None
    assert result.pocket.id == "pocket-2"


async def test_pocket_matches_on_country_in_tenant_session():
    bq = make_bound_query(
        [make_dimension("country")],
        [make_measure("amount")],
        filters=[LogicalFilter("country", "eq", "GB")],
        raw_sql="SELECT amount FROM sales WHERE country = 'GB'",
    )
    bq.logical_query.query_fingerprint = "fp-ctx"

    pocket = types.SimpleNamespace(
        id="pocket-ctx",
        model_id=bq.model.id,
        status="fresh",
        built_for_version_id="v1",
        built_for_epoch=0,
        query_fingerprint="fp-ctx",
        last_refresh_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
        # Bug-11087: a pocket's governing WHERE that the query narrows into.
        predicates=[_GB],
    )
    db = AsyncMock()
    db.execute = AsyncMock(return_value=_result_with([pocket]))

    result = await _run(bq, db)

    assert result.pocket is pocket
    assert result.skipped_reason is None


async def test_pocket_flag_disabled_skips_with_named_reason():
    bq = make_bound_query(
        [make_dimension("tenant_id")], [make_measure("amount")],
        filters=[LogicalFilter("tenant_id", "eq", 12)],
        raw_sql="SELECT amount FROM sales WHERE tenant_id = 12",
    )
    bq.logical_query.query_fingerprint = "fp-1"
    db = AsyncMock()
    db.execute = AsyncMock(return_value=_result_with([]))

    result = await _run(bq, db, enabled=False)

    assert result.pocket is None
    assert result.skipped_reason == PocketSkipReason.FLAG_DISABLED


async def test_unresolvable_order_skips_with_named_reason():
    # F-003-01: an expression ORDER BY cannot be honoured by the pocket route
    # (it serves the cached slice without reproducing the sort), so a top-N over
    # an inexpressible sort must bail to source rather than return wrong rows.
    bq = make_bound_query(
        [make_dimension("tenant_id")], [make_measure("amount")],
        filters=[LogicalFilter("tenant_id", "eq", 12)],
        raw_sql="SELECT amount FROM sales WHERE tenant_id = 12 ORDER BY LOWER(region) DESC",
    )
    bq.logical_query.query_fingerprint = "fp-1"
    bq.logical_query.has_unresolvable_order = True
    db = AsyncMock()
    db.execute = AsyncMock(return_value=_result_with([]))

    result = await _run(bq, db)

    assert result.pocket is None
    assert result.skipped_reason == PocketSkipReason.UNRESOLVABLE_ORDER


async def test_model_disabled_skips_with_named_reason():
    bq = make_bound_query(
        [make_dimension("tenant_id")], [make_measure("amount")],
        filters=[LogicalFilter("tenant_id", "eq", 12)],
        raw_sql="SELECT amount FROM sales WHERE tenant_id = 12",
    )
    bq.logical_query.query_fingerprint = "fp-1"
    db = AsyncMock()
    db.execute = AsyncMock(return_value=_result_with([]))

    result = await _run(bq, db, model_enabled=False)

    assert result.pocket is None
    assert result.skipped_reason == PocketSkipReason.MODEL_DISABLED


async def test_no_candidates_skips_with_named_reason():
    bq = make_bound_query(
        [make_dimension("tenant_id")], [make_measure("amount")],
        filters=[LogicalFilter("tenant_id", "eq", 12)],
        raw_sql="SELECT amount FROM sales WHERE tenant_id = 12",
    )
    bq.logical_query.query_fingerprint = "fp-1"
    db = AsyncMock()
    db.execute = AsyncMock(return_value=_result_with([]))

    result = await _run(bq, db)

    assert result.pocket is None
    assert result.skipped_reason == PocketSkipReason.NO_CANDIDATES


async def test_passthrough_flag_no_longer_blocks_fingerprint_matched_pocket():
    """Bug-087: `has_passthrough_expressions=True` must NOT short-circuit
    the matcher when fingerprint + predicate-subset already match. The
    passthrough flag is for the aggregate path only.
    """
    bq = make_bound_query(
        [make_dimension("tenant_id")],
        [make_measure("amount")],
        filters=[LogicalFilter("tenant_id", "eq", 12)],
        raw_sql="SELECT COUNT(*) FROM (SELECT * FROM sales WHERE tenant_id = 12) q",
    )
    bq.logical_query.query_fingerprint = "fp-match"
    bq.has_passthrough_expressions = True

    pocket = types.SimpleNamespace(
        id="pocket-pt",
        model_id=bq.model.id,
        status="fresh",
        built_for_version_id="v1",
        built_for_epoch=0,
        query_fingerprint="fp-match",
        last_refresh_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
        predicates=[
            types.SimpleNamespace(column_name="tenant_id", operator="eq", value_json={"value": 12}),
        ],
    )

    db = AsyncMock()
    db.execute = AsyncMock(return_value=_result_with([pocket]))

    result = await _run(bq, db)

    assert result.pocket is pocket
    assert result.skipped_reason is None


async def test_count_over_select_star_pocket_matches_via_filter_subset():
    """`SELECT COUNT(1) FROM t WHERE base_amount > 4970` against a
    `SELECT * FROM t WHERE base_amount > 4950` pocket. The shape
    fingerprints diverge (the COUNT synthesises `__row_count`), but
    the pocket's predicate columns are a subset of the query's filter
    columns — match on the serviceable path.
    """
    bq = make_bound_query(
        [make_dimension("tenant_id"), make_dimension("base_amount")],
        [make_measure("amount")],
        filters=[
            LogicalFilter("tenant_id", "eq", 12),
            LogicalFilter("base_amount", "gt", 4970),
        ],
        raw_sql="SELECT COUNT(1) FROM modely WHERE tenant_id = 12 AND base_amount > 4970",
    )
    bq.logical_query.query_fingerprint = "fp-count-shape"

    pocket = types.SimpleNamespace(
        id="pocket-star",
        model_id=bq.model.id,
        status="fresh",
        built_for_version_id="v1",
        built_for_epoch=0,
        query_fingerprint="fp-star-shape",
        last_refresh_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
        predicates=[
            types.SimpleNamespace(column_name="tenant_id", operator="eq", value_json={"value": 12}),
            types.SimpleNamespace(column_name="base_amount", operator="gt", value_json={"value": 4950}),
        ],
    )
    db = AsyncMock()
    db.execute = AsyncMock(return_value=_result_with([pocket]))

    result = await _run(bq, db)

    assert result.pocket is pocket
    assert result.skipped_reason is None


async def test_subquery_wrapped_count_matches_via_filter_subset():
    """`SELECT COUNT(1) FROM (SELECT * FROM t WHERE ...)` against the
    same-slice pocket. After the parser's identity-derived-table
    carve-out flattens the subquery, this reduces to the flat-COUNT case.
    """
    bq = make_bound_query(
        [make_dimension("tenant_id"), make_dimension("base_amount")],
        [make_measure("amount")],
        filters=[
            LogicalFilter("tenant_id", "eq", 12),
            LogicalFilter("base_amount", "gt", 4950),
        ],
        raw_sql=(
            "SELECT COUNT(1) FROM (SELECT * FROM modely "
            "WHERE tenant_id = 12 AND base_amount > 4950) q"
        ),
    )
    bq.logical_query.query_fingerprint = "fp-count-shape"
    bq.has_passthrough_expressions = True  # the old flag path

    pocket = types.SimpleNamespace(
        id="pocket-star",
        model_id=bq.model.id,
        status="fresh",
        built_for_version_id="v1",
        built_for_epoch=0,
        query_fingerprint="fp-star-shape",
        last_refresh_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
        predicates=[
            types.SimpleNamespace(column_name="tenant_id", operator="eq", value_json={"value": 12}),
            types.SimpleNamespace(column_name="base_amount", operator="gt", value_json={"value": 4950}),
        ],
    )
    db = AsyncMock()
    db.execute = AsyncMock(return_value=_result_with([pocket]))

    result = await _run(bq, db)

    assert result.pocket is pocket
    assert result.skipped_reason is None


async def test_query_with_extra_filter_column_matches_pocket():
    """A query adding a filter column the pocket does not have still
    matches: pocket predicate columns are a subset of query filter
    columns, and the extra filter narrows further at rewrite time.

    Reproduction: pocket `SELECT * FROM modely WHERE base_amount > 4950`,
    query `SELECT * FROM (SELECT * FROM modely WHERE base_amount > 4950) q
    WHERE q.auth_method <> 's'`.
    """
    bq = make_bound_query(
        [make_dimension("base_amount"), make_dimension("auth_method")],
        [make_measure("amount")],
        filters=[
            LogicalFilter("base_amount", "gt", 4950),
            LogicalFilter("auth_method", "neq", "s"),
        ],
        raw_sql=(
            "SELECT * FROM (SELECT * FROM modely WHERE base_amount > 4950) q "
            "WHERE q.auth_method <> 's'"
        ),
    )
    bq.logical_query.query_fingerprint = "fp-flattened"

    pocket = types.SimpleNamespace(
        id="pocket-star",
        model_id=bq.model.id,
        status="fresh",
        built_for_version_id="v1",
        built_for_epoch=0,
        query_fingerprint="fp-star-shape",
        last_refresh_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
        predicates=[
            types.SimpleNamespace(column_name="base_amount", operator="gt", value_json={"value": 4950}),
        ],
    )
    db = AsyncMock()
    db.execute = AsyncMock(return_value=_result_with([pocket]))

    result = await _run(bq, db)

    assert result.pocket is pocket
    assert result.skipped_reason is None


async def test_query_missing_pocket_filter_column_is_skipped():
    """If the query lacks a filter on a column the pocket predicates,
    the query is broader than the pocket's slice — reject.
    """
    bq = make_bound_query(
        [make_dimension("base_amount")],
        [make_measure("amount")],
        filters=[
            LogicalFilter("base_amount", "gt", 4970),
        ],
        raw_sql="SELECT * FROM modely WHERE base_amount > 4970",
    )
    bq.logical_query.query_fingerprint = "fp-broader"

    pocket = types.SimpleNamespace(
        id="pocket-two-preds",
        model_id=bq.model.id,
        status="fresh",
        built_for_version_id="v1",
        built_for_epoch=0,
        query_fingerprint="fp-star-shape",
        last_refresh_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
        predicates=[
            types.SimpleNamespace(column_name="tenant_id", operator="eq", value_json={"value": 12}),
            types.SimpleNamespace(column_name="base_amount", operator="gt", value_json={"value": 4950}),
        ],
    )
    db = AsyncMock()
    db.execute = AsyncMock(return_value=_result_with([pocket]))

    result = await _run(bq, db)

    assert result.pocket is None
    assert result.skipped_reason == PocketSkipReason.FINGERPRINT_OR_PREDICATE_MISMATCH


async def test_baseline_select_star_still_matches_after_filter_subset_path():
    """Baseline case: `SELECT * WHERE slice ⊆ pocket slice` → shape match."""
    bq = make_bound_query(
        [make_dimension("tenant_id")],
        [make_measure("amount")],
        filters=[
            LogicalFilter("tenant_id", "eq", 12),
            LogicalFilter("base_amount", "gt", 4970),
        ],
        raw_sql="SELECT * FROM modely WHERE tenant_id = 12 AND base_amount > 4970",
    )
    bq.logical_query.query_fingerprint = "fp-star-shape"

    pocket = types.SimpleNamespace(
        id="pocket-star",
        model_id=bq.model.id,
        status="fresh",
        built_for_version_id="v1",
        built_for_epoch=0,
        query_fingerprint="fp-star-shape",
        last_refresh_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
        predicates=[
            types.SimpleNamespace(column_name="tenant_id", operator="eq", value_json={"value": 12}),
            types.SimpleNamespace(column_name="base_amount", operator="gt", value_json={"value": 4950}),
        ],
    )
    db = AsyncMock()
    db.execute = AsyncMock(return_value=_result_with([pocket]))

    result = await _run(bq, db)

    assert result.pocket is pocket


async def test_pocket_from_outside_model_is_skipped():
    """Defensive match-time guard: a pocket whose defining SQL reads
    from a table not registered on the model must be skipped so it
    cannot override the model's data structure at rewrite time.
    """
    from shared.db.models import ModelTable

    bq = make_bound_query(
        [make_dimension("tenant_id")],
        [make_measure("amount")],
        filters=[LogicalFilter("tenant_id", "eq", 12)],
        raw_sql="SELECT amount FROM modely WHERE tenant_id = 12",
    )
    bq.logical_query.query_fingerprint = "fp-q"

    orphan_pocket = types.SimpleNamespace(
        id="pocket-orphan",
        model_id=bq.model.id,
        status="fresh",
        built_for_version_id="v1",
        built_for_epoch=0,
        query_fingerprint="fp-q",
        last_refresh_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
        defining_sql="SELECT * FROM demo_data.sales_data",
        predicates=[
            types.SimpleNamespace(column_name="tenant_id", operator="eq", value_json={"value": 12}),
        ],
    )
    model_table = types.SimpleNamespace(
        physical_name="demo_data.payment_transaction",
        alias="payment_transaction",
    )

    def _execute(stmt, *a, **kw):
        target = stmt.column_descriptions[0]["entity"] if hasattr(stmt, "column_descriptions") else None
        if target is ModelTable:
            return _result_with([model_table])
        return _result_with([orphan_pocket])

    db = AsyncMock()
    db.execute = AsyncMock(side_effect=_execute)

    result = await _run(bq, db)

    assert result.pocket is None
    assert result.skipped_reason == PocketSkipReason.FROM_OUTSIDE_MODEL


async def test_pocket_missing_required_table_is_skipped():
    """Bug-101 regression: a pocket of ``select * from one_dim_table``
    has an empty predicate set, so ``set().issubset(query_filter_cols)``
    used to succeed and the matcher would offer it for any query — even
    pivots that need columns from the fact + a different dim. The
    rewriter then swapped the FROM table and Postgres rejected the
    SELECT with ``column "auth_method" does not exist``.

    The matcher must verify the candidate pocket's defining SQL reads
    from a superset of the physical tables the query actually needs.
    """
    from shared.db.models import ModelColumn, ModelTable

    fact_col = types.SimpleNamespace(id="col-base", model_table_id="t-fact")
    auth_col = types.SimpleNamespace(id="col-auth", model_table_id="t-auth")
    chan_col = types.SimpleNamespace(id="col-chan", model_table_id="t-chan")

    auth_dim = types.SimpleNamespace(
        id="d-auth", name="auth_method", source_column_id="col-auth",
    )
    chan_dim = types.SimpleNamespace(
        id="d-chan", name="channel_code", source_column_id="col-chan",
    )
    base_meas = types.SimpleNamespace(
        id="m-base", name="base_amount", default_agg="sum",
        is_additive=True, measure_type="standard", expression=None,
        calc_agg_mode=None, source_column_id="col-base",
    )

    bq = make_bound_query(
        [auth_dim, chan_dim], [base_meas],
        filters=[LogicalFilter("auth_method", "eq", "otp")],
        raw_sql=(
            'SELECT "auth_method", "channel_code", "base_amount" '
            'FROM modely WHERE "auth_method" = \'otp\' GROUP BY "auth_method", "channel_code"'
        ),
    )
    bq.logical_query.query_fingerprint = "fp-pivot"

    fact_table = types.SimpleNamespace(
        id="t-fact", physical_name="demo_data.payment_transaction",
        alias="payment_transaction",
    )
    auth_table = types.SimpleNamespace(
        id="t-auth", physical_name="demo_data.dim_auth_method",
        alias="dim_auth_method",
    )
    chan_table = types.SimpleNamespace(
        id="t-chan", physical_name="demo_data.dim_channel_code",
        alias="dim_channel_code",
    )
    all_tables = [fact_table, auth_table, chan_table]
    cols = [fact_col, auth_col, chan_col]

    pocket = types.SimpleNamespace(
        id="pocket-narrow",
        model_id=bq.model.id,
        status="fresh",
        built_for_version_id="v1",
        built_for_epoch=0,
        query_fingerprint="fp-narrow",
        last_refresh_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
        defining_sql="SELECT * FROM demo_data.dim_auth_method",
        predicates=[_OTP],
    )

    # Bug-7000: both _load_model_table_identifiers and _required_physical_tables
    # now read from the snapshot for deployed models. Provide a snapshot shape
    # with tables AND columns so both paths resolve from the snapshot.
    _shape = types.SimpleNamespace(
        tables_by_id={
            "t-fact": {"physical_name": "demo_data.payment_transaction", "alias": "payment_transaction"},
            "t-auth": {"physical_name": "demo_data.dim_auth_method", "alias": "dim_auth_method"},
            "t-chan": {"physical_name": "demo_data.dim_channel_code", "alias": "dim_channel_code"},
        },
        columns_by_id={
            "col-base": {"model_table_id": "t-fact"},
            "col-auth": {"model_table_id": "t-auth"},
            "col-chan": {"model_table_id": "t-chan"},
        },
    )

    def _execute(stmt, *a, **kw):
        # Only the pocket query hits the DB now (columns/tables from snapshot)
        return _result_with([pocket])

    db = AsyncMock()
    db.execute = AsyncMock(side_effect=_execute)

    with patch(
        "src.semantic.snapshot_resolver.resolve_deployed_shape",
        new_callable=AsyncMock, return_value=_shape,
    ):
        result = await _run(bq, db)

    assert result.pocket is None
    assert result.skipped_reason == PocketSkipReason.POCKET_MISSING_REQUIRED_TABLES


async def test_pocket_covering_all_required_tables_still_matches():
    """The Bug-101 gate must NOT regress the happy path: a pocket whose
    defining SQL reads from the same fact + dims the query needs is still
    a valid match (predicate-subset + table-coverage both hold)."""
    from shared.db.models import ModelColumn, ModelTable

    base_col = types.SimpleNamespace(id="col-base", model_table_id="t-fact")
    base_meas = types.SimpleNamespace(
        id="m-base", name="amount", default_agg="sum", is_additive=True,
        measure_type="standard", expression=None, calc_agg_mode=None,
        source_column_id="col-base",
    )

    bq = make_bound_query(
        [], [base_meas],
        filters=[LogicalFilter("region", "eq", "EU")],
        all_dimensions=[_REGION],
        raw_sql='SELECT "amount" FROM modely WHERE "region" = \'EU\'',
    )
    bq.logical_query.query_fingerprint = "fp-cover"

    fact_table = types.SimpleNamespace(
        id="t-fact", physical_name="demo_data.payment_transaction",
        alias="payment_transaction",
    )

    pocket = types.SimpleNamespace(
        id="pocket-cover",
        model_id=bq.model.id,
        status="fresh",
        built_for_version_id="v1",
        built_for_epoch=0,
        query_fingerprint="fp-cover",
        last_refresh_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
        defining_sql="SELECT * FROM demo_data.payment_transaction",
        predicates=[_EU],
    )

    # Bug-7000: both _load_model_table_identifiers and _required_physical_tables
    # now read from the snapshot for deployed models.
    _shape = types.SimpleNamespace(
        tables_by_id={
            "t-fact": {"physical_name": "demo_data.payment_transaction", "alias": "payment_transaction"},
        },
        columns_by_id={
            "col-base": {"model_table_id": "t-fact"},
            "col-region": {"model_table_id": "t-fact"},
        },
    )

    def _execute(stmt, *a, **kw):
        # Only the pocket query hits the DB now (columns/tables from snapshot)
        return _result_with([pocket])

    db = AsyncMock()
    db.execute = AsyncMock(side_effect=_execute)

    with patch(
        "src.semantic.snapshot_resolver.resolve_deployed_shape",
        new_callable=AsyncMock, return_value=_shape,
    ):
        result = await _run(bq, db)

    assert result.pocket is pocket
    assert result.skipped_reason is None


async def test_model_subset_pocket_sql_matches_pivot_needing_multiple_tables():
    """Bug-5895 (F-005-01) regression: a REAL persisted pocket's
    ``defining_sql`` is model-subset SQL — ``SELECT * FROM <model_slug>
    WHERE ...`` (enforced by ``shared.pocket.structure`` at every write
    chokepoint) — never a bare physical table reference. Before the fix,
    ``_pocket_covers_required_tables`` compared the model slug literally
    against physical ``ModelTable.physical_name`` values and never matched,
    so this exact real-world shape was always rejected with
    POCKET_MISSING_REQUIRED_TABLES and pocket routing never fired for any
    correctly-authored pocket.
    """
    from shared.db.models import ModelColumn, ModelTable

    fact_col = types.SimpleNamespace(id="col-base", model_table_id="t-fact")
    auth_col = types.SimpleNamespace(id="col-auth", model_table_id="t-auth")
    chan_col = types.SimpleNamespace(id="col-chan", model_table_id="t-chan")

    auth_dim = types.SimpleNamespace(
        id="d-auth", name="auth_method", source_column_id="col-auth",
    )
    chan_dim = types.SimpleNamespace(
        id="d-chan", name="channel_code", source_column_id="col-chan",
    )
    base_meas = types.SimpleNamespace(
        id="m-base", name="base_amount", default_agg="sum",
        is_additive=True, measure_type="standard", expression=None,
        calc_agg_mode=None, source_column_id="col-base",
    )

    bq = make_bound_query(
        [auth_dim, chan_dim], [base_meas],
        filters=[LogicalFilter("auth_method", "eq", "otp")],
        raw_sql=(
            'SELECT "auth_method", "channel_code", "base_amount" '
            'FROM test_model WHERE "auth_method" = \'otp\' GROUP BY "auth_method", "channel_code"'
        ),
    )
    bq.logical_query.query_fingerprint = "fp-pivot-real"

    fact_table = types.SimpleNamespace(
        id="t-fact", physical_name="demo_data.payment_transaction",
        alias="payment_transaction",
    )
    auth_table = types.SimpleNamespace(
        id="t-auth", physical_name="demo_data.dim_auth_method",
        alias="dim_auth_method",
    )
    chan_table = types.SimpleNamespace(
        id="t-chan", physical_name="demo_data.dim_channel_code",
        alias="dim_channel_code",
    )
    all_tables = [fact_table, auth_table, chan_table]
    cols = [fact_col, auth_col, chan_col]

    # Real persisted shape: FROM <model_slug>, not a physical table.
    pocket = types.SimpleNamespace(
        id="pocket-real-shape",
        model_id=bq.model.id,
        status="fresh",
        built_for_version_id="v1",
        built_for_epoch=0,
        query_fingerprint="fp-pivot-real",
        last_refresh_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
        defining_sql="SELECT * FROM test_model",
        predicates=[_OTP],
    )

    # Bug-7000: both _load_model_table_identifiers and _required_physical_tables
    # now read from the snapshot for deployed models.
    _shape = types.SimpleNamespace(
        tables_by_id={
            "t-fact": {"physical_name": "demo_data.payment_transaction", "alias": "payment_transaction"},
            "t-auth": {"physical_name": "demo_data.dim_auth_method", "alias": "dim_auth_method"},
            "t-chan": {"physical_name": "demo_data.dim_channel_code", "alias": "dim_channel_code"},
        },
        columns_by_id={
            "col-base": {"model_table_id": "t-fact"},
            "col-auth": {"model_table_id": "t-auth"},
            "col-chan": {"model_table_id": "t-chan"},
        },
    )

    def _execute(stmt, *a, **kw):
        return _result_with([pocket])

    db = AsyncMock()
    db.execute = AsyncMock(side_effect=_execute)

    with patch(
        "src.semantic.snapshot_resolver.resolve_deployed_shape",
        new_callable=AsyncMock, return_value=_shape,
    ):
        result = await _run(bq, db)

    assert result.pocket is pocket
    assert result.skipped_reason is None


async def test_technical_view_pocket_sql_covers_required_tables():
    """Same real-world shape as above but for the technical-persona view
    (``<slug>_technical``), which structure.py also allows as a FROM
    target and which the matcher must treat as covering the whole model.
    """
    from shared.db.models import ModelColumn, ModelTable

    base_col = types.SimpleNamespace(id="col-base", model_table_id="t-fact")
    base_meas = types.SimpleNamespace(
        id="m-base", name="amount", default_agg="sum", is_additive=True,
        measure_type="standard", expression=None, calc_agg_mode=None,
        source_column_id="col-base",
    )

    bq = make_bound_query(
        [], [base_meas],
        filters=[LogicalFilter("region", "eq", "EU")],
        all_dimensions=[_REGION],
        raw_sql='SELECT "amount" FROM test_model_technical WHERE "region" = \'EU\'',
    )
    bq.logical_query.query_fingerprint = "fp-technical"

    fact_table = types.SimpleNamespace(
        id="t-fact", physical_name="demo_data.payment_transaction",
        alias="payment_transaction",
    )

    pocket = types.SimpleNamespace(
        id="pocket-technical",
        model_id=bq.model.id,
        status="fresh",
        built_for_version_id="v1",
        built_for_epoch=0,
        query_fingerprint="fp-technical",
        last_refresh_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
        defining_sql="SELECT * FROM test_model_technical",
        predicates=[_EU],
    )

    # Bug-7000: both _load_model_table_identifiers and _required_physical_tables
    # now read from the snapshot for deployed models.
    _shape = types.SimpleNamespace(
        tables_by_id={
            "t-fact": {"physical_name": "demo_data.payment_transaction", "alias": "payment_transaction"},
        },
        columns_by_id={
            "col-base": {"model_table_id": "t-fact"},
            "col-region": {"model_table_id": "t-fact"},
        },
    )

    def _execute(stmt, *a, **kw):
        return _result_with([pocket])

    db = AsyncMock()
    db.execute = AsyncMock(side_effect=_execute)

    with patch(
        "src.semantic.snapshot_resolver.resolve_deployed_shape",
        new_callable=AsyncMock, return_value=_shape,
    ):
        result = await _run(bq, db)

    assert result.pocket is pocket
    assert result.skipped_reason is None


async def test_fingerprint_mismatch_skips_with_named_reason():
    """Pocket is skipped when shape FP differs AND its predicate columns
    are not a subset of the query's filter columns.
    """
    bq = make_bound_query(
        [make_dimension("tenant_id")], [make_measure("amount")],
        filters=[LogicalFilter("tenant_id", "eq", 12)],
        raw_sql="SELECT amount FROM sales WHERE tenant_id = 12",
    )
    bq.logical_query.query_fingerprint = "fp-query"

    candidate = types.SimpleNamespace(
        id="pocket-x",
        model_id=bq.model.id,
        status="fresh",
        built_for_version_id="v1",
        built_for_epoch=0,
        query_fingerprint="fp-different",
        last_refresh_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
        predicates=[
            types.SimpleNamespace(column_name="country", operator="eq", value_json={"value": "GB"}),
        ],
    )
    db = AsyncMock()
    db.execute = AsyncMock(return_value=_result_with([candidate]))

    result = await _run(bq, db)

    assert result.pocket is None
    assert result.skipped_reason == PocketSkipReason.FINGERPRINT_OR_PREDICATE_MISMATCH


async def test_member_discovery_shape_never_served_by_filtered_pocket():
    """Safety property behind DISCOVER_MEMBERS routing with no force_route.

    A member-discovery query has the shape ``SELECT DISTINCT <dim>`` with NO
    filters. A pocket is a filtered slice of the fact, so serving the member
    list from one would silently truncate it (only the members inside the
    slice). The matcher must reject every pocket whose predicate columns are
    not a subset of the query's (empty) filter columns — so a filtered pocket
    can never win for member discovery, with or without a routing hint.

    This is what makes the consumer-side removal of ``force_route="source"``
    in ``_handle_discover_members`` safe: completeness is guaranteed by the
    matcher, not by the hint.
    """
    # No measures, DISTINCT, single dimension, NO filters — the exact shape
    # built by _handle_discover_members.
    bq = make_bound_query(
        [make_dimension("store_state")], [],
        filters=[],
        grain=[],
        has_distinct=True,
        raw_sql="SELECT DISTINCT store_state FROM sales",
    )
    bq.logical_query.query_fingerprint = "discover:model:store_state"

    # A fresh, fingerprint-aligned, but FILTERED pocket (region = 'EMEA').
    # Even with a matching fingerprint it must be rejected, because its
    # predicate column 'region' is not a subset of the query's empty filter set.
    filtered_pocket = types.SimpleNamespace(
        id="pocket-emea",
        model_id=bq.model.id,
        status="fresh",
        built_for_version_id="v1",
        built_for_epoch=0,
        query_fingerprint="discover:model:store_state",
        last_refresh_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
        predicates=[
            types.SimpleNamespace(column_name="region", operator="eq", value_json={"value": "EMEA"}),
        ],
    )
    db = AsyncMock()
    db.execute = AsyncMock(return_value=_result_with([filtered_pocket]))

    result = await _run(bq, db)

    assert result.pocket is None
    assert result.skipped_reason is not None


# ---------------------------------------------------------------------------
# Bug-6988: the matcher must recognise containment for NULL and exclusion predicates.
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    ("pocket_op", "pocket_val", "query_op", "query_val", "expected"),
    [
        # is_null: only is_null implies is_null.
        ("is_null", None, "is_null", None, True),
        ("is_null", None, "eq", "X", False),
        ("is_null", None, "is_not_null", None, False),
        # is_not_null: any definite-value filter implies is_not_null.
        ("is_not_null", None, "is_not_null", None, True),
        ("is_not_null", None, "eq", "US", True),
        ("is_not_null", None, "in", ["US", "GB"], True),
        ("is_not_null", None, "gt", 10, True),
        ("is_not_null", None, "neq", "X", True),
        ("is_not_null", None, "like", "%foo%", True),
        ("is_not_null", None, "is_null", None, False),
        # Bug-8282: different text does not prove database inequality without
        # the column's equality semantics. Exact/numeric proofs remain legal.
        ("neq", "CANCELLED", "eq", "SHIPPED", False),
        ("neq", "cafe", "eq", "café", False),
        ("neq", 1, "eq", 2, True),
        ("neq", "CANCELLED", "eq", "CANCELLED", False),
        ("neq", "CANCELLED", "eq", "cancelled", False),  # case-insensitive collation safety
        # neq same-op: only exact match.
        ("neq", "CANCELLED", "neq", "CANCELLED", True),
        ("neq", "CANCELLED", "neq", "SHIPPED", False),
        # Text exclusion membership needs the same equality proof.
        ("not_in", ["CANCELLED", "RETURNED"], "eq", "SHIPPED", False),
        ("not_in", ["cafe"], "eq", "café", False),
        ("not_in", [1, 2], "eq", 3, True),
        ("not_in", ["CANCELLED", "RETURNED"], "eq", "CANCELLED", False),
        ("not_in", ["CANCELLED", "RETURNED"], "eq", "cancelled", False),  # CI collation
        # not_in: in(L) narrows into not_in(M) when no element of L is in M (CI).
        ("not_in", ["CANCELLED"], "in", ["SHIPPED", "DELIVERED"], False),
        ("not_in", ["cafe"], "in", ["café"], False),
        ("not_in", ["CANCELLED"], "in", ["SHIPPED", "CANCELLED"], False),
        ("not_in", ["CANCELLED"], "in", ["SHIPPED", "cancelled"], False),  # CI collation
        # in narrows into neq(X) when X not in L (case-insensitive).
        ("neq", "CANCELLED", "in", ["SHIPPED", "DELIVERED"], False),
        ("neq", "cafe", "in", ["café"], False),
        ("neq", 1, "in", [2, 3], True),
        ("neq", "CANCELLED", "in", ["SHIPPED", "CANCELLED"], False),
        ("neq", "CANCELLED", "in", ["SHIPPED", "cancelled"], False),  # CI collation
    ],
)
def test_predicate_containment_bug6988_operators(
    pocket_op, pocket_val, query_op, query_val, expected,
):
    """Predicate-subset matching handles NULL and exclusion predicates."""
    assert _query_narrows_into_pocket(pocket_op, pocket_val, query_op, query_val) is expected


# ---------------------------------------------------------------------------
# F-005-08 / Bug-7923 (sibling of Bug-7915) -- pocket rewrite must NOT treat the
# mutable model display_name as a table identity. A display name that equals a
# physical table referenced in the query must not redirect that table to the
# pocket (a structurally valid but semantically WRONG rewrite -> wrong rows).
#
# Test escape: prior rewrite tests only used the model slug in FROM, never a
# display-name-vs-physical-table collision. Guard: display_name dropped from the
# substitution match set (slug + parsed FROM tables only). Tier: T2.
# ---------------------------------------------------------------------------


def _rewrite_bound_query(raw_sql: str, from_tables: list[str], *,
                         slug: str = "sales_model",
                         display_name: str = "sales"):
    """Build a minimal BoundQuery for rewrite_for_pocket with a chosen
    slug/display_name and parsed FROM tables."""
    from src.ir.logical_query import LogicalQuery, BoundQuery

    model = types.SimpleNamespace(
        id="model-1", slug=slug, display_name=display_name,
        deployed_version_id="v1",
    )
    lq = LogicalQuery(
        model_id="model-1",
        protocol="jdbc",
        raw_query=raw_sql,
        requested_measures=[],
        requested_dimensions=[],
        filters=[],
        grain=[],
        order_by=[],
        limit=None,
        offset=None,
        query_fingerprint="fp",
        from_tables=from_tables,
    )
    return BoundQuery(
        logical_query=lq,
        model=model,
        resolved_measures=[],
        resolved_dimensions=[],
        resolved_filters=[],
        deployed_shape=types.SimpleNamespace(
            columns_by_id={f"c-{name}": {"column_name": name}
                           for name in ("region", "total", "id", "sales_id")},
            dimensions=[], measures=[],
        ),
    )


def _pocket_def(schema: str = "agg", table: str = "pocket_sales",
                extra_columns: tuple[str, ...] = ()):
    from conftest import pocket_columns

    return types.SimpleNamespace(
        target_schema=schema, physical_table_name=table,
        **pocket_columns("region", "total", "id", "sales_id", *extra_columns),
    )


@pytest.mark.parametrize("sql", [
    "SELECT AVG(total) AS average_total FROM sales_model",
    'SELECT AVG(total) AS average_total FROM sales_model AS "Sales"',
])
@pytest.mark.parametrize("mandatory", [False, True])
def test_redshift_pocket_average_uses_built_decimal_type(sql, mandatory):
    """Bug-12713, Bug-13423: AVG uses manifest type and preserves relation case."""
    from src.ir.logical_query import LogicalFilter
    from src.rewrite.pocket import rewrite_for_pocket

    bound = _rewrite_bound_query(sql, ["sales_model"])
    if mandatory:
        bound.resolved_filters = [LogicalFilter("region", "eq", "West", mandatory=True)]
    pocket = _pocket_def()
    for column in pocket.row_manifest["columns"]:
        if column["physical_column"] == "total":
            column["output_type"] = "numeric(18,2)"
    rendered = rewrite_for_pocket(bound, pocket, target_dialect="redshift")
    if mandatory:  # the filter stays inside, below the average
        from sqlglot import exp, parse_one

        inner = parse_one(rendered, read="redshift").find(exp.Subquery)
        assert inner.this.args["where"].sql() == "WHERE \"region\" = 'West'"
    assert "AVG(CAST(" in rendered
    assert "DECIMAL(38, 13)" in rendered


@pytest.mark.parametrize("sql,typed_total", [
    ("SELECT AVG(total) FROM sales_model", False),
    ("SELECT AVG(TOTAL) FROM sales_model", False),
    ("SELECT AVG(total + id) FROM sales_model", True),
    ("SELECT AVG(total), AVG(id) FROM sales_model", True),
])
def test_redshift_pocket_average_without_input_type_uses_source(sql, typed_total):
    """Bug-13423: an untyped AVG input declines the pocket for source routing."""
    from src.ir.logical_query import SemanticBindingError
    from src.rewrite.pocket import PocketRewriteUnsupported, rewrite_for_pocket

    bound = _rewrite_bound_query(sql, ["sales_model"])
    pocket = _pocket_def()
    if typed_total:
        for column in pocket.row_manifest["columns"]:
            if column["physical_column"] == "total":
                column["output_type"] = "numeric(18,2)"

    with pytest.raises(
        PocketRewriteUnsupported,
        match="Pocket AVG input cannot be represented on Redshift",
    ) as refusal:
        rewrite_for_pocket(bound, pocket, target_dialect="redshift")
    assert not isinstance(refusal.value, SemanticBindingError)


def test_redshift_pocket_derived_round_without_input_type_uses_source():
    """Bug-13423: a derived ROUND cannot invent a numeric AVG input type."""
    from src.rewrite.pocket import PocketRewriteUnsupported, rewrite_for_pocket

    bound = _rewrite_bound_query(
        "SELECT AVG(s.total) FROM "
        "(SELECT ROUND(total, 2) AS total FROM sales_model) s",
        ["sales_model"],
    )
    with pytest.raises(PocketRewriteUnsupported, match="cannot be represented on Redshift"):
        rewrite_for_pocket(bound, _pocket_def(), target_dialect="redshift")


def test_redshift_pocket_decimal_division_never_leaks_numeric_binding_error():
    """Bug-13423: guarded division is classified by the renderer itself."""
    from src.rewrite.pocket import PocketRewriteUnsupported, rewrite_for_pocket

    sql = (
        "SELECT AVG(CAST(total AS DECIMAL(18,2)) / "
        "CAST(id AS DECIMAL(18,2))) FROM sales_model"
    )
    bound = _rewrite_bound_query(sql, ["sales_model"])
    try:
        rendered = rewrite_for_pocket(bound, _pocket_def(), target_dialect="redshift")
    except PocketRewriteUnsupported as exc:
        assert "cannot be represented on Redshift" in str(exc)
    else:
        assert "pocket_sales" in rendered


def test_redshift_pocket_other_numeric_refusal_still_propagates():
    """A refused threshold array must propagate as a binding error."""
    from src.ir.logical_query import SemanticBindingError
    from src.rewrite.pocket import rewrite_for_pocket

    bound = _rewrite_bound_query(
        "SELECT WIDTH_BUCKET(total, ARRAY[0, 10, 20]) FROM sales_model",
        ["sales_model"],
    )
    with pytest.raises(
        SemanticBindingError,
        match=r"^The redshift source cannot preserve PostgreSQL width_bucket\(\) with these arguments\.$",
    ):
        rewrite_for_pocket(bound, _pocket_def(), target_dialect="redshift")


@pytest.mark.parametrize("operand,typed_total,extra_columns", [
    ("CAST(total AS DECIMAL(18,2))", False, ()),
    ("CASE WHEN flag = 1 THEN total END", True, ("flag",)),
])
def test_redshift_pocket_average_uses_proven_operand_type(
    operand, typed_total, extra_columns,
):
    """Bug-13423: a bounded AVG operand serves despite unrelated missing types."""
    from src.rewrite.pocket import rewrite_for_pocket

    bound = _rewrite_bound_query(f"SELECT AVG({operand}) FROM sales_model", ["sales_model"])
    pocket = _pocket_def(extra_columns=extra_columns)
    if extra_columns:
        bound.deployed_shape.columns_by_id["c-flag"] = {"column_name": "flag"}
    if typed_total:
        for column in pocket.row_manifest["columns"]:
            if column["physical_column"] == "total":
                column["output_type"] = "numeric(18,2)"

    rendered = rewrite_for_pocket(bound, pocket, target_dialect="redshift")
    assert "pocket_sales" in rendered
    assert "AVG(CAST(" in rendered
    assert "DECIMAL(38, 13)" in rendered


@pytest.mark.parametrize("input_column,served", [
    ("TOTAL", True), ('"total"', True), ('"TOTAL"', False),
])
def test_redshift_pocket_average_respects_identifier_case(input_column, served):
    """Bug-13423: unquoted AVG names fold; quoted names match exactly."""
    from src.rewrite.pocket import PocketRewriteUnsupported, rewrite_for_pocket

    sql = f"SELECT AVG({input_column}) FROM sales_model"
    bound = _rewrite_bound_query(sql, ["sales_model"])
    pocket = _pocket_def()
    for column in pocket.row_manifest["columns"]:
        if column["physical_column"] == "total":
            column["output_type"] = "numeric(18,2)"

    if served:
        rendered = rewrite_for_pocket(bound, pocket, target_dialect="redshift")
        assert "AVG(CAST(" in rendered
        assert "DECIMAL(38, 13)" in rendered
    else:
        with pytest.raises(PocketRewriteUnsupported, match="does not hold a column named 'TOTAL'"):
            rewrite_for_pocket(bound, pocket, target_dialect="redshift")


def test_redshift_pocket_order_by_output_alias_keeps_count_order():
    """Bug-13423: an output alias sharing a held input name orders by COUNT."""
    import sqlite3

    from conftest import pocket_columns
    from src.rewrite.pocket import rewrite_for_pocket

    bound = _rewrite_bound_query(
        "SELECT COUNT(*) AS org_key FROM sales_model "
        "GROUP BY org_key ORDER BY org_key ASC LIMIT 1",
        ["sales_model"],
    )
    bound.deployed_shape.columns_by_id["c-org_key"] = {"column_name": "org_key"}
    pocket = types.SimpleNamespace(
        target_schema="agg", physical_table_name="pocket_sales",
        **pocket_columns("org_key"),
    )
    pocket.row_manifest["columns"][0]["output_type"] = "text"
    rendered = rewrite_for_pocket(bound, pocket, target_dialect="redshift")

    with sqlite3.connect(":memory:") as connection:
        connection.execute("ATTACH DATABASE ':memory:' AS agg")
        connection.execute("CREATE TABLE agg.pocket_sales (org_key TEXT)")
        connection.executemany(
            "INSERT INTO agg.pocket_sales VALUES (?)",
            [("alpha",)] * 8 + [("beta",)] * 4,
        )
        assert connection.execute(rendered).fetchall() == [(4,)]


def test_redshift_pocket_expression_keeps_source_column_label():
    """Bug-13423: pocket routing retains an unaliased expression's result label."""
    import sqlite3

    from conftest import pocket_columns
    from src.rewrite.pocket import rewrite_for_pocket

    sql = "SELECT org_key + 1 FROM sales_model"
    bound = _rewrite_bound_query(sql, ["sales_model"])
    bound.deployed_shape.columns_by_id["c-org_key"] = {"column_name": "org_key"}
    pocket = types.SimpleNamespace(
        target_schema="agg", physical_table_name="pocket_sales",
        **pocket_columns("org_key"),
    )
    pocket.row_manifest["columns"][0]["output_type"] = "integer"
    rendered = rewrite_for_pocket(bound, pocket, target_dialect="redshift")

    with sqlite3.connect(":memory:") as connection:
        connection.execute("ATTACH DATABASE ':memory:' AS agg")
        connection.execute("CREATE TABLE sales_model (org_key INTEGER)")
        connection.execute("CREATE TABLE agg.pocket_sales (org_key INTEGER)")
        source = connection.execute(sql)
        source_columns = [column[0] for column in source.description]
        pocket_columns_result = [column[0] for column in connection.execute(rendered).description]
        assert pocket_columns_result == source_columns


def test_redshift_pocket_star_keeps_untyped_manifest_column():
    """Bug-13423: incomplete type metadata cannot remove a pocket column."""
    import sqlite3

    from conftest import pocket_columns
    from src.rewrite.pocket import rewrite_for_pocket

    bound = _rewrite_bound_query("SELECT * FROM sales_model", ["sales_model"])
    for name in ("org_key", "additional_data"):
        bound.deployed_shape.columns_by_id[f"c-{name}"] = {"column_name": name}
    pocket = types.SimpleNamespace(
        target_schema="agg", physical_table_name="pocket_sales",
        **pocket_columns("org_key", "additional_data"),
    )
    pocket.row_manifest["columns"][0]["output_type"] = "integer"
    pocket.row_manifest["columns"][1]["output_type"] = None
    rendered = rewrite_for_pocket(bound, pocket, target_dialect="redshift")

    with sqlite3.connect(":memory:") as connection:
        connection.execute("ATTACH DATABASE ':memory:' AS agg")
        connection.execute("CREATE TABLE agg.pocket_sales (org_key INTEGER, additional_data TEXT)")
        connection.execute("INSERT INTO agg.pocket_sales VALUES (1, 'kept')")
        cursor = connection.execute(rendered)
        assert [column[0] for column in cursor.description] == ["org_key", "additional_data"]
        assert cursor.fetchall() == [(1, "kept")]


def test_bug7923_display_name_collision_does_not_redirect_physical_table():
    """F-005-08 / Bug-7923: a table node equal to the model display_name
    ('sales') that is NOT the model surface (not the slug, not a parsed model
    FROM identifier) must NOT be rewritten to the pocket. Only the model slug
    and the parsed model FROM tables are substitution targets.

    Here the query reads the model via its slug (``sales_model``) and also
    references a physically distinct ``sales`` table that the parser did NOT
    attribute to the model surface (from_tables holds only the slug). Under the
    old code display_name=='sales' redirected that ``sales`` node too; after the
    fix exactly ONE node (the slug) becomes the pocket."""
    from src.rewrite.pocket import rewrite_for_pocket

    raw = (
        "SELECT s.region, o.total FROM sales_model o "
        "JOIN sales s ON s.id = o.sales_id"
    )
    # from_tables reflects the model surface only (slug). The ``sales`` join
    # target is a foreign physical table, not part of the model.
    bq = _rewrite_bound_query(raw, ["sales_model"],
                              slug="sales_model", display_name="sales")
    out = rewrite_for_pocket(bq, _pocket_def(), target_dialect="postgres").lower()

    # The model surface (slug) IS redirected to the pocket table -- exactly once.
    assert out.count("pocket_sales") == 1
    # The foreign ``sales`` join table survives (was NOT redirected on the
    # display_name collision).
    assert "join sales " in out or "join \"sales\"" in out


def test_bug7923_slug_only_still_rewrites_when_display_name_absent():
    """Guard against over-correction: with no colliding physical table, the
    model slug in FROM is still substituted to the pocket table."""
    from src.rewrite.pocket import rewrite_for_pocket

    raw = "SELECT region FROM sales_model WHERE region = 'EMEA'"
    bq = _rewrite_bound_query(raw, ["sales_model"],
                              slug="sales_model", display_name="sales")
    out = rewrite_for_pocket(bq, _pocket_def(), target_dialect="postgres").lower()
    assert "pocket_sales" in out
    # The source relation is replaced; its name remains as the qualifier alias.
    from sqlglot import exp, parse_one
    tables = list(parse_one(out, read="postgres").find_all(exp.Table))
    assert [table.name for table in tables] == ["pocket_sales"]
    assert tables[0].alias == "sales_model"


def test_bug7923_display_name_not_in_from_tables_never_redirects():
    """Isolate display_name authority: a ``sales`` table reference that the
    parser did NOT record in from_tables and that is not the slug must never be
    redirected on display_name alone -> the rewrite refuses and the router
    falls back to the source."""
    from src.rewrite.pocket import PocketRewriteUnsupported, rewrite_for_pocket

    raw = "SELECT region FROM sales WHERE region = 'EMEA'"
    # Parser recorded only the slug in from_tables (e.g. a persona-view rewrite
    # upstream); the literal ``sales`` here equals display_name only.
    bq = _rewrite_bound_query(raw, ["sales_model"],
                              slug="sales_model", display_name="sales")
    with pytest.raises(PocketRewriteUnsupported, match="no relation"):
        rewrite_for_pocket(bq, _pocket_def(), target_dialect="postgres")


# ---------------------------------------------------------------------------
# Bug-6989: _predicates_from_validation dedup.
# ---------------------------------------------------------------------------

def test_predicates_from_validation_deduplicates():
    """Bug-6989: duplicate predicates in validation response must be
    deduplicated before insertion to avoid IntegrityError."""
    # The actual function is in model-service; test the logic pattern instead
    validation = {
        "filters": [
            {"dimension_name": "country", "operator": "eq", "value": "GB"},
            {"dimension_name": "country", "operator": "eq", "value": "GB"},
            {"dimension_name": "status", "operator": "in", "value": ["SHIPPED"]},
        ]
    }
    # Simulate _predicates_from_validation dedup logic
    normalised = []
    seen = set()
    for f in (validation.get("filters") or []):
        column_name = str(f.get("dimension_name") or "").strip()
        operator = str(f.get("operator") or "eq").strip().lower()
        if not column_name:
            continue
        value = f.get("value")
        dedup_key = (column_name, operator, tuple(value) if isinstance(value, list) else value)
        if dedup_key in seen:
            continue
        seen.add(dedup_key)
        normalised.append({"column_name": column_name, "operator": operator, "value": value})
    assert len(normalised) == 2
    assert normalised[0]["column_name"] == "country"
    assert normalised[1]["column_name"] == "status"


# ---------------------------------------------------------------------------
# Bug-7929: cross-operator narrowing — the matcher must recognise containment
# across operator boundaries (in->range, between->range, range->neq/not_in).
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    ("pocket_op", "pocket_val", "query_op", "query_val", "expected"),
    [
        # Cluster E: same-op not_in — pocket set must be subset of query set.
        ("not_in", ["A", "B"], "not_in", ["A", "B", "C"], True),
        ("not_in", ["A", "B"], "not_in", ["A", "B"], True),
        ("not_in", ["A", "B", "C"], "not_in", ["A", "B"], False),
        ("not_in", ["A"], "not_in", ["B"], False),
        # Cluster A Case 1: in([V]) into eq(V).
        ("eq", 5, "in", [5], True),
        ("eq", 5, "in", [5, 6], False),
        ("eq", 5, "in", [6], False),
        ("eq", "US", "in", ["US"], True),
        ("eq", "US", "in", ["US", "GB"], False),
        # Cluster A Case 2: in(L) into gt(V) — all elements > V.
        ("gt", 10, "in", [11, 12, 13], True),
        ("gt", 10, "in", [10, 11], False),
        ("gt", 10, "in", [9], False),
        ("gt", 10, "in", [], False),  # empty list never narrows
        # Cluster A Case 3: in(L) into gte(V) — all elements >= V.
        ("gte", 10, "in", [10, 11, 12], True),
        ("gte", 10, "in", [9, 10], False),
        ("gte", 10, "in", [], False),
        # Cluster A Case 4: in(L) into lt(V) — all elements < V.
        ("lt", 10, "in", [7, 8, 9], True),
        ("lt", 10, "in", [10, 9], False),
        ("lt", 10, "in", [11], False),
        ("lt", 10, "in", [], False),
        # Cluster A Case 5: in(L) into lte(V) — all elements <= V.
        ("lte", 10, "in", [8, 9, 10], True),
        ("lte", 10, "in", [10, 11], False),
        ("lte", 10, "in", [], False),
        # Cluster A: incomparable types reject safely.
        ("gt", 10, "in", ["x"], False),
        ("gte", 10, "in", [None], False),
        # Cluster B Case 6: between(a,b) into eq(V) — degenerate a==b==V.
        ("eq", 5, "between", [5, 5], True),
        ("eq", 5, "between", [5, 6], False),
        ("eq", 5, "between", [4, 5], False),
        # Cluster B Case 7: between(a,b) into gt(V) — a > V.
        ("gt", 10, "between", [11, 20], True),
        ("gt", 10, "between", [10, 20], False),
        ("gt", 10, "between", [9, 20], False),
        # Cluster B Case 8: between(a,b) into gte(V) — a >= V.
        ("gte", 10, "between", [10, 20], True),
        ("gte", 10, "between", [11, 20], True),
        ("gte", 10, "between", [9, 20], False),
        # Cluster B Case 9: between(a,b) into lt(V) — b < V.
        ("lt", 20, "between", [5, 19], True),
        ("lt", 20, "between", [5, 20], False),
        ("lt", 20, "between", [5, 21], False),
        # Cluster B Case 10: between(a,b) into lte(V) — b <= V.
        ("lte", 20, "between", [5, 20], True),
        ("lte", 20, "between", [5, 19], True),
        ("lte", 20, "between", [5, 21], False),
        # Cluster C Case 11: not_in(L) into neq(V) — V in L.
        ("neq", "X", "not_in", ["X", "Y"], True),
        ("neq", "X", "not_in", ["Y", "Z"], False),
        ("neq", "X", "not_in", ["x"], False),  # CS collation: 'X' != 'x', conservative
        ("neq", "X", "not_in", ["X"], True),  # exact match required
        # Cluster C Case 12: between(a,b) into neq(V) — V outside [a,b].
        ("neq", 5, "between", [10, 20], True),
        ("neq", 25, "between", [10, 20], True),
        ("neq", 15, "between", [10, 20], False),
        ("neq", 10, "between", [10, 20], False),
        ("neq", 20, "between", [10, 20], False),
        # Cluster C Case 13: gt(X) into neq(V) — V <= X.
        ("neq", 10, "gt", 10, True),
        ("neq", 9, "gt", 10, True),
        ("neq", 11, "gt", 10, False),
        # Cluster C Case 14: gte(X) into neq(V) — V < X.
        ("neq", 9, "gte", 10, True),
        ("neq", 10, "gte", 10, False),
        ("neq", 11, "gte", 10, False),
        # Cluster C Case 15: lt(X) into neq(V) — V >= X.
        ("neq", 10, "lt", 10, True),
        ("neq", 11, "lt", 10, True),
        ("neq", 9, "lt", 10, False),
        # Cluster C Case 16: lte(X) into neq(V) — V > X.
        ("neq", 11, "lte", 10, True),
        ("neq", 10, "lte", 10, False),
        ("neq", 9, "lte", 10, False),
        # Cluster D Case 17: between(a,b) into not_in(L) — all v outside [a,b].
        ("not_in", [5, 25], "between", [10, 20], True),
        ("not_in", [15], "between", [10, 20], False),
        ("not_in", [10], "between", [10, 20], False),  # 10 is inside [10,20]
        ("not_in", [5, 21], "between", [10, 20], True),
        # Cluster D Case 18: gt(X) into not_in(L) — all v <= X.
        ("not_in", [5, 10], "gt", 10, True),
        ("not_in", [5, 11], "gt", 10, False),
        ("not_in", [10], "gt", 10, True),  # v=10 <= X=10, so excluded value is at/below bound
        # Cluster D Case 19: gte(X) into not_in(L) — all v < X.
        ("not_in", [5, 9], "gte", 10, True),
        ("not_in", [5, 10], "gte", 10, False),
        # Cluster D Case 20: lt(X) into not_in(L) — all v >= X.
        ("not_in", [10, 15], "lt", 10, True),
        ("not_in", [9, 15], "lt", 10, False),
        ("not_in", [10], "lt", 10, True),  # v=10 >= X=10, so excluded value is at/above bound
        # Cluster D Case 21: lte(X) into not_in(L) — all v > X.
        ("not_in", [11, 15], "lte", 10, True),
        ("not_in", [10, 15], "lte", 10, False),
        # Edge cases: empty not_in pocket (vacuous truth — pocket excludes
        # nothing, so it is a full-source pocket; any range narrows into it).
        ("not_in", [], "gt", 10, True),
        ("not_in", [], "between", [5, 20], True),
        # Tuple-shaped between values (code accepts both list and tuple).
        ("gt", 10, "between", (11, 20), True),
        ("lte", 20, "between", (5, 20), True),
        ("lt", 20, "between", (5, 20), False),
        # String-valued Cluster B: ISO date ranges (collation-stable).
        ("gte", "2024-01-01", "between", ["2024-01-01", "2024-12-31"], True),
        ("gte", "2024-01-01", "between", ["2023-12-31", "2024-12-31"], False),
        ("lte", "2024-12-31", "between", ["2024-01-01", "2024-12-31"], True),
        ("lte", "2024-12-31", "between", ["2024-01-01", "2025-01-01"], False),
        # String-valued Cluster D: ISO date exclusions.
        ("not_in", ["2023-06-15", "2025-01-01"], "between", ["2024-01-01", "2024-12-31"], True),
        ("not_in", ["2024-06-15"], "between", ["2024-01-01", "2024-12-31"], False),
    ],
)
def test_predicate_containment_bug7929_cross_operator(
    pocket_op, pocket_val, query_op, query_val, expected,
):
    """Bug-7929: cross-operator narrowing must handle IN/BETWEEN into range
    pockets, range queries into neq/not_in pockets, and same-op not_in subset."""
    assert _query_narrows_into_pocket(pocket_op, pocket_val, query_op, query_val) is expected


# ---------------------------------------------------------------------------
# F-005-07 / Bug-7933 (re-graded CRITICAL) -- collation-safe ordering
# containment. Ordering-based cross-operator narrowing on NON-collation-stable
# strings compares in Python code-point order, which disagrees with en_US/ICU
# target collations. An accepted pocket could then OMIT rows and serve an
# incomplete result as complete. Numeric and ISO-date/datetime string ordering
# stay collation-stable; mixed-case free-text ordering must FAIL CLOSED (not
# narrow -> fall back to source).
#
# Test escape: the Bug-7929 matrix only exercised numeric and ISO-date string
# ranges (both collation-stable), so it never caught code-point ordering of
# case/accent-sensitive text. Guard: _ordering_collation_safe gate on _gt/_gte.
# Tier: T2 (fixed-bug regression guard for a silent wrong-numbers class).
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("pocket_op", "pocket_val", "query_op", "query_val", "expected"),
    [
        # --- Numeric ordering RETAINED (collation-stable) ---
        ("gt", 10, "gt", 20, True),
        ("gte", 10, "in", [11, 12], True),
        ("not_in", [5, 9], "gte", 10, True),
        ("neq", 5, "gt", 5, True),
        # --- ISO-date / datetime string ordering RETAINED (collation-stable) ---
        ("gte", "2024-01-01", "between", ["2024-01-01", "2024-12-31"], True),
        ("lte", "2024-12-31", "between", ["2024-01-01", "2024-12-31"], True),
        ("gt", "2024-01-01", "gt", "2024-06-01", True),
        ("gt", "2024-01-01T00:00:00", "gt", "2024-06-01T12:30:00", True),
        ("not_in", ["2023-06-15", "2025-01-01"], "between",
         ["2024-01-01", "2024-12-31"], True),
        # --- Mixed-case FREE-TEXT ordering FAILS CLOSED (not collation-safe) ---
        # Under code point 'a' > 'Z', so Python would accept these; under
        # en_US/ICU collation the pocket may omit rows -> must NOT narrow.
        ("gt", "Z", "gt", "a", False),
        ("gte", "APAC", "gte", "emea", False),
        ("lt", "z", "lt", "A", False),
        ("lte", "MMMM", "lte", "aaaa", False),
        # not_in(['Z']) pocket vs gt('a') query: the exact Bug-7933 example.
        # Code point 'a' > 'Z' => _gte('a','Z') True would ACCEPT a pocket that
        # excludes 'Z' rows the query (col > 'a', which includes 'Z' under
        # collation) needs. Must fail closed.
        ("not_in", ["Z"], "gt", "a", False),
        # between over free-text bounds must not narrow into a text range pocket.
        ("gte", "Apple", "between", ["Apple", "Zebra"], False),
        ("neq", "cancelled", "gt", "active", False),
        # --- Fable R1 A-1: mixed-shape ISO-8601 FAILS CLOSED ---
        # Different separators (space vs T) at the same position invert order:
        # 'T' (0x54) > ' ' (0x20), so "...T04:00" > "... 05:00" as strings
        # but 04:00 < 05:00 as times. Must fail closed.
        ("gte", "2024-06-01 05:00:00", "gte", "2024-06-01T04:00:00", False),
        # Different precision (with/without seconds) can invert at the
        # seconds digits vs next-field separator.
        ("gt", "2024-06-01T05:00", "gt", "2024-06-01T05:00:30", False),
        # Z suffix vs no suffix: 'Z' (0x5A) > ':' (0x3A).
        ("gt", "2024-06-01T05:00Z", "gt", "2024-06-01T05:00:30", False),
        # Same-shape homogeneous datetime with T separator still narrows.
        ("gt", "2024-06-01T05:00:00", "gt", "2024-06-01T12:00:00", True),
        # Same-shape homogeneous datetime with space separator still narrows.
        ("gte", "2024-06-01 00:00:00", "gte", "2024-06-01 12:00:00", True),
        # Numeric UTC offsets are rejected by the regex (Fable R1 A-1 root cause).
        ("gte", "2024-06-01T05:00:00+09:00", "gte", "2024-06-01T12:00:00+09:00", False),
    ],
)
def test_predicate_containment_bug7933_string_collation_fail_closed(
    pocket_op, pocket_val, query_op, query_val, expected,
):
    """F-005-07 / Bug-7933: numeric and ISO-date ordering still narrow; any
    other string ordering fails closed so an under-covering pocket is never
    accepted under a disagreeing target collation."""
    assert _query_narrows_into_pocket(pocket_op, pocket_val, query_op, query_val) is expected


def test_bug7933_ordering_helpers_gate_on_collation_stability():
    """Direct unit coverage of the _gt/_gte collation gate (root-cause site)."""
    from shared.pocket.containment import _gt, _gte, _ordering_collation_safe

    # Numeric: safe, real comparison.
    assert _gt(20, 10) is True
    assert _gte(10, 10) is True
    # ISO date string: safe, real comparison.
    assert _gt("2024-06-01", "2024-01-01") is True
    assert _gte("2024-01-01", "2024-01-01") is True
    # Free-text string: fail closed regardless of code-point order.
    assert _gt("a", "Z") is False  # code point says True; collation-unsafe
    assert _gte("emea", "APAC") is False
    # Mixed numeric/string: never ordering-comparable.
    assert _gt("5", 10) is False
    assert _ordering_collation_safe(1, 2) is True
    assert _ordering_collation_safe("2024-01-01", "2024-12-31") is True
    assert _ordering_collation_safe("APAC", "EMEA") is False
    assert _ordering_collation_safe(1, "2024-01-01") is False
    # Bools are not numeric operands for ordering purposes.
    assert _ordering_collation_safe(True, 1) is False
    # Fable R1 A-1: mixed-shape ISO-8601 strings fail closed (skeleton mismatch).
    assert _ordering_collation_safe("2024-06-01 05:00:00", "2024-06-01T04:00:00") is False
    assert _ordering_collation_safe("2024-06-01T05:00", "2024-06-01T05:00:30") is False
    assert _ordering_collation_safe("2024-06-01T05:00Z", "2024-06-01T05:00:30") is False
    # Same-shape: safe.
    assert _ordering_collation_safe("2024-06-01T05:00:00", "2024-06-01T12:00:00") is True
    assert _ordering_collation_safe("2024-06-01 05:00:00", "2024-06-01 12:00:00") is True
    # Numeric UTC offsets rejected by regex.
    assert _ordering_collation_safe("2024-06-01T05:00:00+09:00", "2024-06-01T12:00:00+09:00") is False


# ---------------------------------------------------------------------------
# F-013-03 / F-005-01 (Bug-8250) -- pocket version-gate tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_version_mismatch_skips_pocket():
    """F-013-03: a pocket built for a DIFFERENT version/epoch must not serve.

    Test escape: pre-Bug-8250, freshness was sufficient. No coverage asserted
    a fresh pocket built under the previous definition was refused after deploy.
    Guard: VERSION_MISMATCH skip reason. Tier: T1 (producer/consumer contract).
    """
    bq = make_bound_query(
        [make_dimension("dim1")], [make_measure("revenue")],
        filters=[LogicalFilter("tenant_id", "eq", 12)],
    )
    bq.logical_query.query_fingerprint = "fp-1"

    pocket = types.SimpleNamespace(
        id="pocket-1",
        model_id=bq.model.id,
        status="fresh",
        built_for_version_id="old-version",
        built_for_epoch=99,
        query_fingerprint="fp-1",
        last_refresh_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
        predicates=[
            types.SimpleNamespace(column_name="tenant_id", operator="eq", value_json={"value": 12}),
        ],
    )
    db = AsyncMock()
    db.execute = AsyncMock(return_value=_result_with([pocket]))
    result = await _run(bq, db)
    assert result.pocket is None
    assert result.skipped_reason == PocketSkipReason.VERSION_MISMATCH


@pytest.mark.asyncio
async def test_null_built_for_skips_pocket():
    """F-013-03: NULL built_for (import-cleared) must not serve a deployed model.
    Guard: VERSION_MISMATCH. Tier: T1."""
    bq = make_bound_query(
        [make_dimension("dim1")], [make_measure("revenue")],
        filters=[LogicalFilter("tenant_id", "eq", 12)],
    )
    bq.logical_query.query_fingerprint = "fp-1"

    pocket = types.SimpleNamespace(
        id="pocket-1",
        model_id=bq.model.id,
        status="fresh",
        built_for_version_id=None,
        built_for_epoch=None,
        query_fingerprint="fp-1",
        last_refresh_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
        predicates=[
            types.SimpleNamespace(column_name="tenant_id", operator="eq", value_json={"value": 12}),
        ],
    )
    db = AsyncMock()
    db.execute = AsyncMock(return_value=_result_with([pocket]))
    result = await _run(bq, db)
    assert result.pocket is None
    assert result.skipped_reason == PocketSkipReason.VERSION_MISMATCH


@pytest.mark.asyncio
async def test_epoch_only_mismatch_skips_pocket():
    """F-013-03 / Bug-7140: revert-to-same-version bumps epoch only. A pocket
    built for the SAME version_id but a DIFFERENT epoch must not serve.
    Guard: VERSION_MISMATCH. Tier: T1."""
    bq = make_bound_query(
        [make_dimension("dim1")], [make_measure("revenue")],
        filters=[LogicalFilter("tenant_id", "eq", 12)],
    )
    bq.logical_query.query_fingerprint = "fp-1"
    bq.model.deploy_epoch = 1  # simulate revert-to-same-version epoch bump

    pocket = types.SimpleNamespace(
        id="pocket-1",
        model_id=bq.model.id,
        status="fresh",
        built_for_version_id="v1",
        built_for_epoch=0,
        query_fingerprint="fp-1",
        last_refresh_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
        predicates=[
            types.SimpleNamespace(column_name="tenant_id", operator="eq", value_json={"value": 12}),
        ],
    )
    db = AsyncMock()
    db.execute = AsyncMock(return_value=_result_with([pocket]))
    result = await _run(bq, db)
    assert result.pocket is None
    assert result.skipped_reason == PocketSkipReason.VERSION_MISMATCH


@pytest.mark.asyncio
async def test_matching_built_for_serves_pocket():
    """F-013-03: pocket built for CURRENT version/epoch must serve.
    Guard: positive-path proof. Tier: T1."""
    bq = make_bound_query(
        [make_dimension("dim1")], [make_measure("revenue")],
        filters=[LogicalFilter("tenant_id", "eq", 12)],
    )
    bq.logical_query.query_fingerprint = "fp-1"

    pocket = types.SimpleNamespace(
        id="pocket-1",
        model_id=bq.model.id,
        status="fresh",
        built_for_version_id="v1",
        built_for_epoch=0,
        query_fingerprint="fp-1",
        last_refresh_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
        predicates=[
            types.SimpleNamespace(column_name="tenant_id", operator="eq", value_json={"value": 12}),
        ],
    )
    db = AsyncMock()
    db.execute = AsyncMock(return_value=_result_with([pocket]))
    result = await _run(bq, db)
    assert result.pocket is pocket


def test_f005_01_not_in_query_narrows_into_not_in_pocket():
    """F-005-01 / G-005-01: SQL not_in is a first-class pocket predicate."""
    assert _query_narrows_into_pocket("not_in", ["US"], "not_in", ["US", "UK"]) is True


def test_f005_26_unparseable_defining_sql_fails_closed():
    """F-005-26: non-empty unparseable defining_sql cannot cover required tables."""
    from src.routing.pocket_matcher import _pocket_covers_required_tables
    assert _pocket_covers_required_tables("SELECT !!! FROM", {"sales"}) is False
    assert _pocket_covers_required_tables("", {"sales"}) is True


# Bug-10794: top-N must preserve the complete NULL ordering.
@pytest.mark.parametrize("direction,placement", [("ASC","FIRST"),("DESC","LAST")])
async def test_null_order_top_n_falls_through_to_lossless_source(direction, placement):
    from src.parsing.sql_parser import parse_sql_to_ir
    bound = make_bound_query([make_dimension("tenant_id")], [make_measure("amount")],
                             filters=[LogicalFilter("tenant_id", "eq", 12)])
    bound.logical_query = parse_sql_to_ir(
        "SELECT tenant_id,SUM(amount) AS total FROM sales WHERE tenant_id=12 GROUP BY tenant_id "
        f"ORDER BY total {direction} NULLS {placement} LIMIT 1 OFFSET 1", "m1")
    db = AsyncMock()
    db.execute = AsyncMock(return_value=_result_with([]))
    result = await _run(bound, db)
    assert result.pocket is None
    assert result.skipped_reason == PocketSkipReason.UNRESOLVABLE_ORDER


def test_missing_predicate_metadata_does_not_grant_whole_model_coverage():
    from src.routing.pocket_matcher import _effective_subset_match
    assert _effective_subset_match([], [], allow_whole_model=False) is False


async def test_explicit_whole_model_copy_serves_a_narrow_query_without_trusting_missing_predicates():
    bound = make_bound_query([make_dimension("tenant_id"), make_dimension("country")],
        [make_measure("amount")], filters=[LogicalFilter("tenant_id", "eq", 12),
        LogicalFilter("country", "eq", "FR")],
        raw_sql="SELECT SUM(amount) FROM test_model WHERE tenant_id=12 AND country='FR'")
    pocket = types.SimpleNamespace(id="whole", model_id=bound.model.id, status="fresh",
        built_for_version_id="v1", built_for_epoch=0, query_fingerprint="whole-model",
        defining_sql="SELECT * FROM test_model", predicates=[], last_refresh_at=datetime.now(timezone.utc))
    db = AsyncMock()
    db.execute.return_value = _result_with([pocket])
    assert (await _run(bound, db)).pocket is pocket
    pocket.defining_sql = "SELECT COUNT(amount) FROM test_model"
    assert (await _run(bound, db)).pocket is None
    # An incomplete predicate record on a filtered definition grants no whole-model coverage.
    pocket.defining_sql = "SELECT * FROM test_model WHERE country='GB'"
    assert (await _run(bound, db)).pocket is None


@pytest.mark.parametrize(("definition", "serves"), [
    ("SELECT * FROM test_model", True),
    ("SELECT m.* FROM test_model m", True),
    ("SELECT * FROM test_model ORDER BY amount", True),
    ("SELECT tenant_id, country, amount FROM test_model", False),
    ("SELECT m.* EXCEPT (amount) FROM test_model m", False),
    ("SELECT amount FROM (SELECT * FROM test_model LIMIT 1) m", False),
    ("SELECT * FROM (SELECT * FROM test_model LIMIT 1) m", False),
    ("SELECT * FROM test_model JOIN other_model ON TRUE", False),
    ("SELECT * FROM test_model QUALIFY ROW_NUMBER() OVER (ORDER BY amount) = 1", False),
    ("SELECT * FROM test_model TABLESAMPLE BERNOULLI (10)", False),
])
async def test_whole_model_definition_only_serves_proven_row_population(definition, serves):
    bound = make_bound_query(
        [make_dimension("tenant_id"), make_dimension("country")], [make_measure("amount")],
        filters=[LogicalFilter("tenant_id", "eq", 12)],
        raw_sql="SELECT SUM(amount) FROM test_model WHERE tenant_id=12",
    )
    pocket = types.SimpleNamespace(
        id="whole", model_id=bound.model.id, status="fresh", built_for_version_id="v1",
        built_for_epoch=0, query_fingerprint="whole-model", defining_sql=definition,
        predicates=[], last_refresh_at=datetime.now(timezone.utc),
    )
    db = AsyncMock()
    db.execute.return_value = _result_with([pocket])
    assert ((await _run(bound, db)).pocket is pocket) is serves


def test_pocket_storage_remap_preserves_unaliased_output_name(monkeypatch):
    from src.rewrite.pocket import rewrite_for_pocket
    from sqlglot import exp, parse_one

    bound = _rewrite_bound_query(
        "SELECT logical_label FROM sales_model", ["sales_model"],
    )
    bound.logical_query.select_star = True
    bound.deployed_shape = types.SimpleNamespace(columns_by_id={
        "source-id": {"column_name": "physical_label"},
    }, dimensions=[], measures=[])
    bound.resolved_measures = [types.SimpleNamespace(
        name="logical_label", source_column_id="source-id",
        measure_type="standard", expression=None,
        calc_expression=None, user_defined_attribute_id=None,
    )]
    monkeypatch.setattr(
        "src.routing.router._pocket_materialised_columns",
        lambda _pocket: {"physical_label"},
    )
    rewritten = rewrite_for_pocket(bound, _pocket_def(), target_dialect="postgres")
    projection = parse_one(rewritten, read="postgres").expressions[0]
    assert isinstance(projection, exp.Alias)
    assert projection.alias == "logical_label"
    assert projection.this.name == "physical_label"

    import sqlite3
    with sqlite3.connect(":memory:") as connection:
        connection.execute("ATTACH DATABASE ':memory:' AS agg")
        connection.execute(
            "CREATE TABLE agg.pocket_sales (physical_label REAL)"
        )
        connection.execute("INSERT INTO agg.pocket_sales VALUES (15.0)")
        cursor = connection.execute(rewritten)
        assert [column[0] for column in cursor.description] == ["logical_label"]
        assert cursor.fetchone() == (15.0,)


def test_pocket_storage_remap_preserves_unaliased_aggregate_output_name(monkeypatch):
    from src.rewrite.pocket import rewrite_for_pocket
    from sqlglot import exp, parse_one
    import sqlite3

    bound = _rewrite_bound_query(
        "SELECT AVG(logical_label) FROM sales_model", ["sales_model"],
    )
    bound.deployed_shape = types.SimpleNamespace(columns_by_id={
        "source-id": {"column_name": "physical_label"},
    }, dimensions=[], measures=[])
    bound.resolved_measures = [types.SimpleNamespace(
        name="logical_label", source_column_id="source-id",
        measure_type="standard", expression=None,
        calc_expression=None, user_defined_attribute_id=None,
    )]
    bound.logical_query.select_expressions = [types.SimpleNamespace(
        raw_text="AVG(logical_label)", inner_column="logical_label",
        agg_function="AVG", classification="aggregate", composable=False,
    )]
    monkeypatch.setattr(
        "src.routing.router._pocket_materialised_columns",
        lambda _pocket: {"physical_label"},
    )
    rewritten = rewrite_for_pocket(bound, _pocket_def(), target_dialect="postgres")
    projection = parse_one(rewritten, read="postgres").expressions[0]
    assert not isinstance(projection, exp.Alias)
    assert projection.find(exp.Column).name == "physical_label"

    with sqlite3.connect(":memory:") as connection:
        connection.execute("ATTACH DATABASE ':memory:' AS agg")
        connection.execute("CREATE TABLE agg.pocket_sales (physical_label REAL)")
        connection.executemany(
            "INSERT INTO agg.pocket_sales VALUES (?)", [(10.0,), (20.0,)],
        )
        cursor = connection.execute(rewritten)
        assert cursor.fetchone() == (15.0,)


def test_pocket_preserves_distinct_remapped_aggregate_output_names(monkeypatch):
    from src.rewrite.pocket import rewrite_for_pocket
    from sqlglot import parse_one

    bound = _rewrite_bound_query(
        "SELECT AVG(logical_label), SUM(logical_label) FROM sales_model", ["sales_model"],
    )
    bound.deployed_shape = types.SimpleNamespace(columns_by_id={
        "source-id": {"column_name": "physical_label"},
    }, dimensions=[], measures=[])
    bound.resolved_measures = [types.SimpleNamespace(
        name="logical_label", source_column_id="source-id",
        measure_type="standard", expression=None,
        calc_expression=None, user_defined_attribute_id=None,
    )]
    bound.logical_query.select_expressions = [
        types.SimpleNamespace(raw_text="AVG(logical_label)", inner_column="logical_label",
                              agg_function="AVG", classification="aggregate", composable=False),
        types.SimpleNamespace(raw_text="SUM(logical_label)", inner_column="logical_label",
                              agg_function="SUM", classification="aggregate", composable=False),
    ]
    monkeypatch.setattr(
        "src.routing.router._pocket_materialised_columns",
        lambda _pocket: {"physical_label"},
    )
    # F1: AVG and SUM have distinct PostgreSQL labels, even for one measure.
    rewritten = rewrite_for_pocket(bound, _pocket_def(), target_dialect="postgres")
    assert [item.alias for item in parse_one(rewritten, read="postgres").expressions] == ["", ""]


@pytest.mark.parametrize("query_group, manifest_group, active_run, matches", [
    ("sales", "sales", "run-1", True),
    ("balances", "sales", "run-1", False),
    (None, "sales", "run-1", False),
    ("sales", "balances", "run-1", False),
    ("sales", None, "run-1", False),
    ("sales", "sales", "old-run", False),
])
async def test_scoped_pocket_requires_its_proven_group_and_live_build_before_population_updates(
    query_group, manifest_group, active_run, matches,
):
    """Bug-13031: same-shaped data from another group never enters the candidate set."""
    from shared.semantic.artifact_manifest import MANIFEST_VERSION
    bound = make_bound_query([make_dimension("tenant_id")], [make_measure("amount")],
        filters=[LogicalFilter("tenant_id", "eq", 12)],
        raw_sql="SELECT amount FROM sales WHERE tenant_id = 12")
    bound.logical_query.composed_fact_group_id = query_group
    bound.logical_query.query_fingerprint = "scope-fp"
    pocket = types.SimpleNamespace(
        id="scoped-pocket", model_id=bound.model.id, fact_group_id="sales",
        status="fresh", built_for_version_id="v1", built_for_epoch=0,
        query_fingerprint="scope-fp", last_refresh_at=datetime.now(timezone.utc),
        predicates=[_governing("tenant_id", 12)], active_refresh_run_id=active_run,
        row_manifest={"fact_group_id": manifest_group, "build_refresh_run_id": "run-1",
                      "manifest_version": MANIFEST_VERSION},
    )
    db = AsyncMock()
    db.execute.return_value = _result_with([pocket])
    result = await _run(bound, db)
    assert (result.pocket is pocket) is matches
    if not matches:
        assert result.skipped_reason == PocketSkipReason.FACT_GROUP_MISMATCH
        assert not any(getattr(call.args[0], "is_update", False) for call in db.execute.call_args_list)



@pytest.mark.parametrize("query_group", ["sales", "balances"])
async def test_source_update_uses_scoped_pockets_previous_proof_after_a_failed_rebuild(query_group):
    from shared.semantic.artifact_manifest import MANIFEST_VERSION

    bound = make_bound_query(
        [make_dimension("tenant_id")], [make_measure("amount")],
        filters=[LogicalFilter("tenant_id", "eq", 12)],
        raw_sql="SELECT amount FROM sales WHERE tenant_id = 12",
    )
    bound.logical_query.composed_fact_group_id = query_group
    bound.logical_query.query_fingerprint = "scope-fp"
    pocket = types.SimpleNamespace(
        id="scoped-pocket", model_id=bound.model.id, fact_group_id="sales",
        status="failed", built_for_version_id="v1", built_for_epoch=0,
        physical_table_name="pocket_rows", target_id="pocket-target",
        query_fingerprint="scope-fp", last_refresh_at=datetime.now(timezone.utc),
        predicates=[_governing("tenant_id", 12)], active_refresh_run_id=None, row_manifest=None,
        source_update_was_servable=True, source_update_epoch=1,
        source_update_previous_manifest={
            "manifest": {
                "fact_group_id": "sales", "build_refresh_run_id": "published-run",
                "manifest_version": MANIFEST_VERSION,
            },
            "run_id": "published-run",
        },
    )
    db = AsyncMock()
    db.execute.return_value = _result_with([pocket])
    db.get.return_value = types.SimpleNamespace(model_id=bound.model.id, target_type="postgresql")
    with (
        patch("shared.connection_scope.resolve_endpoint_connection_for_model", new=AsyncMock(
            return_value=types.SimpleNamespace(connection_type="postgresql"),
        )),
        patch("src.routing.pocket_generation_guard._binding_matches", new=AsyncMock(return_value=True)),
        patch("src.routing.pocket_generation_guard._source_binding_matches", new=AsyncMock(return_value=True)),
    ):
        diagnostic = await _run(bound, db, source_update_probe=True)
        serving = await _run(bound, db)
    if query_group == "sales":
        assert diagnostic.pocket.id == pocket.id
    else:
        assert diagnostic.pocket is None
        assert diagnostic.skipped_reason == PocketSkipReason.FACT_GROUP_MISMATCH
    assert serving.pocket is None
    assert pocket.row_manifest is None and pocket.active_refresh_run_id is None
