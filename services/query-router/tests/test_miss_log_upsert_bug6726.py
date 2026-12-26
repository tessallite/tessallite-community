"""Bug-6726 regression: miss-log upsert and telemetry isolation.

Two defects:
(a) Repeated queries with the same (model, fingerprint, persona) caused an
    IntegrityError on uq_query_miss_logs_model_fingerprint_persona because
    the miss-log insert was not an upsert.  The new implementation uses
    INSERT ... ON CONFLICT DO UPDATE.
(b) A bookkeeping / telemetry failure in the miss-log path propagated as a
    500 into the user query.  record_query_success now wraps the miss-log
    call in try/except.

These tests verify both fixes at the unit level without a live database.
"""
from __future__ import annotations

import uuid
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.ir.logical_query import BoundQuery, LogicalFilter
from src.logging.query_logger import log_query_miss


@pytest.mark.parametrize("field", ["user_identity", "roles", "groups", "claims", "protocol", "dialect", "group"])
def test_workload_identity_keeps_distinct_binding_contexts_separate(field):
    from shared.security.predicate_compiler import Principal
    from src.logging.query_logger import _workload_fingerprint

    subject = dict(user_identity="analyst", roles=frozenset({"A", "B"}), groups=frozenset({"X", "Y"}),
                   claims={"tenant": "one", "nested": {"a": 1, "b": 2}})
    logical = SimpleNamespace(query_fingerprint="shape", protocol="jdbc", input_dialect="postgres",
                              composed_fact_group_id="fact-one")
    bound = SimpleNamespace(logical_query=logical, workload_principal=Principal(**subject))
    identity = _workload_fingerprint(bound)
    # Set order and object key order do not create a fresh demand period.
    bound.workload_principal = Principal(**{**subject, "roles": frozenset({"B", "A"}),
        "groups": frozenset({"Y", "X"}), "claims": {"nested": {"b": 2, "a": 1}, "tenant": "one"}})
    assert _workload_fingerprint(bound) == identity
    if field in {"user_identity", "roles", "groups", "claims"}:
        replacement = {"user_identity": "another", "roles": frozenset({"A"}),
                       "groups": frozenset({"X"}), "claims": {"tenant": "two"}}[field]
        bound.workload_principal = Principal(**{**subject, field: replacement})
    else:
        setattr(logical, {"protocol": "protocol", "dialect": "input_dialect",
                          "group": "composed_fact_group_id"}[field], "another")
    assert _workload_fingerprint(bound) != identity


@pytest.mark.parametrize("field", ["user_id", "role", "lock", "kind"])
def test_authenticated_persona_context_partitions_workload_identity(field):
    """Bug-12097: identical RLS subjects may have different persona grants."""
    from shared.auth.middleware import CurrentEmbedUser, CurrentUser
    from shared.security.predicate_compiler import Principal
    from shared.workload_binding import WorkloadCaller
    from src.logging.query_logger import _workload_fingerprint

    attributes = dict(user_id="original-id", email="analyst", tenant_id="test")
    user = CurrentUser(**attributes, role="viewer", roles=["A", "B"])
    if field == "lock":
        user = CurrentEmbedUser(**attributes, rls_role="viewer", persona_id="original-lock")
    bound = SimpleNamespace(
        logical_query=SimpleNamespace(query_fingerprint="shape", protocol="jdbc"),
        workload_principal=Principal(user_identity="analyst", roles=frozenset({"A", "B"})),
        workload_caller=WorkloadCaller.from_user(user),
    )
    identity = _workload_fingerprint(bound)
    user.roles = list(reversed(user.roles))
    bound.workload_caller = WorkloadCaller.from_user(user)
    assert _workload_fingerprint(bound) == identity
    if field == "kind":
        user = CurrentEmbedUser(**attributes, rls_role="viewer")
        user.roles = ["A", "B"]
    elif field == "lock":
        user.persona_id = "different-lock"
    else:
        setattr(user, field, "different")
    bound.workload_caller = WorkloadCaller.from_user(user)
    assert _workload_fingerprint(bound) != identity


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _dim(name: str) -> SimpleNamespace:
    obj = SimpleNamespace()
    obj.id = uuid.uuid5(uuid.NAMESPACE_URL, f"test-dimension:{name}")
    obj.name = name
    return obj


def _measure(name: str) -> SimpleNamespace:
    obj = SimpleNamespace()
    obj.id = uuid.uuid5(uuid.NAMESPACE_URL, f"test-measure:{name}")
    obj.name = name
    return obj


def _make_bound(
    select_dims: list[str] | None = None,
    filter_dims: list[str] | None = None,
    group_by: list[str] | None = None,
    measures: list[str] | None = None,
    fingerprint: str = "deadbeef" * 8,
) -> BoundQuery:
    select_dims = select_dims or ["region"]
    filter_dims = filter_dims or []
    group_by = group_by or ["region"]
    measures = measures or ["revenue"]

    lq = MagicMock()
    lq.query_fingerprint = fingerprint
    lq.raw_query = "SELECT region, SUM(revenue) FROM t GROUP BY region"
    lq.grain = group_by
    lq.has_unresolvable_where = False
    lq.has_complex_sql = False
    lq.resolved_parameters = {}

    model = MagicMock()
    model.id = uuid.UUID("aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee")
    model.project_id = uuid.UUID("11111111-2222-4333-8444-555555555555")
    model.deployed_version_id = None

    return BoundQuery(
        logical_query=lq,
        model=model,
        resolved_dimensions=[_dim(d) for d in select_dims],
        resolved_measures=[_measure(m) for m in measures],
        resolved_filters=[
            LogicalFilter(dimension_name=d, operator="eq", value="x")
            for d in filter_dims
        ],
    )


@pytest.fixture(autouse=True)
def _receipt_writer(monkeypatch):
    import shared.db.runtime as qr_runtime

    from src.api import routes

    async def _write_receipt(**_kwargs):
        return SimpleNamespace(receipt_id=uuid.uuid4())

    monkeypatch.setattr(qr_runtime, "write_execution_receipt", _write_receipt)


class _UpsertFakeDB:
    """Minimal async DB stub that simulates the upsert RETURNING result.

    On first call to execute() with an INSERT statement, returns a row
    with occurrence_count=1 (fresh insert).  On second call, returns
    occurrence_count=2 (conflict / upsert path).
    """

    def __init__(self) -> None:
        self._insert_call_count = 0
        self.committed = 0
        self.executed_stmts: list = []

    async def execute(self, stmt):
        self.executed_stmts.append(stmt)
        stmt_str = str(getattr(stmt, "compile", lambda: stmt)())
        # Detect whether this is the upsert INSERT or the post-upsert UPDATE
        is_insert = "INSERT" in str(type(stmt).__name__).upper() or (
            hasattr(stmt, "is_insert") and stmt.is_insert
        )
        if is_insert or "insert" in stmt_str.lower()[:30]:
            self._insert_call_count += 1
            row = SimpleNamespace(
                id=uuid.uuid4(),
                occurrence_count=self._insert_call_count,
                predicate_variants_json=None if self._insert_call_count == 1 else [
                    {
                        "predicate_set_hash": "abc123",
                        "predicates": [],
                        "occurrence_count": 1,
                        "last_seen_at": "2026-01-01T00:00:00+00:00",
                    }
                ],
                # Bug-8071: the upsert RETURNING clause now also yields the
                # per-reason history so the follow-up UPDATE can merge it.
                miss_reason_counts_json=None if self._insert_call_count == 1 else [
                    {
                        "reason": "no_aggregate",
                        "occurrence_count": 1,
                        "first_seen_at": "2026-01-01T00:00:00+00:00",
                        "last_seen_at": "2026-01-01T00:00:00+00:00",
                    }
                ],
                miss_reason="no_aggregate",
                first_seen_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
            )
            result = MagicMock()
            result.fetchone.return_value = row
            return result
        # UPDATE statement (for predicate_variants_json merge)
        return MagicMock()

    async def commit(self) -> None:
        self.committed += 1


# ---------------------------------------------------------------------------
# (a) Upsert: same query twice -> second write upserts without error
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_first_insert_succeeds():
    """First miss-log write for a new (model, fingerprint, persona) succeeds."""
    bound = _make_bound()
    db = _UpsertFakeDB()
    await log_query_miss(db, bound, "no_aggregate", query_log_id=uuid.uuid4())

    assert db.committed == 1
    # First call: occurrence_count=1 -> no variant merge UPDATE needed
    # One rollup is inserted and its bind observation retains the same group.
    assert db._insert_call_count == 1

    persisted = next(stmt.compile().params["predicate_variants_json"][0]
                     for stmt in db.executed_stmts
                     if "predicate_variants_json" in stmt.compile().params)
    detail = next(value for value in db.executed_stmts[-1].compile().params.values()
                  if isinstance(value, dict) and "pocket_observation_group" in value)
    assert detail["pocket_observation_group"] == persisted["observation_group"]
    assert detail["pocket_predicate_hash"] == persisted["predicate_set_hash"]


@pytest.mark.asyncio
async def test_second_write_upserts_no_error():
    """Second miss-log write for the same key upserts (no IntegrityError).

    Bug-6726: before the fix, the second INSERT would violate the unique
    constraint and the IntegrityError would 500 the user query.
    """
    bound = _make_bound()
    db = _UpsertFakeDB()

    # First write
    await log_query_miss(db, bound, "no_aggregate")

    # Second write -- same key, must NOT raise
    await log_query_miss(db, bound, "no_aggregate")

    assert db.committed == 2
    assert db._insert_call_count == 2


@pytest.mark.asyncio
async def test_upsert_merges_predicate_variants():
    """On the conflict path (occurrence_count > 1), predicate variants are
    merged via the post-upsert UPDATE."""
    bound = _make_bound(filter_dims=["manager"])
    db = _UpsertFakeDB()

    # First write
    await log_query_miss(db, bound, "no_aggregate")
    first_stmt_count = len(db.executed_stmts)

    # Second write triggers the variant merge (occurrence_count=2)
    await log_query_miss(db, bound, "no_aggregate")
    # The second call should execute BOTH the upsert INSERT and the
    # post-merge UPDATE statement (2 extra statements).
    assert len(db.executed_stmts) == first_stmt_count + 2


# ---------------------------------------------------------------------------
# (b) Telemetry isolation: forced failure does not fail the query
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_telemetry_failure_does_not_propagate():
    """A forced telemetry failure in log_query_miss must NOT propagate
    when called through record_query_success.

    Bug-6726 (b): before the fix, an IntegrityError from the miss-log
    path would 500 the user query even though the query had already
    executed successfully.
    """
    from src.api.routes import record_query_success
    from src.ir.logical_query import LogicalQuery

    bound = _make_bound()
    decision = SimpleNamespace(
        route_type="source",
        reason="no_aggregate",
        aggregate_id=None,
        pocket_id=None,
        rewritten_query="SELECT ...",
        aggregate_skipped_reasons=None,
    )

    # Mock log_query to succeed (it runs before log_query_miss)
    mock_log_query = AsyncMock()
    # Mock log_query_miss to RAISE (simulating a telemetry failure)
    mock_log_miss = AsyncMock(side_effect=RuntimeError("simulated DB failure"))

    mock_db = AsyncMock()
    mock_audit = AsyncMock()

    with patch('src.logging.query_logger.log_query', mock_log_query), \
         patch("src.logging.query_logger.log_query_miss", mock_log_miss), \
         patch("shared.audit.logger.audit", mock_audit):
        # Must NOT raise despite log_query_miss failure
        await record_query_success(
            mock_db,
            bound=bound,
            decision=decision,
            elapsed_ms=100,
            rows_returned=5,
            bytes_processed=1024,
            user_identity="test@example.com",
            tenant_id="test-tenant",
            persona=None,
            client_kind="jdbc",
        )

    # log_query_miss was called and raised, but the exception was swallowed
    mock_log_miss.assert_called_once()


@pytest.mark.asyncio
async def test_telemetry_success_still_logged():
    """When log_query_miss succeeds, the miss IS logged (no regression
    from the try/except wrapping)."""
    from src.api.routes import record_query_success

    bound = _make_bound()
    decision = SimpleNamespace(
        route_type="source",
        reason="no_aggregate",
        aggregate_id=None,
        pocket_id=None,
        rewritten_query="SELECT ...",
        aggregate_skipped_reasons=None,
    )

    mock_log_query = AsyncMock()
    mock_log_miss = AsyncMock()  # succeeds
    mock_db = AsyncMock()
    mock_audit = AsyncMock()

    with patch('src.logging.query_logger.log_query', mock_log_query), \
         patch("src.logging.query_logger.log_query_miss", mock_log_miss), \
         patch("shared.audit.logger.audit", mock_audit):
        await record_query_success(
            mock_db,
            bound=bound,
            decision=decision,
            elapsed_ms=100,
            rows_returned=5,
            bytes_processed=1024,
            user_identity="test@example.com",
            tenant_id="test-tenant",
            persona=None,
            client_kind="jdbc",
        )

    mock_log_miss.assert_called_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("client_kind", ["hierarchy_preview", "maintenance"])
async def test_maintenance_success_is_kept_in_query_log_but_not_workload(client_kind):
    """Maintenance-origin source success remains observable without creating
    automatic aggregate demand."""
    from src.api.routes import record_query_success

    bound = _make_bound()
    decision = SimpleNamespace(
        route_type="source", reason="no_aggregate", aggregate_id=None,
        pocket_id=None, rewritten_query="SELECT ...",
        aggregate_skipped_reasons=None,
    )
    mock_log_miss = AsyncMock()
    with patch('src.logging.query_logger.log_query', AsyncMock()) as query_history, \
         patch("src.logging.query_logger.log_query_miss", mock_log_miss), \
         patch("shared.audit.logger.audit", AsyncMock()):
        await record_query_success(
            AsyncMock(), bound=bound, decision=decision, elapsed_ms=10,
            rows_returned=1, bytes_processed=10, user_identity="system",
            tenant_id="tenant", client_kind=client_kind,
        )
    mock_log_miss.assert_not_called()

    query_history.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("client_kind", [None, "kpi", "plugin"])
async def test_user_and_scheduled_report_success_remain_workload_eligible(client_kind):
    from src.api.routes import record_query_success

    bound = _make_bound()
    decision = SimpleNamespace(
        route_type="source", reason="no_aggregate", aggregate_id=None,
        pocket_id=None, rewritten_query="SELECT ...",
        aggregate_skipped_reasons=None,
    )
    mock_log_miss = AsyncMock()
    with patch('src.logging.query_logger.log_query', AsyncMock()), \
         patch("src.logging.query_logger.log_query_miss", mock_log_miss), \
         patch("shared.audit.logger.audit", AsyncMock()):
        await record_query_success(
            AsyncMock(), bound=bound, decision=decision, elapsed_ms=10,
            rows_returned=1, bytes_processed=10, user_identity="app",
            tenant_id="tenant", client_kind=client_kind,
        )
    mock_log_miss.assert_called_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("error_type", ["binding_error", "execution_error"])
async def test_invalid_or_failed_query_is_error_history_without_demand(error_type):
    """Binding and source failures remain visible in QueryLog but cannot
    enter the successful-demand miss-log path."""
    from src.logging.query_logger import log_query_failure

    class _FailureDB:
        def __init__(self):
            self.rows = []

        def add(self, row):
            self.rows.append(row)

        async def commit(self):
            return None

    db = _FailureDB()
    row = await log_query_failure(
        db, bound_query=None, decision=None, execution_ms=4,
        user_identity="app", error_type=error_type,
        error_detail="request failed", raw_query_override="SELECT bad FROM model",
        protocol_override="jdbc",
    )
    assert row.status == "error"
    assert row in db.rows
    assert not any(type(item).__name__ == "QueryMissLog" for item in db.rows)


@pytest.mark.asyncio
@pytest.mark.parametrize("query_only", [True, False])
async def test_query_local_operands_are_not_buildable_model_measures(query_only):
    from shared.miss_reason_taxonomy import classify_reason, INELIGIBLE
    bound = _make_bound(measures=["event_type"])
    bound.resolved_measures[0].is_query_only = query_only
    db = _UpsertFakeDB()
    await log_query_miss(db, bound, "no_aggregate")
    assert db._insert_call_count == 1
    values = next(
        stmt.compile().params for stmt in db.executed_stmts
        if "requested_measures" in stmt.compile().params
    )
    assert values["model_id"] == bound.model.id
    assert values["requested_measures"] == ["event_type"]
    reason = values["miss_reason"]
    assert reason == ("aggregate_skip:query_only_measure" if query_only else "no_aggregate")
    assert (classify_reason(reason) == INELIGIBLE) is query_only


@pytest.mark.asyncio
@pytest.mark.parametrize("client_kind,credited", [(None, True), ("hierarchy_preview", False), ("maintenance", False)])
async def test_bug10013_pocket_usage_counts_only_report_demand(client_kind, credited):
    from src.logging.query_logger import log_query
    from shared.db.models import QueryLog
    bound = _make_bound()
    decision = SimpleNamespace(route_type="pocket", pocket_id=str(uuid.uuid4()),
        aggregate_id=None, reason="match", rewritten_query="SELECT region FROM pocket")
    db = AsyncMock()
    db.add = MagicMock()
    with patch("src.logging.query_logger._source_baseline_ms", AsyncMock(return_value=100)):
        await log_query(db, bound, decision, execution_ms=10, rows_returned=1,
            bytes_processed=10, client_kind=client_kind)
    assert any(isinstance(call.args[0], QueryLog) for call in db.add.call_args_list)
    assert db.execute.await_count == int(credited)
    if credited:
        params = db.execute.call_args.args[0].compile().params
        assert 90 in params.values()
