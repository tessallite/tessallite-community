"""
Unit tests for aggregate CRUD routes.

Key behaviours tested:
  1. Create aggregate — success, 201 returned.
  2. Cap enforcement — when at max_aggregates, lowest-hit-rate active aggregate
     is retired before the new one is inserted.
  3. List / get / delete aggregates.
"""
from __future__ import annotations

import types
import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from shared.tests.scoped_records import scoped_scalar
from .result_fakes import FakeScalarResult

from .conftest import (
    TEST_AGG_ID,
    TEST_MODEL_ID,
    TEST_PROJECT_ID,
    NOW,
    audit_records,
    client,
    make_mock_db,
    make_aggregate,
    make_model,
    async_gen_from,
)

pytestmark = pytest.mark.unit

PREFIX = f"/api/v1/projects/{TEST_PROJECT_ID}/models/{TEST_MODEL_ID}/aggregates"
TARGET_ID = uuid.uuid4()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

class _ScalarResult:
    """Stand-in for a SQLAlchemy ``Result``.

    Supports ``.scalars().all()``, ``.scalar_one()`` and
    ``.scalar_one_or_none()`` so the same instance can serve both the
    list-style queries (aggregate listing, dimension/measure loading)
    and the scalar count queries that feed cap enforcement.
    """

    def __init__(self, items):
        self._items = items

    def scalars(self):
        return FakeScalarResult(self._items)

    def all(self):
        return self._items

    def scalar_one(self):
        return self._items[0] if self._items else 0

    def scalar_one_or_none(self):
        return self._items[0] if self._items else None

    def one_or_none(self):
        # ``_scope._lookup_scoped`` calls ``.scalars().one_or_none()``.
        return self._items[0] if self._items else None


_EMPTY_RESULT = _ScalarResult([])


def _stub_layout():
    """Minimal ``ResolvedAggregateLayout`` for tests that patch the
    grain resolver out of the create path. Both lists empty so the
    handler's AggregateColumn insertion loop also no-ops."""
    from shared.semantic.grain_resolver import ResolvedAggregateLayout

    return ResolvedAggregateLayout(grain_cols=[], measure_cols=[])


def _make_execute_script(*results):
    """Return an ``AsyncMock`` whose ``side_effect`` yields each result
    in order and falls back to an empty result once exhausted. Lets
    individual tests declare only the queries whose output they care
    about without worrying that route-handler helpers (resolver,
    redundant-partner scan, ``_get_measure_names``) issue additional
    queries after the tested path."""
    iterator = iter(list(results))

    async def _side(*_a, **_kw):
        try:
            return next(iterator)
        except StopIteration:
            return _EMPTY_RESULT

    return AsyncMock(side_effect=_side)


def _owned_target_result():
    """The row the Bug-8026 ``target_id`` ownership guard resolves.

    ``create_aggregate`` now proves the body's ``target_id`` names a DataTarget
    inside the path project+model (``_scope.ensure_ref_in_model``) before it
    does anything else, so that SELECT is the FIRST statement every create test
    issues. Returning a row here is fixture setup, not a relaxed assertion: the
    denial behaviour is asserted by its own tests below and against real
    Postgres in ``tests/integration/test_body_fk_route_adoption_db.py``.
    """
    return _ScalarResult([
        types.SimpleNamespace(id=TARGET_ID, model_id=TEST_MODEL_ID)
    ])


def _make_create_script(
    *cap_results,
    dims=None,
    measures=None,
    tables=None,
    columns=None,
    udas=None,
    joins=None,
):
    """Statement-aware create-path fixture.

    Bug-8939 moved cap selection after all request validation.  Keying fixture
    rows to the queried domain instead of positional call order keeps the tests
    faithful to that contract and ensures a future unsafe reorder cannot be
    hidden by reshuffling mock results.
    """
    cap_iter = iter(cap_results)
    by_table = {
        "dimensions": _ScalarResult(dims or []),
        "measures": _ScalarResult(measures or []),
        "model_tables": _ScalarResult(tables or []),
        "model_columns": _ScalarResult(columns or []),
        "user_defined_attributes": _ScalarResult(udas or []),
        "joins": _ScalarResult(joins or []),
    }

    async def _side(stmt, *_args, **_kwargs):
        sql = str(stmt)
        if "data_targets" in sql:
            return _owned_target_result()
        for table, result in by_table.items():
            if f"FROM {table}" in sql:
                return result
        if "aggregate_definitions" in sql:
            try:
                return next(cap_iter)
            except StopIteration:
                return _EMPTY_RESULT
        return _EMPTY_RESULT

    return AsyncMock(side_effect=_side)


def _agg_body():
    return {
        "target_id": str(TARGET_ID),
        "physical_table_name": "agg_test_001",
        "grain": ["country"],
        "creation_reason": "manual",
        "include_quantiles": False,
    }


def test_aggregate_response_includes_predictive_validation_timestamp():
    """F-010-18: the API response must carry ``predictive_validated_at`` so the
    Model Health card can show a "Validated" badge on predictive aggregates that
    the feedback sweep has confirmed against real query traffic."""
    from shared.schemas.domains.aggregates_security import AggregateDefinitionResponse

    validated_at = NOW
    agg = make_aggregate(creation_reason="predictive")
    agg.predictive_validated_at = validated_at

    resp = AggregateDefinitionResponse.model_validate(agg)

    assert resp.creation_reason == "predictive"
    assert resp.predictive_validated_at == validated_at


# ---------------------------------------------------------------------------
# Create aggregate — happy path
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_create_aggregate_success(client):
    model = make_model(max_aggregates=50)
    agg = make_aggregate()
    mock_db = make_mock_db()

    # Validation collections are empty; cap count is 0 (below the limit).
    mock_db.get = AsyncMock(return_value=model)
    # count query returns 0 (below cap); subsequent queries issued by the
    # resolver + redundant-partner + _get_measure_names helpers return
    # empty results so the handler completes its happy path.
    mock_db.execute = _make_create_script(_ScalarResult([0]))

    async def _refresh(obj):
        obj.id = agg.id
        obj.model_id = TEST_MODEL_ID
        obj.source_row_count = None
        obj.agg_row_count = None
        obj.estimated_hit_rate = None
        obj.created_at = NOW
        obj.updated_at = NOW
        obj.last_refreshed_at = None
        obj.retired_at = None
        obj.target_schema = "public"

    mock_db.refresh = _refresh

    with (
        patch("src.api.aggregates.get_tenant_db", async_gen_from(mock_db)),
        patch(
            "src.api.aggregates.resolve_aggregate_layout",
            return_value=_stub_layout(),
        ),
        patch(
            "src.api.aggregates.compute_redundant_partners",
            return_value={},
        ),
    ):
        resp = await client.post(PREFIX, json=_agg_body())

    assert resp.status_code == 201
    data = resp.json()
    # Bug-10662: a new summary table is pending until its first build.
    assert data["status"] == "pending"
    assert data["grain"] == ["country"]


def _connections(source_type: str, *, same_db: bool):
    """Patch the source/target connection lookups the quantile build rule reads
    (Bug-12150), leaving the rule itself real."""
    from contextlib import ExitStack

    source = types.SimpleNamespace(id=uuid.uuid4(), connection_type=source_type)
    target = source if same_db else types.SimpleNamespace(
        id=uuid.uuid4(), connection_type="postgresql",
    )
    stack = ExitStack()
    stack.enter_context(patch(
        "shared.aggregate_connection.resolve_source_connection",
        AsyncMock(return_value=source),
    ))
    stack.enter_context(patch(
        "shared.connection_scope.resolve_endpoint_connection_for_model",
        AsyncMock(return_value=target),
    ))
    return stack


# Bug-12150: coverage follows the build gate (Bug-7068). Same-database, the
# median is built only on an engine with an exact aggregate percentile;
# cross-database, only from a source whose PERCENTILE_CONT stays exact on any
# target (postgres family).
_QUANTILE_BUILD_CASES = [
    ("postgresql", True, {"p50"}),
    ("hadoop_spark", True, {"p50"}),
    ("bigquery", True, set()),
    ("sqlserver", True, set()),
    ("snowflake", True, set()),
    ("postgresql", False, {"p50"}),
    ("redshift", False, {"p50"}),
    ("hadoop_spark", False, set()),
    ("bigquery", False, set()),
    ("snowflake", False, set()),
    ("sqlserver", False, set()),
]


@pytest.mark.asyncio
@pytest.mark.parametrize("source_type, same_db, expected", _QUANTILE_BUILD_CASES)
async def test_create_aggregate_quantiles_registers_only_routable_median(
    client, source_type, same_db, expected,
):
    """Bug-5891 (DEC-PERCENTILE): creating an aggregate with include_quantiles
    must register ONLY the routable p50 coverage row for each numeric measure —
    never the non-median percentiles (p90/p95/p99/...), which SQL routing cannot
    reach and would materialise into dead columns. Bug-12150: and only when the
    source and target engines build the median column at all."""
    from shared.db.models import AggregateColumn
    from shared.semantic.grain_resolver import (
        ResolvedAggregateLayout,
        ResolvedMeasureCol,
    )

    model = make_model(max_aggregates=50)
    agg = make_aggregate()
    mock_db = make_mock_db()
    mock_db.get = AsyncMock(
        side_effect=lambda cls, _id: (
            types.SimpleNamespace(id=TARGET_ID, model_id=TEST_MODEL_ID)
            if cls.__name__ == "DataTarget"
            else model
        )
    )
    mock_db.execute = _make_create_script(_ScalarResult([0]))

    async def _refresh(obj):
        obj.id = agg.id
        obj.model_id = TEST_MODEL_ID
        obj.source_row_count = None
        obj.agg_row_count = None
        obj.estimated_hit_rate = None
        obj.created_at = NOW
        obj.updated_at = NOW
        obj.last_refreshed_at = None
        obj.retired_at = None
        obj.status = "fresh"
        obj.target_schema = "public"

    mock_db.refresh = _refresh

    measure_col = ResolvedMeasureCol(
        measure_id=uuid.uuid4(),
        measure_name="revenue",
        stat_type="sum",
        aggregation_function="sum",
        source_table_id=uuid.uuid4(),
        source_column_name="amount",
        physical_col_name="revenue__sum",
    )
    layout = ResolvedAggregateLayout(grain_cols=[], measure_cols=[measure_col])

    body = _agg_body()
    body["include_quantiles"] = True

    with (
        patch("src.api.aggregates.get_tenant_db", async_gen_from(mock_db)),
        patch("src.api.aggregates.resolve_aggregate_layout", return_value=layout),
        patch("src.api.aggregates.compute_redundant_partners", return_value={}),
        patch("shared.config.resolver.get_setting", new=AsyncMock(return_value="off")),
        _connections(source_type, same_db=same_db),
    ):
        resp = await client.post(PREFIX, json=body)

    assert resp.status_code == 201

    quantile_stats = {
        obj.stat_type
        for (call_args, _kw) in [(c.args, c.kwargs) for c in mock_db.add.call_args_list]
        for obj in call_args
        if isinstance(obj, AggregateColumn) and (obj.stat_type or "").startswith("p")
    }
    # The routable median is registered when the build makes it; nothing else.
    assert quantile_stats == expected
    for dead in ("p01", "p05", "p10", "p25", "p75", "p90", "p95", "p99"):
        assert dead not in quantile_stats


# ---------------------------------------------------------------------------
# Bug-1091 — non-materialisable variant measures rejected at creation
# ---------------------------------------------------------------------------

def _make_variant_measure(name: str, variant_kind: str):
    return types.SimpleNamespace(
        id=uuid.uuid4(),
        name=name,
        model_id=TEST_MODEL_ID,
        default_agg="sum",
        is_additive=True,
        variant_kind=variant_kind,
        variant_of_measure_id=str(uuid.uuid4()),
        variant_n=None,
        measure_type="standard",
        calc_agg_mode=None,
        source_column_id=None,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("name, kind", [("revenue_ytd", "ytd"), ("revenue_lag1", "lag")])
async def test_create_aggregate_rejects_a_time_comparison(client, name, kind):
    """Bug-1091, Bug-11016: no time comparison is stored in an aggregate (it is
    calculated from the model's periods when the report is read), whatever
    its kind. The API rejects it with 400 and says what to do, rather than
    registering columns nothing would build or read."""
    model = make_model(max_aggregates=50)
    variant = _make_variant_measure(name, kind)
    mock_db = make_mock_db()
    mock_db.get = AsyncMock(return_value=model)
    # Validation resolves the variant before cap selection is reached.
    mock_db.execute = _make_create_script(dims=[], measures=[variant])

    body = _agg_body()
    body["grain"] = ["month"]
    body["measure_names"] = [name]

    with (
        patch("src.api.aggregates.get_tenant_db", async_gen_from(mock_db)),
        patch("src.api.aggregates.compute_redundant_partners", return_value={}),
    ):
        resp = await client.post(PREFIX, json=body)

    assert resp.status_code == 400
    detail = resp.json()["detail"]
    assert name in detail and "cannot be stored in an aggregate" in detail
    assert "base measure" in detail


# ---------------------------------------------------------------------------
# PATCH — extra fields rejected (Bug-089)
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_patch_aggregate_with_grain_returns_422(client):
    """AggregateDefinitionUpdate has extra='forbid'. Sending 'grain'
    in a PATCH body must trigger Pydantic validation error → 422."""
    agg = make_aggregate()
    model = make_model()
    mock_db = make_mock_db()
    mock_db.get = AsyncMock(return_value=model)

    with patch("src.api.aggregates.get_tenant_db", async_gen_from(mock_db)):
        resp = await client.patch(
            f"{PREFIX}/{agg.id}",
            json={"grain": ["region"]},
        )

    assert resp.status_code == 422, resp.text


@pytest.mark.parametrize("bad_status", ["banana", None])
@pytest.mark.asyncio
async def test_patch_aggregate_invalid_status_returns_422(client, bad_status):
    """Bug-6549: AggregateDefinition.status is a controlled lifecycle enum.
    An unknown value ("banana") or an explicit null must fail closed with 422 —
    never persist a NOT NULL 500 or an unroutable free-string status that
    silently pulls the aggregate out of every status-driven routing path."""
    agg = make_aggregate()
    model = make_model()
    mock_db = make_mock_db()
    # db.get is called for the Model then the AggregateDefinition; an explicit
    # null passes schema parse and reaches the endpoint body, so both lookups
    # must resolve before the status guard rejects it.
    mock_db.get = AsyncMock(side_effect=[model, agg])

    with patch("src.api.aggregates.get_tenant_db", async_gen_from(mock_db)):
        resp = await client.patch(
            f"{PREFIX}/{agg.id}",
            json={"status": bad_status},
        )

    assert resp.status_code == 422, resp.text


@pytest.mark.parametrize(("current_status", "requested_status", "reason"), [
    ("pending", "fresh", "pending"),
    ("invalid", "fresh", "invalid"),
    ("awaiting_review", "disabled", "Approve or retire"),
    ("retired", "disabled", "retired aggregate"),
    ("retired", "fresh", "retired aggregate"),
])
@pytest.mark.asyncio
async def test_patch_rejects_lifecycle_transitions_that_skip_required_checks(
    client, current_status, requested_status, reason,
):
    """Bug-7903, Bug-17847: status edits respect refresh, approval and retirement."""
    agg = make_aggregate(status=current_status)
    model = make_model()
    mock_db = make_mock_db()
    mock_db.get = AsyncMock(side_effect=[model, agg])

    with patch("src.api.aggregates.get_tenant_db", async_gen_from(mock_db)):
        resp = await client.patch(
            f"{PREFIX}/{agg.id}",
            json={"status": requested_status},
        )

    assert resp.status_code == 409, resp.text
    assert reason in resp.text
    assert agg.status == current_status
    mock_db.commit.assert_not_awaited()


# ---------------------------------------------------------------------------
# PATCH — disabled->active flips refresh policy (Bug-6170 enable-path)
# ---------------------------------------------------------------------------

@pytest.fixture
def db_with_available_build_lock():
    """Model PostgreSQL granting the lock when no build is in progress."""
    db = make_mock_db()
    _scoped = scoped_scalar(db, default=None)

    async def _scalar(statement):
        if "pg_try_advisory_xact_lock" in str(statement):
            return True
        return await _scoped(statement)

    db.scalar = AsyncMock(side_effect=_scalar)
    return db


@pytest.mark.asyncio
@pytest.mark.parametrize(("previous_status", "committed_status"), [
    ("disabled", "disabled"),
    ("awaiting_review", "awaiting_review"),
    ("awaiting_review", "retired"),
])
async def test_enabling_an_aggregate_enables_its_first_refresh(
    client, db_with_available_build_lock, previous_status, committed_status,
):
    """Bug-6170: when an aggregate transitions disabled->active via PATCH,
    its AggregateRefreshPolicy.is_enabled must be set to True and the
    aggregate's is_stale must be set to True so the scheduler picks it up
    for its first build.  Without this, an AI aggregate enabled via the UI
    stays permanently unscheduled."""
    from shared.db.models import Model

    model = make_model()
    agg = make_aggregate(status=previous_status)
    agg.is_stale = False
    agg.include_stats = False
    agg.include_quantiles = False

    # A waiting or disabled aggregate can already have an inactive policy.
    policy = types.SimpleNamespace(
        id=uuid.uuid4(),
        aggregate_definition_id=agg.id,
        refresh_mode="scheduled",
        cron_expression="0 * * * *",
        is_enabled=False,
    )

    mock_db = db_with_available_build_lock

    async def _get(cls, _id):
        return model if cls is Model else agg
    mock_db.get = AsyncMock(side_effect=_get)

    # The disabled->active path queries for the AggregateRefreshPolicy row.
    # Subsequent queries (_get_measure_names, _get_ai_rationale) fall through
    # to the empty default.
    results = [_ScalarResult([policy])]
    if previous_status == "awaiting_review":
        committed = agg if committed_status == previous_status else make_aggregate(
            agg_id=agg.id, status=committed_status,
        )
        results.insert(0, _ScalarResult([committed]))
    mock_db.execute = _make_execute_script(*results)

    with (
        patch("src.api.aggregates.get_tenant_db", async_gen_from(mock_db)),
        patch("src.api.aggregates.acquire_model_definition_lock", new_callable=AsyncMock),
        patch("shared.semantic.model_validator.validate_aggregate", new_callable=AsyncMock, return_value=None),
        # Cap admission on enable has its own test (Bug-7113).
        patch("src.api.aggregates._enforce_max_aggregates", new_callable=AsyncMock, return_value=[]),
        patch("src.api.aggregates.find_aggregate_satisfying", new_callable=AsyncMock, return_value=None),
    ):
        resp = await client.patch(
            f"{PREFIX}/{agg.id}",
            json={"status": "fresh"},
        )

    if committed_status == "retired":
        assert resp.status_code == 409, resp.text
        assert "recommendation changed" in resp.json()["detail"]
        assert not policy.is_enabled
        mock_db.commit.assert_not_awaited()
        return

    assert resp.status_code == 200, resp.text
    # Policy must have been flipped to enabled.
    assert resp.json()["status"] == "fresh"
    assert policy.is_enabled is True
    # Aggregate must be marked stale so the scheduler rebuilds it.
    assert agg.is_stale is True


@pytest.mark.asyncio
async def test_patch_disabled_to_active_creates_policy_when_missing(
    client, db_with_available_build_lock,
):
    """Bug-6170 edge case: if no AggregateRefreshPolicy row exists for the
    aggregate (e.g. a legacy aggregate created before the optimizer added
    policies), the disabled->active transition must create one following
    the same pattern as the create endpoint."""
    from shared.db.models import AggregateRefreshPolicy, Model

    model = make_model()
    agg = make_aggregate(status="disabled")
    agg.is_stale = False
    agg.include_stats = False
    agg.include_quantiles = False

    mock_db = db_with_available_build_lock

    async def _get(cls, _id):
        return model if cls is Model else agg
    mock_db.get = AsyncMock(side_effect=_get)

    # Policy lookup returns None (no row exists).
    mock_db.execute = _make_execute_script(
        _ScalarResult([]),   # scalar_one_or_none -> None
    )

    with (
        patch("src.api.aggregates.get_tenant_db", async_gen_from(mock_db)),
        patch("src.api.aggregates.get_setting", new_callable=AsyncMock, return_value="0 * * * *"),
        patch("shared.semantic.model_validator.validate_aggregate", new_callable=AsyncMock, return_value=None),
        patch("src.api.aggregates._enforce_max_aggregates", new_callable=AsyncMock, return_value=[]),
        patch("src.api.aggregates.find_aggregate_satisfying", new_callable=AsyncMock, return_value=None),
    ):
        resp = await client.patch(
            f"{PREFIX}/{agg.id}",
            json={"status": "fresh"},
        )

    assert resp.status_code == 200, resp.text
    # A new policy must have been created.
    added = [c.args[0] for c in mock_db.add.call_args_list]
    policies = [r for r in added if isinstance(r, AggregateRefreshPolicy)]
    assert len(policies) == 1
    assert policies[0].is_enabled is True
    assert policies[0].aggregate_definition_id == agg.id
    # Bug-13781: re-enabling is recorded with the fields it changed.
    [record] = audit_records(mock_db)
    assert record.action == "aggregate.update"
    assert record.detail["fields"] == ["status"]
    assert agg.is_stale is True


@pytest.mark.asyncio
async def test_enabling_a_disabled_aggregate_takes_a_cap_slot_like_a_new_one(
    client, db_with_available_build_lock,
):
    """Bug-7113: a disabled definition holds no cap slot.

    Enabling it runs the same cap admission as creating an
    aggregate, and a retired victim's table is dropped only after the commit."""
    from shared.db.models import Model

    model = make_model()
    agg = make_aggregate(status="disabled")
    agg.include_stats = False
    agg.include_quantiles = False
    victim = make_aggregate(status="retired")
    mock_db = db_with_available_build_lock

    async def _get(cls, _id):
        return model if cls is Model else agg
    mock_db.get = AsyncMock(side_effect=_get)
    mock_db.execute = _make_execute_script(_ScalarResult([]))
    order: list[str] = []
    mock_db.commit = AsyncMock(side_effect=lambda: order.append("commit"))

    async def _admit(db, model_id, *, incoming_protected=False, **_kw):
        order.append("admit")
        return [victim]

    async def _purge(db, victims):
        order.append(f"purge:{len(victims)}")

    with (
        patch("src.api.aggregates.get_tenant_db", async_gen_from(mock_db)),
        patch("src.api.aggregates.get_setting", new_callable=AsyncMock, return_value="0 * * * *"),
        patch("shared.semantic.model_validator.validate_aggregate", new_callable=AsyncMock, return_value=None),
        patch("src.api.aggregates._enforce_max_aggregates", side_effect=_admit),
        patch("src.api.aggregates._purge_committed_cap_victims", side_effect=_purge),
        patch("src.api.aggregates.find_aggregate_satisfying", new_callable=AsyncMock, return_value=None),
    ):
        resp = await client.patch(f"{PREFIX}/{agg.id}", json={"status": "fresh"})

    assert resp.status_code == 200, resp.text
    assert order[0] == "admit" and order.index("commit") < order.index("purge:1")


@pytest.mark.asyncio
async def test_enabling_at_a_busy_cap_is_refused(client, db_with_available_build_lock):
    """Bug-7113: when the cap's free slot is held by a refreshing aggregate,
    enabling is refused like creating, and nothing is enabled."""
    from shared.aggregate_eviction import CapAdmissionBusyError
    from shared.db.models import Model

    model = make_model()
    agg = make_aggregate(status="disabled")
    agg.include_stats = False
    mock_db = db_with_available_build_lock

    async def _get(cls, _id):
        return model if cls is Model else agg
    mock_db.get = AsyncMock(side_effect=_get)

    with (
        patch("src.api.aggregates.get_tenant_db", async_gen_from(mock_db)),
        patch("shared.semantic.model_validator.validate_aggregate", new_callable=AsyncMock, return_value=None),
        patch("src.api.aggregates._enforce_max_aggregates",
              new_callable=AsyncMock, side_effect=CapAdmissionBusyError("held by a refresh")),
        patch("src.api.aggregates.find_aggregate_satisfying", new_callable=AsyncMock, return_value=None),
    ):
        resp = await client.patch(f"{PREFIX}/{agg.id}", json={"status": "fresh"})

    assert resp.status_code == 409
    assert resp.json()["detail"] == "held by a refresh"
    assert agg.status == "disabled"
    mock_db.commit.assert_not_awaited()


@pytest.mark.asyncio
async def test_an_aggregate_that_does_not_fit_the_model_cannot_be_enabled(client):
    """Bug-11002: a disabled aggregate that no longer fits the model stays
    disabled, with the reason in the refusal, until the model is corrected."""
    from shared.db.models import Model

    model = make_model()
    agg = make_aggregate(status="disabled")
    agg.invalid_reason = "A referenced measure was deleted"
    agg.is_stale = False

    mock_db = make_mock_db()

    async def _get(cls, _id):
        return model if cls is Model else agg
    mock_db.get = AsyncMock(side_effect=_get)

    with (
        patch("src.api.aggregates.get_tenant_db", async_gen_from(mock_db)),
        patch(
            "shared.semantic.model_validator.validate_aggregate",
            new_callable=AsyncMock,
            return_value="A referenced measure was deleted",
        ),
    ):
        resp = await client.patch(f"{PREFIX}/{agg.id}", json={"status": "fresh"})

    assert resp.status_code == 409, resp.text
    assert "A referenced measure was deleted" in resp.json()["detail"]
    assert agg.status == "disabled"
    assert agg.is_stale is False
    mock_db.commit.assert_not_called()


@pytest.mark.asyncio
async def test_an_aggregate_the_modeller_disables_is_not_put_back_in_service_for_them(client):
    """Disabled with a reason is the system's doing and is undone when the
    model is corrected; the modeller's own switch carries no reason."""
    from shared.db.models import Model

    model = make_model()
    agg = make_aggregate(status="fresh")
    agg.invalid_reason = "Latest refresh failed; aggregate remains unavailable"
    agg.include_stats = False
    agg.include_quantiles = False

    mock_db = make_mock_db()

    async def _get(cls, _id):
        return model if cls is Model else agg
    mock_db.get = AsyncMock(side_effect=_get)

    with patch("src.api.aggregates.get_tenant_db", async_gen_from(mock_db)):
        resp = await client.patch(f"{PREFIX}/{agg.id}", json={"status": "disabled"})

    assert resp.status_code == 200, resp.text
    assert (agg.status, agg.invalid_reason) == ("disabled", None)


@pytest.mark.asyncio
@pytest.mark.parametrize("repeat_status", [True, False])
async def test_options_update_preserves_a_product_disable(client, repeat_status):
    """Bug-14596: status echoed by an older options client does not clear the reason."""
    from shared.db.models import Model

    model = make_model()
    aggregate = make_aggregate(status="disabled")
    aggregate.invalid_reason = "A referenced measure was deleted"
    aggregate.include_stats = False
    mock_db = make_mock_db()

    async def load(cls, _id):
        return model if cls is Model else aggregate

    mock_db.get = AsyncMock(side_effect=load)
    mock_db.execute = _make_execute_script()
    options = {"include_stats": True}
    if repeat_status:
        options["status"] = "disabled"

    with patch("src.api.aggregates.get_tenant_db", async_gen_from(mock_db)):
        response = await client.patch(f"{PREFIX}/{aggregate.id}", json=options)

    assert response.status_code == 200, response.text
    assert response.json()["include_stats"] is True
    assert response.json()["status"] == "disabled"
    assert response.json()["invalid_reason"] == "A referenced measure was deleted"


def _answer_storage_reads(db, agg):
    """Answer the target lookup and the scoped record reads of a storage move."""
    from shared.db.models import DataTarget

    scoped = scoped_scalar(db, default=False)
    target = types.SimpleNamespace(id=agg.target_id, project_connection_id=uuid.uuid4())

    async def _scalar(statement):
        if statement.column_descriptions[0].get("entity") is DataTarget:
            return target
        return await scoped(statement)

    db.scalar = AsyncMock(side_effect=_scalar)


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["fresh", "awaiting_review"])
async def test_patch_target_schema_change_marks_aggregate_for_rebuild(client, status):
    """A changed physical location withholds the old build from routing while
    leaving the existing refresh policy untouched."""
    from shared.db.models import AggregateRefreshPolicy, Model

    model = make_model()
    agg = make_aggregate(status=status)
    agg.is_stale = False
    agg.last_refreshed_at = NOW if status == "fresh" else None
    agg.include_stats = False
    agg.include_quantiles = False

    mock_db = make_mock_db()

    agg.physical_table_purged_at = None
    agg.built_for_storage_binding = {} if status == "fresh" else None
    original_name = agg.physical_table_name
    _answer_storage_reads(mock_db, agg)
    mock_db.no_autoflush = MagicMock()

    async def _get(cls, _id, **kwargs):
        return model if cls is Model else agg
    mock_db.get = AsyncMock(side_effect=_get)
    mock_db.execute = _make_execute_script()  # all queries fall through to empty

    with (
        patch("src.api.aggregates.get_tenant_db", async_gen_from(mock_db)),
        patch("shared.aggregate_refresh_lock.acquire_refresh_lock", AsyncMock(return_value=True)),
    ):
        resp = await client.patch(
            f"{PREFIX}/{agg.id}",
            json={"target_schema": "analytics"},
        )

    assert resp.status_code == 200, resp.text
    # No policy-related objects should have been added.
    added = [c.args[0] for c in mock_db.add.call_args_list]
    policies = [r for r in added if isinstance(r, AggregateRefreshPolicy)]
    assert len(policies) == 0
    assert agg.status == status
    assert agg.physical_table_name != original_name
    assert agg.is_stale is True
    assert agg.last_refreshed_at is None


@pytest.mark.asyncio
async def test_patch_same_target_schema_is_a_freshness_noop(client):
    """Re-saving the same physical location must not trigger a rebuild."""
    from shared.db.models import Model

    model = make_model()
    agg = make_aggregate(status="fresh")
    agg.is_stale = False
    agg.last_refreshed_at = NOW
    agg.include_stats = False
    agg.include_quantiles = False

    mock_db = make_mock_db()

    agg.physical_table_purged_at = None
    agg.built_for_storage_binding = {}
    original_name = agg.physical_table_name
    _answer_storage_reads(mock_db, agg)
    mock_db.no_autoflush = MagicMock()

    async def _get(cls, _id, **kwargs):
        return model if cls is Model else agg
    mock_db.get = AsyncMock(side_effect=_get)
    mock_db.execute = _make_execute_script()

    with patch("src.api.aggregates.get_tenant_db", async_gen_from(mock_db)):
        resp = await client.patch(
            f"{PREFIX}/{agg.id}",
            json={"target_schema": "public"},
        )

    assert resp.status_code == 200, resp.text
    assert agg.physical_table_name == original_name
    assert agg.is_stale is False
    assert agg.last_refreshed_at == NOW


# ---------------------------------------------------------------------------
# PATCH — enabling include_stats inserts coverage rows + forces rebuild (HIGH-2)
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize("source_type, same_db, expected", _QUANTILE_BUILD_CASES)
async def test_patch_enable_include_quantiles_registers_median_only_when_built(
    client, source_type, same_db, expected,
):
    """Bug-12150: enabling include_quantiles on an existing aggregate registers
    the p50 coverage row only when its source and target engines build the
    median column; otherwise no quantile row names a column that never exists."""
    from shared.db.models import AggregateColumn, Model

    model = make_model()
    measure_id = uuid.uuid4()
    agg = make_aggregate()
    agg.include_stats = False
    agg.include_quantiles = False
    agg.is_stale = False

    base_col = types.SimpleNamespace(
        aggregate_definition_id=agg.id,
        measure_id=measure_id, stat_type="sum",
        aggregation_function="sum", physical_col_name="revenue__sum",
    )
    measure = types.SimpleNamespace(id=measure_id, name="revenue")

    mock_db = make_mock_db()

    async def _get(cls, _id):
        return model if cls is Model else agg
    mock_db.get = AsyncMock(side_effect=_get)
    # Both coverage queries are always scripted so an unfixed handler would find
    # an eligible measure. When nothing is added the first result instead feeds
    # the measure-name lookup, which ``measure=None`` leaves empty.
    base_col.measure = None
    mock_db.execute = _make_execute_script(
        _ScalarResult([base_col]),
        _ScalarResult([measure]),
    )

    with (
        patch("src.api.aggregates.get_tenant_db", async_gen_from(mock_db)),
        patch("shared.config.resolver.get_setting", new=AsyncMock(return_value="off")),
        _connections(source_type, same_db=same_db),
    ):
        resp = await client.patch(
            f"{PREFIX}/{agg.id}",
            json={"include_quantiles": True},
        )

    assert resp.status_code == 200, resp.text
    added = [c.args[0] for c in mock_db.add.call_args_list]
    quantile_rows = [
        r for r in added
        if isinstance(r, AggregateColumn) and (r.stat_type or "").startswith("p")
    ]
    assert {r.stat_type for r in quantile_rows} == expected
    assert all(r.physical_col_name == "revenue__p50" for r in quantile_rows)


@pytest.mark.asyncio
async def test_patch_enable_include_stats_adds_coverage_rows_and_marks_rebuild(client):
    """Flipping include_stats false->true on an existing aggregate must insert
    the canonical dispersion-stat AggregateColumn coverage rows for each
    eligible base measure, and withhold routing (NULL last_refreshed_at) until
    the scheduler rebuilds the physical columns. Without this the boolean is
    inert and exact-grain STDDEV queries silently fall back to source."""
    from shared.db.models import AggregateColumn, AggregateDefinition, Measure, Model
    from shared.aggregate_stats import STAT_TYPES

    model = make_model()
    measure_id = uuid.uuid4()
    agg = make_aggregate()
    agg.include_stats = False
    agg.include_quantiles = False
    agg.is_stale = False

    base_col = types.SimpleNamespace(
        measure_id=measure_id, stat_type="sum",
        aggregation_function="sum", physical_col_name="revenue__sum",
    )
    measure = types.SimpleNamespace(id=measure_id, name="revenue")

    mock_db = make_mock_db()

    async def _get(cls, _id):
        return model if cls is Model else agg
    mock_db.get = AsyncMock(side_effect=_get)
    # 1st execute -> existing columns; 2nd execute -> eligible measures.
    mock_db.execute = _make_execute_script(
        _ScalarResult([base_col]),
        _ScalarResult([measure]),
    )

    with patch("src.api.aggregates.get_tenant_db", async_gen_from(mock_db)):
        resp = await client.patch(
            f"{PREFIX}/{agg.id}",
            json={"include_stats": True},
        )

    assert resp.status_code == 200, resp.text
    added = [c.args[0] for c in mock_db.add.call_args_list]
    stat_rows = [r for r in added if isinstance(r, AggregateColumn)]
    assert {r.stat_type for r in stat_rows} == set(STAT_TYPES)
    assert {r.physical_col_name for r in stat_rows} == {f"revenue__{s}" for s in STAT_TYPES}
    assert all(r.measure_id == measure_id for r in stat_rows)
    # Routing withheld until rebuild.
    assert agg.last_refreshed_at is None
    assert agg.is_stale is True


@pytest.mark.asyncio
async def test_patch_disable_include_stats_removes_coverage_rows(client):
    """Mirror case: flipping include_stats true->false must retire the stat
    coverage rows so the matcher does not match exact-grain stat queries that
    the next (stats-off) refresh will not materialise."""
    from shared.db.models import AggregateDefinition, Model
    from shared.aggregate_stats import STAT_TYPES

    model = make_model()
    measure_id = uuid.uuid4()
    agg = make_aggregate()
    agg.include_stats = True
    agg.include_quantiles = False
    agg.is_stale = False

    base_col = types.SimpleNamespace(
        measure_id=measure_id, stat_type="sum",
        aggregation_function="sum", physical_col_name="revenue__sum",
    )
    stat_cols = [
        types.SimpleNamespace(
            measure_id=measure_id, stat_type=s,
            aggregation_function=None, physical_col_name=f"revenue__{s}",
        )
        for s in STAT_TYPES
    ]

    mock_db = make_mock_db()

    async def _get(cls, _id):
        return model if cls is Model else agg
    mock_db.get = AsyncMock(side_effect=_get)
    mock_db.execute = _make_execute_script(_ScalarResult([base_col, *stat_cols]))

    with patch("src.api.aggregates.get_tenant_db", async_gen_from(mock_db)):
        resp = await client.patch(
            f"{PREFIX}/{agg.id}",
            json={"include_stats": False},
        )

    assert resp.status_code == 200, resp.text
    deleted = [c.args[0] for c in mock_db.delete.call_args_list]
    assert {d.stat_type for d in deleted} == set(STAT_TYPES)
    assert agg.last_refreshed_at is None
    assert agg.is_stale is True


@pytest.mark.asyncio
async def test_patch_disable_include_quantiles_keeps_declared_percentile_output(client):
    """Turning quantile companions off removes a sum measure's p50 companion
    but keeps the p50 column of a measure whose own aggregation is the median:
    that column is the measure's declared output, which every refresh builds."""
    from shared.db.models import Model

    model = make_model()
    agg = make_aggregate()
    agg.include_stats = False
    agg.include_quantiles = True
    agg.is_stale = False

    revenue = types.SimpleNamespace(id=uuid.uuid4(), name="revenue", default_agg="sum")
    median_revenue = types.SimpleNamespace(
        id=uuid.uuid4(), name="median_revenue", default_agg="median",
    )
    revenue_sum = types.SimpleNamespace(
        measure_id=revenue.id, stat_type="sum",
        aggregation_function="sum", physical_col_name="revenue__sum",
    )
    revenue_p50 = types.SimpleNamespace(
        measure_id=revenue.id, stat_type="p50",
        aggregation_function=None, physical_col_name="revenue__p50",
    )
    declared_p50 = types.SimpleNamespace(
        measure_id=median_revenue.id, stat_type="p50",
        aggregation_function="p50", physical_col_name="median_revenue__p50",
    )

    mock_db = make_mock_db()

    async def _get(cls, _id):
        return model if cls is Model else agg
    mock_db.get = AsyncMock(side_effect=_get)
    # 1st execute -> existing columns; 2nd execute -> their measures.
    mock_db.execute = _make_execute_script(
        _ScalarResult([revenue_sum, revenue_p50, declared_p50]),
        _ScalarResult([revenue, median_revenue]),
    )

    with patch("src.api.aggregates.get_tenant_db", async_gen_from(mock_db)):
        resp = await client.patch(
            f"{PREFIX}/{agg.id}",
            json={"include_quantiles": False},
        )

    assert resp.status_code == 200, resp.text
    deleted = [c.args[0] for c in mock_db.delete.call_args_list]
    assert deleted == [revenue_p50]
    assert agg.is_stale is True


# ---------------------------------------------------------------------------
# Bug-8026 (API half) — the body ``target_id`` must belong to the path model
# ---------------------------------------------------------------------------
#
# Test escape: ``create_aggregate`` built ``AggregateDefinition(model_id=...,
# **body.model_dump())`` and ``target_id`` is a NOT NULL foreign key to
# ``data_targets``. Every existing create test supplied a target id that no
# assertion ever tied to the model, so nothing noticed that the id was never
# checked. The optimizer's lifecycle twin has validated it since Bug-8026;
# only this API path was left open, and a foreign target_id points the
# materialisation CTAS and every scheduled refresh at another project's
# warehouse connection.
#
# Guard: these tests plus the real-Postgres route tests in
# ``tests/integration/test_body_fk_route_adoption_db.py``. Tier: T3.
#
# Each denial test asserts the rejection REASON, not merely the status: 422 is
# also FastAPI's own request-validation status, and its detail is a LIST, so a
# bare status assertion could pass for an entirely unrelated reason.

@pytest.mark.asyncio
async def test_create_aggregate_rejects_a_target_outside_the_model(client):
    """A target id that does not resolve inside the path project+model is
    refused with the body-FK 422, and nothing is persisted."""
    model = make_model(max_aggregates=50)
    mock_db = make_mock_db()
    mock_db.get = AsyncMock(return_value=model)
    # The ownership SELECT is the first statement and finds nothing — the one
    # outcome the primitive produces for "no such target" and "another
    # project's target" alike (its anti-oracle property).
    mock_db.execute = _make_execute_script(_EMPTY_RESULT)

    with (
        patch("src.api.aggregates.get_tenant_db", async_gen_from(mock_db)),
        patch(
            "src.api.aggregates.resolve_aggregate_layout",
            return_value=_stub_layout(),
        ),
        patch("src.api.aggregates.compute_redundant_partners", return_value={}),
    ):
        resp = await client.post(PREFIX, json=_agg_body())

    assert resp.status_code == 422
    detail = resp.json()["detail"]
    assert isinstance(detail, dict), (
        "must be the body-FK error shape, not FastAPI's own 422 validation list"
    )
    assert detail["error_code"] == "REF_NOT_IN_MODEL"
    assert detail["field"] == "target_id"
    assert detail["ids"] == [str(TARGET_ID)]
    assert "a data target" in detail["message"]
    mock_db.add.assert_not_called()
    mock_db.commit.assert_not_awaited()


@pytest.mark.asyncio
async def test_create_aggregate_refuses_a_foreign_target_before_evicting(client):
    """The guard runs BEFORE ``_enforce_max_aggregates``.

    At the cap, cap enforcement retires the lowest-scored aggregate and DROPS
    its physical table. Validating the target afterwards would let a request
    that is about to be refused destroy a live aggregate on its way out — a
    denial-of-service reachable by any modeler in the caller's own project.
    """
    model = make_model(max_aggregates=2)
    lowest = make_aggregate(agg_id=uuid.uuid4(), status="fresh", estimated_hit_rate=0.05)

    mock_db = make_mock_db()
    mock_db.get = AsyncMock(return_value=model)
    mock_db.execute = _make_execute_script(
        _EMPTY_RESULT,            # target ownership lookup: no such target here
        _ScalarResult([2]),       # count query: at cap (must never be reached)
        _ScalarResult([lowest]),  # lowest-scored query
    )
    drop_table = AsyncMock(return_value=False)

    with (
        patch("src.api.aggregates.get_tenant_db", async_gen_from(mock_db)),
        patch(
            "src.api.aggregates.resolve_aggregate_layout",
            return_value=_stub_layout(),
        ),
        patch("src.api.aggregates.compute_redundant_partners", return_value={}),
        patch(
            "src.api.aggregates.drop_aggregate_physical_table", new=drop_table
        ),
    ):
        resp = await client.post(PREFIX, json=_agg_body())

    assert resp.status_code == 422
    assert lowest.status == "fresh", "a refused create must not retire anything"
    assert lowest.retired_at is None
    drop_table.assert_not_awaited()
    mock_db.commit.assert_not_awaited()


@pytest.mark.asyncio
async def test_bug_8939_invalid_create_does_not_drop_live_cap_victim(client):
    """A rejectable create must finish validation before cap eviction.

    The physical DROP is outside the metadata transaction.  Before Bug-8939,
    an unknown measure at the cap selected and dropped the incumbent and only
    then returned 400; rolling back restored ``active`` metadata over a missing
    table.  This guard makes the incumbent observable and asserts both halves:
    no DROP and no in-memory retirement on the rejected request.
    """
    model = make_model(max_aggregates=1)
    incumbent = make_aggregate(
        agg_id=uuid.uuid4(), status="fresh", estimated_hit_rate=0.05
    )
    mock_db = make_mock_db()
    mock_db.get = AsyncMock(return_value=model)

    async def _execute(stmt, *_args, **_kwargs):
        sql = str(stmt)
        if "data_targets" in sql:
            return _owned_target_result()
        if "count(*)" in sql and "aggregate_definitions" in sql:
            return _ScalarResult([1])
        if "aggregate_definitions" in sql:
            return _ScalarResult([incumbent])
        # The model intentionally has no measures, so the submitted name is
        # invalid.  Every other validation collection is empty.
        return _EMPTY_RESULT

    mock_db.execute = AsyncMock(side_effect=_execute)
    drop_table = AsyncMock(return_value=True)
    body = _agg_body()
    body["measure_names"] = ["does_not_exist"]

    with (
        patch("src.api.aggregates.get_tenant_db", async_gen_from(mock_db)),
        patch(
            "src.api.aggregates.drop_aggregate_physical_table", new=drop_table
        ),
    ):
        resp = await client.post(PREFIX, json=body)

    assert resp.status_code == 400
    assert resp.json()["detail"] == "Unknown measure: 'does_not_exist'"
    assert incumbent.status == "fresh"
    assert incumbent.retired_at is None
    drop_table.assert_not_awaited()
    mock_db.commit.assert_not_awaited()


@pytest.mark.asyncio
async def test_create_aggregate_accepts_a_target_owned_by_the_model(client):
    """The guard is an ownership check, not a blanket denial.

    Bug-8864 shipped a scope guard that rejected essentially everything; only a
    positive test catches that direction. This one also pins the producer side:
    the accepted ``target_id`` is what actually lands on the persisted
    definition, so the aggregate materialises where the modeller asked.
    """
    from shared.db.models import AggregateDefinition

    model = make_model(max_aggregates=50)
    agg = make_aggregate()
    mock_db = make_mock_db()
    mock_db.get = AsyncMock(
        side_effect=lambda cls, _id: (
            types.SimpleNamespace(id=TARGET_ID, model_id=TEST_MODEL_ID)
            if cls.__name__ == "DataTarget"
            else model
        )
    )
    mock_db.execute = _make_create_script(_ScalarResult([0]))

    async def _refresh(obj):
        obj.id = agg.id
        obj.model_id = TEST_MODEL_ID
        obj.source_row_count = None
        obj.agg_row_count = None
        obj.estimated_hit_rate = None
        obj.created_at = NOW
        obj.updated_at = NOW
        obj.last_refreshed_at = None
        obj.retired_at = None
        obj.status = "fresh"
        obj.target_schema = "public"

    mock_db.refresh = _refresh

    with (
        patch("src.api.aggregates.get_tenant_db", async_gen_from(mock_db)),
        patch(
            "src.api.aggregates.resolve_aggregate_layout",
            return_value=_stub_layout(),
        ),
        patch("src.api.aggregates.compute_redundant_partners", return_value={}),
    ):
        resp = await client.post(PREFIX, json=_agg_body())

    assert resp.status_code == 201
    definitions = [
        c.args[0]
        for c in mock_db.add.call_args_list
        if isinstance(c.args[0], AggregateDefinition)
    ]
    assert len(definitions) == 1
    assert definitions[0].target_id == TARGET_ID
    assert definitions[0].model_id == TEST_MODEL_ID


@pytest.mark.asyncio
async def test_bug11480_cap_held_by_refreshing_aggregate_is_409(client):
    """At the cap, a slot held by an aggregate a refresh will restore to fresh
    cannot be given away: the create is refused, nothing is staged or added."""
    from shared.db.models import AggregateDefinition

    model = make_model(max_aggregates=1)
    held = make_aggregate(agg_id=uuid.uuid4(), status="pending")
    held.refresh_prior_status = "fresh"
    held.protected = False
    mock_db = make_mock_db()
    mock_db.get = AsyncMock(return_value=model)
    base_execute = _make_create_script(_ScalarResult([0]))

    async def _execute(stmt, *args, **kwargs):
        sql = str(stmt)
        if "refresh_prior_status" in sql and "aggregate_definitions" in sql:
            return _ScalarResult([held])
        return await base_execute(stmt, *args, **kwargs)

    mock_db.execute = AsyncMock(side_effect=_execute)
    body = _agg_body()
    body["protected"] = False

    with (
        patch("src.api.aggregates.get_tenant_db", async_gen_from(mock_db)),
        patch(
            "src.api.aggregates.resolve_aggregate_layout",
            return_value=_stub_layout(),
        ),
        patch("src.api.aggregates.compute_redundant_partners", return_value={}),
    ):
        resp = await client.post(PREFIX, json=body)

    assert resp.status_code == 409
    assert "being refreshed" in resp.json()["detail"]
    assert held.status == "pending"
    assert not [
        c.args[0]
        for c in mock_db.add.call_args_list
        if isinstance(c.args[0], AggregateDefinition)
    ]
    mock_db.commit.assert_not_awaited()


# ---------------------------------------------------------------------------
# Cap enforcement — lowest hit-rate is retired
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_bug_8939_cap_retirement_commits_before_physical_drop(client):
    """Cap replacement follows stop-routing -> commit -> DROP -> evidence."""
    from shared.db.models import AggregateLifecycleEvent

    model = make_model(max_aggregates=2)
    lowest = make_aggregate(agg_id=uuid.uuid4(), status="fresh", estimated_hit_rate=0.05)
    new_agg = make_aggregate(agg_id=uuid.uuid4())

    mock_db = make_mock_db()
    order: list[str] = []

    async def _commit():
        order.append("commit")

    async def _drop(_agg, _db, *, reason):
        assert _agg.status == "retired"
        assert order == ["commit"], (
            "the victim must be durably non-routable before physical removal"
        )
        order.append("drop")
        return True

    mock_db.get = AsyncMock(return_value=model)
    mock_db.commit = AsyncMock(side_effect=_commit)
    # BA-05: one cap-countable actives query. Two unprotected aggregates fill
    # cap 2; the protected one is outside the cap and never the victim even
    # though its hit rate is lowest.
    kept = make_aggregate(agg_id=uuid.uuid4(), status="fresh", estimated_hit_rate=0.9)
    kept.protected = False
    lowest.protected = False
    shielded = make_aggregate(agg_id=uuid.uuid4(), status="fresh", estimated_hit_rate=0.0)
    shielded.protected = True
    mock_db.execute = _make_create_script(
        _ScalarResult([kept, lowest, shielded]),
    )
    body = _agg_body()
    body["protected"] = False

    async def _refresh(obj):
        obj.id = new_agg.id
        obj.model_id = TEST_MODEL_ID
        obj.source_row_count = None
        obj.agg_row_count = None
        obj.estimated_hit_rate = None
        obj.created_at = NOW
        obj.updated_at = NOW
        obj.last_refreshed_at = None
        obj.retired_at = None
        obj.status = "fresh"
        obj.target_schema = "public"

    mock_db.refresh = _refresh

    with (
        patch("src.api.aggregates.get_tenant_db", async_gen_from(mock_db)),
        patch(
            "src.api.aggregates.resolve_aggregate_layout",
            return_value=_stub_layout(),
        ),
        patch(
            "src.api.aggregates.compute_redundant_partners",
            return_value={},
        ),
        # Exercise the post-commit purge boundary without resolving a real
        # target connection. The side effect above asserts lifecycle order.
        patch(
            "src.api.aggregates.drop_aggregate_physical_table",
            new=AsyncMock(side_effect=_drop),
        ),
        # Bug-11571: the claim's real race is covered against PostgreSQL in
        # tests/integration/test_bug11571_cap_claim_race_db.py.
        patch(
            "shared.aggregate_eviction.claim_unchanged_retirement",
            new=AsyncMock(return_value=True),
        ),
    ):
        resp = await client.post(PREFIX, json=body)

    assert resp.status_code == 201
    assert shielded.status == "fresh"
    # lowest must have been marked retired
    assert lowest.status == "retired"
    assert lowest.retired_at is not None
    lifecycle_events = [
        call.args[0]
        for call in mock_db.add.call_args_list
        if isinstance(call.args[0], AggregateLifecycleEvent)
    ]
    assert len(lifecycle_events) == 1
    assert lifecycle_events[0].aggregate_id == lowest.id
    assert lifecycle_events[0].event_type == "retired"
    assert lifecycle_events[0].reason.startswith("cap_enforcement:")
    assert order == ["commit", "drop", "commit"], (
        "the second commit durably records purge terminal evidence"
    )
    # flush is now called multiple times along the handler: once after
    # the retirement, once after the new aggregate insert, and once
    # per helper hop. Any non-zero count is fine — the invariant is
    # that the retirement committed.
    assert mock_db.flush.called


@pytest.mark.asyncio
async def test_cap_enforcement_not_triggered_below_cap(client):
    """When count < max_aggregates, no retirement happens."""
    from shared.db.models import AggregateLifecycleEvent

    model = make_model(max_aggregates=50)
    agg = make_aggregate()

    mock_db = make_mock_db()
    mock_db.get = AsyncMock(return_value=model)
    mock_db.execute = _make_create_script(_ScalarResult([5]))  # 5 < 50, others fall through

    async def _refresh(obj):
        obj.id = agg.id
        obj.model_id = TEST_MODEL_ID
        obj.source_row_count = None
        obj.agg_row_count = None
        obj.estimated_hit_rate = None
        obj.created_at = NOW
        obj.updated_at = NOW
        obj.last_refreshed_at = None
        obj.retired_at = None
        obj.status = "fresh"
        obj.target_schema = "public"

    mock_db.refresh = _refresh

    with (
        patch("src.api.aggregates.get_tenant_db", async_gen_from(mock_db)),
        patch(
            "src.api.aggregates.resolve_aggregate_layout",
            return_value=_stub_layout(),
        ),
        patch(
            "src.api.aggregates.compute_redundant_partners",
            return_value={},
        ),
    ):
        resp = await client.post(PREFIX, json=_agg_body())

    assert resp.status_code == 201
    # The below-cap path mustn't execute the "retire lowest" query
    # (second execute call in _enforce_max_aggregates). We prove that
    # by checking the execute-script only consumed its first row — any
    # call after the count query falls back to the empty result.
    assert not [
        call.args[0]
        for call in mock_db.add.call_args_list
        if isinstance(call.args[0], AggregateLifecycleEvent)
    ]


# ---------------------------------------------------------------------------
# List aggregates
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_list_aggregates(client):
    model = make_model()
    agg = make_aggregate()
    mock_db = make_mock_db()
    mock_db.get = AsyncMock(return_value=model)
    mock_db.execute = _make_execute_script(_ScalarResult([agg]))

    with patch("src.api.aggregates.get_tenant_db", async_gen_from(mock_db)):
        resp = await client.get(PREFIX)

    assert resp.status_code == 200
    assert len(resp.json()) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("count", [1, 25])
async def test_bug_6554_listing_issues_the_same_queries_for_any_number_of_aggregates(client, count):
    """Measure names and AI rationales are loaded in one batch each, so the
    listing issues three queries however many aggregates the model has."""
    model = make_model()
    aggs = []
    for _ in range(count):
        agg = make_aggregate(creation_reason="ai")
        agg.id = uuid.uuid4()
        aggs.append(agg)
    mock_db = make_mock_db()
    mock_db.get = AsyncMock(return_value=model)
    mock_db.execute = _make_execute_script(_ScalarResult(aggs))

    with patch("src.api.aggregates.get_tenant_db", async_gen_from(mock_db)):
        resp = await client.get(PREFIX)

    assert resp.status_code == 200 and len(resp.json()) == count
    assert mock_db.execute.await_count == 3  # aggregates, their columns, their rationales


# ---------------------------------------------------------------------------
# Get single aggregate
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize(
    "reason, display_phrase",
    [
        (None, None),
        ("Target or connection routing changed during aggregate creation; rebuild on current storage before serving", "Rebuild it to use the current storage connection"),
        ("A referenced measure was deleted", "A referenced measure was deleted"),
    ],
)
async def test_get_aggregate_displays_its_current_or_recorded_reason(client, reason, display_phrase):
    """Bug-14239. Previously stored build details map to a recovery action."""
    agg = make_aggregate()
    agg.invalid_reason = reason
    mock_db = make_mock_db()
    mock_db.execute = _make_execute_script(_ScalarResult([agg]))

    with patch("src.api.aggregates.get_tenant_db", async_gen_from(mock_db)):
        resp = await client.get(f"{PREFIX}/{TEST_AGG_ID}")

    assert resp.status_code == 200
    message = resp.json()["invalid_reason"]
    if display_phrase is None:
        assert message is None
    else:
        assert display_phrase in message
    assert agg.invalid_reason == reason


@pytest.mark.asyncio
async def test_get_aggregate_ai_carries_rationale(client):
    """F-011-03: an AI-created aggregate (creation_reason="ai") serves the LLM
    rationale joined from its AIAggregateRecommendation, so the drawer can show
    the AI rationale box."""
    agg = make_aggregate(creation_reason="ai")
    mock_db = make_mock_db()
    mock_db.execute = _make_execute_script(
        _ScalarResult([agg]),
        _ScalarResult([]),
        _ScalarResult(["High miss rate on (region, month)."]),
    )

    with patch("src.api.aggregates.get_tenant_db", async_gen_from(mock_db)):
        resp = await client.get(f"{PREFIX}/{TEST_AGG_ID}")

    assert resp.status_code == 200
    assert resp.json()["rationale"] == "High miss rate on (region, month)."


@pytest.mark.asyncio
async def test_get_aggregate_non_ai_has_null_rationale(client):
    """A non-AI aggregate never queries for a rationale and serves null."""
    agg = make_aggregate(creation_reason="manual")
    mock_db = make_mock_db()
    mock_db.execute = _make_execute_script(_ScalarResult([agg]), _ScalarResult([]))

    with patch("src.api.aggregates.get_tenant_db", async_gen_from(mock_db)):
        resp = await client.get(f"{PREFIX}/{TEST_AGG_ID}")

    assert resp.status_code == 200
    assert resp.json()["rationale"] is None


@pytest.mark.asyncio
async def test_get_aggregate_wrong_model(client):
    mock_db = make_mock_db()
    mock_db.execute = _make_execute_script(_ScalarResult([]))

    with patch("src.api.aggregates.get_tenant_db", async_gen_from(mock_db)):
        resp = await client.get(f"{PREFIX}/{TEST_AGG_ID}")

    assert resp.status_code == 404


# ---------------------------------------------------------------------------
# Delete aggregate
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_delete_aggregate(client):
    model = make_model()
    agg = make_aggregate()
    mock_db = make_mock_db()
    mock_db.get = AsyncMock(side_effect=lambda cls, id_: model if id_ == TEST_MODEL_ID else agg)

    with (
        patch("src.api.aggregates.get_tenant_db", async_gen_from(mock_db)),
        patch(
            "shared.physical_cleanup.schedule_model_physical_cleanup",
            new=AsyncMock(return_value=[]),
        ),
        patch(
            "shared.physical_cleanup.attempt_scheduled_physical_cleanup",
            new=AsyncMock(return_value=0),
        ),
    ):
        resp = await client.delete(f"{PREFIX}/{TEST_AGG_ID}")

    assert resp.status_code == 204
    mock_db.delete.assert_called_once_with(agg)
    # Bug-13781: who deleted the aggregate is recorded with the delete.
    [record] = audit_records(mock_db)
    assert (record.action, record.target_id) == ("aggregate.delete", agg.id)
    assert record.actor_email == "user@example.com"


@pytest.mark.asyncio
async def test_bug_9051_delete_schedules_the_physical_table_drop(client):
    """Bug-9051: deleting an aggregate definition must not orphan its table.

    The definition row is the ONLY record of the materialised table's name,
    target and schema, and the retirement sweep enumerates RETIRED definitions
    only — so a plain delete leaked the storage permanently with nothing left to
    find it.

    Asserts the whole ordering, not just that a drop happens: the cleanup
    identity is persisted INSIDE the delete transaction (before the commit that
    removes the owning row), and the physical DROP is attempted only AFTER that
    commit — the Bug-8126/Bug-9148 stop-routing-before-removal order that every
    other drop site on this codebase already follows.
    """
    model = make_model()
    agg = make_aggregate()
    mock_db = make_mock_db()
    mock_db.get = AsyncMock(
        side_effect=lambda cls, id_: model if id_ == TEST_MODEL_ID else agg
    )

    order: list[str] = []
    scheduled: dict = {}

    async def _schedule(db, *, model_id, aggregate_definitions, pocket_definitions,
                        requested_by, **_kw):
        order.append("schedule")
        scheduled["aggregates"] = list(aggregate_definitions)
        scheduled["model_id"] = model_id
        scheduled["requested_by"] = requested_by
        return [uuid.uuid4()]

    async def _delete(obj):
        order.append("delete")

    async def _commit():
        order.append("commit")

    async def _drain(_db):
        order.append("drain")
        return 1

    mock_db.delete = AsyncMock(side_effect=_delete)
    mock_db.commit = AsyncMock(side_effect=_commit)

    with (
        patch("src.api.aggregates.get_tenant_db", async_gen_from(mock_db)),
        patch(
            "shared.physical_cleanup.schedule_model_physical_cleanup",
            new=AsyncMock(side_effect=_schedule),
        ),
        patch(
            "shared.physical_cleanup.attempt_scheduled_physical_cleanup",
            new=AsyncMock(side_effect=_drain),
        ),
    ):
        resp = await client.delete(f"{PREFIX}/{TEST_AGG_ID}")

    assert resp.status_code == 204
    assert scheduled["aggregates"] == [agg], (
        "the deleted aggregate itself must be the cleanup subject"
    )
    assert scheduled["model_id"] == TEST_MODEL_ID
    assert scheduled["requested_by"] == "aggregate_delete"
    assert order == ["schedule", "delete", "commit", "drain"], (
        "Bug-9051: the drop identity must be durable before the row is removed, "
        f"and the DROP must follow the metadata commit; got {order}"
    )


@pytest.mark.asyncio
async def test_bug_9051_delete_refuses_when_the_table_cannot_be_resolved(client):
    """Fail closed rather than leak.

    If the physical table's target identity cannot be resolved (missing target,
    cross-project connection), committing the delete would discard the only
    retry ownership record — the exact Bug-8140 failure mode. The delete is
    refused with a 409 that says what to repair, and the definition survives.
    """
    from shared.physical_cleanup import PhysicalCleanupIdentityError

    model = make_model()
    agg = make_aggregate()
    mock_db = make_mock_db()
    mock_db.get = AsyncMock(
        side_effect=lambda cls, id_: model if id_ == TEST_MODEL_ID else agg
    )

    with (
        patch("src.api.aggregates.get_tenant_db", async_gen_from(mock_db)),
        patch(
            "shared.physical_cleanup.schedule_model_physical_cleanup",
            new=AsyncMock(
                side_effect=PhysicalCleanupIdentityError("no safe target identity")
            ),
        ),
        patch(
            "shared.physical_cleanup.attempt_scheduled_physical_cleanup",
            new=AsyncMock(return_value=0),
        ),
    ):
        resp = await client.delete(f"{PREFIX}/{TEST_AGG_ID}")

    assert resp.status_code == 409
    mock_db.delete.assert_not_called()
    mock_db.commit.assert_not_awaited()
    mock_db.rollback.assert_awaited()


# ---------------------------------------------------------------------------
# Project ownership validation — Finding 10
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_list_aggregates_wrong_project_returns_404(client):
    """Finding 10: model from another project yields 404."""
    wrong_project_model = make_model(project_id=uuid.uuid4())
    mock_db = make_mock_db()
    mock_db.get = AsyncMock(return_value=wrong_project_model)

    with patch("src.api.aggregates.get_tenant_db", async_gen_from(mock_db)):
        resp = await client.get(PREFIX)

    assert resp.status_code == 404


# ---------------------------------------------------------------------------
# Row count column — always present, even without measures (Finding 4)
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_create_aggregate_always_adds_row_count_column(client):
    """Finding 4: __row_count__count must be added even when
    layout.measure_cols is empty (measure-less aggregate)."""
    model = make_model(max_aggregates=50)
    agg = make_aggregate()
    mock_db = make_mock_db()

    mock_db.get = AsyncMock(return_value=model)
    mock_db.execute = _make_create_script(_ScalarResult([0]))

    async def _refresh(obj):
        obj.id = agg.id
        obj.model_id = TEST_MODEL_ID
        obj.source_row_count = None
        obj.agg_row_count = None
        obj.estimated_hit_rate = None
        obj.created_at = NOW
        obj.updated_at = NOW
        obj.last_refreshed_at = None
        obj.retired_at = None
        obj.status = "fresh"
        obj.target_schema = "public"

    mock_db.refresh = _refresh

    empty_layout = _stub_layout()
    assert empty_layout.measure_cols == []

    with (
        patch("src.api.aggregates.get_tenant_db", async_gen_from(mock_db)),
        patch(
            "src.api.aggregates.resolve_aggregate_layout",
            return_value=empty_layout,
        ),
        patch(
            "src.api.aggregates.compute_redundant_partners",
            return_value={},
        ),
    ):
        resp = await client.post(PREFIX, json=_agg_body())

    assert resp.status_code == 201
    added_objects = [c.args[0] for c in mock_db.add.call_args_list]
    row_count_cols = [
        obj for obj in added_objects
        if getattr(obj, "physical_col_name", None) == "__row_count__count"
    ]
    assert len(row_count_cols) == 1, (
        "__row_count__count column must be added even with empty measure_cols"
    )
    # Bug-13781: the new aggregate is recorded in the same transaction.
    assert [r.action for r in audit_records(mock_db)] == ["aggregate.create"]


@pytest.mark.asyncio
async def test_ba05_protected_aggregates_are_not_counted_toward_the_cap():
    """BA-05: protected aggregates are outside the cap. Two protected actives
    at cap 2 leave room for an unprotected create; nothing is retired."""
    from src.api.aggregates import _enforce_max_aggregates

    model = make_model(max_aggregates=2)
    actives = []
    for _ in range(2):
        agg = make_aggregate(agg_id=uuid.uuid4(), status="fresh")
        agg.protected = True
        actives.append(agg)
    mock_db = make_mock_db()
    mock_db.get = AsyncMock(return_value=model)
    mock_db.execute = _make_create_script(_ScalarResult(actives))

    assert await _enforce_max_aggregates(mock_db, TEST_MODEL_ID) == []
    assert all(a.status == "fresh" for a in actives)


@pytest.mark.asyncio
async def test_ba05_protected_create_needs_no_room():
    """BA-05: creating a protected aggregate retires nothing, even at the cap."""
    from src.api.aggregates import _enforce_max_aggregates

    model = make_model(max_aggregates=1)
    incumbent = make_aggregate(agg_id=uuid.uuid4(), status="fresh")
    incumbent.protected = False
    mock_db = make_mock_db()
    mock_db.get = AsyncMock(return_value=model)
    mock_db.execute = _make_create_script(_ScalarResult([incumbent]))

    assert await _enforce_max_aggregates(
        mock_db, TEST_MODEL_ID, incoming_protected=True,
    ) == []
    assert incumbent.status == "fresh"
    mock_db.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_manual_create_never_evicts_a_predecessor_waiting_for_its_successor():
    """Capacity admission holds every predecessor a live replacement successor
    has yet to serve for, whichever path asks for room: a manual create evicts
    another aggregate instead (Bug-17132)."""
    from src.api.aggregates import _enforce_max_aggregates

    model = make_model(max_aggregates=2)
    predecessor = make_aggregate(
        agg_id=uuid.uuid4(), status="fresh", estimated_hit_rate=0.0, creation_reason="demand",
    )
    other = make_aggregate(agg_id=uuid.uuid4(), status="fresh", estimated_hit_rate=0.9)
    predecessor.protected = other.protected = False
    mock_db = make_mock_db()
    mock_db.get = AsyncMock(return_value=model)
    mock_db.execute = _make_create_script(
        _ScalarResult([predecessor, other]),
        # The live automatic successor's lifecycle event names the predecessor,
        # then the originals it names are read.
        _ScalarResult([types.SimpleNamespace(
            id=uuid.uuid4(), replaces=[str(predecessor.id)],
            creation_reason="demand", protected=False,
        )]),
        _ScalarResult([types.SimpleNamespace(
            id=predecessor.id, status="fresh", creation_reason="demand", protected=False,
        )]),
    )
    with patch(
        "shared.aggregate_eviction.claim_unchanged_retirement",
        new=AsyncMock(return_value=True),
    ):
        assert await _enforce_max_aggregates(mock_db, TEST_MODEL_ID) == [other]
    assert predecessor.status == "fresh"
