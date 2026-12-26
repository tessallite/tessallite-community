"""Focused behavior guards for the runtime workarea foundation."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
import uuid

import pytest
from sqlalchemy import delete, text
from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from shared.db.runtime import (
    ExecutionReceipt,
    ExecutionReceiptDraft,
    RuntimeReceiptConflict,
    read_execution_receipt,
    receipt_content_hash,
    stage_execution_receipt,
    write_execution_receipt,
)
from shared.db.runtime_workarea import (
    WorkareaCapacity,
    WorkareaCapacityExceeded,
    WorkareaColumn,
    WorkareaGeneration,
    WorkareaGenerationState,
    WorkareaLimitExceeded,
    WorkareaLimits,
    WorkareaStateError,
    WorkareaUsage,
    analyze_operand_relation,
    build_operand_relation,
    cleanup_due_workarea_generations,
    close_workarea_admission_for_model,
    create_unlogged_operand_relation,
    finalize_workarea_generations,
    insert_operand_rows,
    lookup_reusable_workarea_generation,
    read_workarea_generation,
    reserve_workarea_generation,
    retire_workarea_generation,
)
from shared.db.runtime_workarea_lifecycle import release_workarea_build_slot
from shared.db.runtime_workarea_relations import drop_relation
from shared.dry_run_write_fence import DryRunWriteRefused, dry_run_write_fence
from shared.tests.real_pg import execution_receipt_draft, require_real_pg_urls
from shared.workarea_physical_selection import (
    WorkareaSelectionStatus,
    WorkareaSelectionVerdict,
)


_PROJECT_ID = uuid.UUID("11111111-1111-4111-8111-111111111111")
_MODEL_ID = uuid.UUID("22222222-2222-4222-8222-222222222222")
_REQUEST_ID = uuid.UUID("33333333-3333-4333-8333-333333333333")
_RECEIPT_ID = uuid.UUID("44444444-4444-4444-8444-444444444444")
_DATABASE_STARTED_AT = datetime(2026, 9, 11, 8, 0, tzinfo=timezone.utc)


def _limits(**overrides: int) -> WorkareaLimits:
    values = {
        "operand_max_rows": 10,
        "operand_max_bytes": 100,
        "insert_batch_rows": 2,
        "max_bytes": 150,
        "max_live_entries": 3,
        "max_concurrent_builds": 2,
        "orphan_safety_seconds": 90,
        "admit_seconds": 120,
        "completion_margin_seconds": 60,
        "cleanup_interval_seconds": 30,
        "cleanup_batch_size": 2,
    }
    values.update(overrides)
    # Keep request cumulative defaults valid after overrides:
    # operand_max_* <= request_max_* and request_max_bytes <= max_bytes.
    if "request_max_rows" not in overrides:
        values["request_max_rows"] = max(values["operand_max_rows"] * 2, values["operand_max_rows"])
    if "request_max_bytes" not in overrides:
        values["request_max_bytes"] = values["max_bytes"]
    return WorkareaLimits(**values)



def _building_generation(
    *,
    request_id: uuid.UUID = _REQUEST_ID,
    reserved_bytes: int = 40,
    row_count: int | None = None,
    state: str = WorkareaGenerationState.BUILDING.value,
) -> WorkareaGeneration:
    return WorkareaGeneration(
        generation_id=uuid.uuid4(),
        tenant_id="acme",
        project_id=_PROJECT_ID,
        model_id=_MODEL_ID,
        request_id=request_id,
        origin_step_id=uuid.uuid4(),
        relation_name=f"operand_{uuid.uuid4().hex}",
        relation_kind="operand",
        state=state,
        reserved_bytes=reserved_bytes,
        row_count=row_count,
        byte_count=None,
        receipt_id=None,
        created_at=datetime.now(timezone.utc),
        finalized_at=None,
        database_started_at=None,
        orphan_purge_after=None,
        admit_until=None,
        purge_after=None,
        cleanup_claimed_at=None,
        cleanup_retry_after=None,
    )


def _draft(receipt_id: uuid.UUID | None = _RECEIPT_ID) -> ExecutionReceiptDraft:
    return ExecutionReceiptDraft(
        tenant_id="acme",
        project_id=_PROJECT_ID,
        model_id=_MODEL_ID,
        user_identity="analyst@acme.test",
        protocol="jdbc",
        client_kind="jdbc",
        receipt_id=receipt_id,
        payload={
            "schema_version": 1,
            "scope": {
                "tenant_id": "acme",
                "project_id": str(_PROJECT_ID),
                "model_id": str(_MODEL_ID),
            },
            "binding": {
                "deployed_version_id": None,
                "measures": [],
                "dimensions": [],
                "grain": [],
            },
            "security": {
                "persona_id": None,
                "rule_ids": [],
                "policy_hash": None,
                "default_filters": {},
            },
            "request": {"protocol": "jdbc", "filters": []},
            "route": {"type": "source", "cache_status": None},
            "observation": {
                "elapsed_ms": 1,
                "rows_returned": 1,
                "bytes_processed": 1,
            },
        },
    )


class _Result:
    def __init__(self, row=None, scalar=None, rows=None):
        self.row = row
        self.scalar = scalar
        self.rows = list(rows or [])

    def scalar_one_or_none(self):
        return self.row

    def scalar_one(self):
        return self.scalar

    def scalars(self):
        return self

    def all(self):
        return self.rows


class _Session:
    def __init__(
        self,
        *,
        existing=None,
        capacity=None,
        generations=None,
        scalars=None,
        rows=None,
        scalar_results=None,
        database_started_at=_DATABASE_STARTED_AT,
    ):
        self.existing = existing
        self.capacity = capacity
        self.generations = generations or {}
        self.scalars = list(scalars or [])
        self.rows = list(rows or [])
        self.scalar_results = list(scalar_results or [])
        self.database_started_at = database_started_at
        self.added = []
        self.executed = []
        self.statement_objects = []
        self.commits = 0

    async def commit(self):
        self.commits += 1

    async def execute(self, statement, params=None):
        statement_text = str(statement)
        self.executed.append((statement_text, params))
        self.statement_objects.append(statement)
        if "pg_postmaster_start_time" in statement_text:
            return _Result(scalar=self.database_started_at)
        lock = getattr(statement, "_for_update_arg", None)
        if lock is not None and lock.key_share:
            # A relation build holds its generation row, which is building.
            return _Result(row=WorkareaGenerationState.BUILDING.value)
        if "drop_eligible_relation" in statement_text:
            return _Result(scalar=self.scalar_results.pop(0) if self.scalar_results else None)
        if self.scalars and "pg_total_relation_size" in statement_text:
            return _Result(scalar=self.scalars.pop(0))
        if self.rows and statement_text.lstrip().upper().startswith("SELECT"):
            return _Result(rows=self.rows)
        return _Result(row=self.existing)

    async def get(self, model, key, **_kwargs):
        if model is WorkareaCapacity:
            return self.capacity
        if model is WorkareaGeneration:
            return self.generations.get(key)
        if model is ExecutionReceipt and key == _RECEIPT_ID:
            return self.existing
        return None

    def add(self, value):
        self.added.append(value)

    async def flush(self):
        return None

    def begin(self):
        return _Transaction()

    def begin_nested(self):
        return _Transaction()


class _Transaction:
    async def __aenter__(self):
        return self

    async def __aexit__(self, _exc_type, _exc, _traceback):
        return False


class _Factory:
    def __init__(self, session):
        self.session = session

    def __call__(self):
        return _SessionContext(self.session)


class _SessionContext:
    def __init__(self, session):
        self.session = session

    async def __aenter__(self):
        return self.session

    async def __aexit__(self, _exc_type, _exc, _traceback):
        return False


@pytest.mark.asyncio
async def test_stage_receipt_rejects_duplicate_even_when_content_matches():
    draft = _draft()
    payload = draft.validate()
    existing = ExecutionReceipt(
        receipt_id=_RECEIPT_ID,
        tenant_id=draft.tenant_id,
        project_id=draft.project_id,
        model_id=draft.model_id,
        user_identity=draft.user_identity,
        protocol=draft.protocol,
        client_kind=draft.client_kind,
        persona_id=None,
        canonical_hash=receipt_content_hash(draft.canonical_identity(payload)),
        payload=payload,
    )
    with pytest.raises(RuntimeReceiptConflict, match="duplicate staging"):
        await stage_execution_receipt(
            session=_Session(existing=existing),
            draft=draft,
        )


@pytest.mark.asyncio
async def test_relation_ddl_is_unlogged_and_never_temp():
    generation_id = uuid.uuid4()
    reservation = SimpleNamespace(relation_name=f"operand_{generation_id.hex}")
    session = _Session(scalars=[10])
    await create_unlogged_operand_relation(
        session,
        reservation,
        [WorkareaColumn("amount", "numeric", nullable=False)],
    )
    statement = session.executed[0][0]
    assert "CREATE UNLOGGED TABLE" in statement
    assert "TEMP" not in statement.upper()
    assert '"workarea"' in statement
    assert '"operand_' in statement


@pytest.mark.asyncio
async def test_typed_row_parameters_preserve_decimal_null_timestamp_and_key():
    generation_id = uuid.uuid4()
    reservation = SimpleNamespace(
        relation_name=f"operand_{generation_id.hex}",
        row_limit=2,
        byte_limit=100,
        insert_batch_rows=2,
    )
    moment = datetime(2026, 9, 10, 12, 30, tzinfo=timezone.utc)
    key = uuid.uuid4()
    session = _Session(scalars=[10])
    count = await insert_operand_rows(
        session,
        reservation,
        [
            WorkareaColumn("amount", "numeric"),
            WorkareaColumn("observed_at", "timestamptz"),
            WorkareaColumn("member_key", "key"),
        ],
        [{"amount": Decimal("1.2300"), "observed_at": moment, "member_key": str(key)}],
    )
    assert count == 1
    assert session.executed[0][1] == [
        {"v0": Decimal("1.2300"), "v1": moment, "v2": str(key)}
    ]
    assert "TEMP" not in session.executed[0][0].upper()


@pytest.mark.asyncio
async def test_generator_is_consumed_in_bounded_insert_batches():
    generation_id = uuid.uuid4()
    reservation = SimpleNamespace(
        relation_name=f"operand_{generation_id.hex}",
        row_limit=5,
        byte_limit=100,
        insert_batch_rows=2,
    )
    consumed = []

    def rows():
        for index in range(5):
            consumed.append(index)
            yield {"amount": Decimal(index)}

    session = _Session(scalars=[10, 10, 10])
    count = await insert_operand_rows(
        session,
        reservation,
        [WorkareaColumn("amount", "numeric")],
        rows(),
    )
    inserts = [entry for entry in session.executed if entry[0].startswith("INSERT")]
    assert count == 5
    assert consumed == [0, 1, 2, 3, 4]
    assert [len(entry[1]) for entry in inserts] == [2, 2, 1]


@pytest.mark.asyncio
async def test_cumulative_row_overflow_stops_before_overflowing_insert():
    generation_id = uuid.uuid4()
    reservation = SimpleNamespace(
        relation_name=f"operand_{generation_id.hex}",
        row_limit=3,
        byte_limit=100,
        insert_batch_rows=2,
    )
    consumed = []

    def rows():
        for index in range(5):
            consumed.append(index)
            yield {"amount": index}

    session = _Session(scalars=[10])
    with pytest.raises(WorkareaLimitExceeded, match="exceed configured limit"):
        await insert_operand_rows(
            session,
            reservation,
            [WorkareaColumn("amount", "numeric")],
            rows(),
        )
    inserts = [entry for entry in session.executed if entry[0].startswith("INSERT")]
    assert len(inserts) == 1
    assert len(inserts[0][1]) == 2
    assert len(consumed) == 4


@pytest.mark.asyncio
async def test_intermediate_byte_overflow_stops_batches_and_build_cleanup(monkeypatch):
    generation_id = uuid.uuid4()
    reservation = SimpleNamespace(
        generation_id=generation_id,
        relation_name=f"operand_{generation_id.hex}",
        row_limit=4,
        byte_limit=100,
        insert_batch_rows=2,
    )
    session = _Session(scalars=[200])
    cleanup = []

    async def record_cleanup(*args, **kwargs):
        cleanup.append((args, kwargs))

    monkeypatch.setattr(
        "shared.db.runtime_workarea_lifecycle.retire_workarea_generation",
        record_cleanup,
    )
    with pytest.raises(WorkareaLimitExceeded, match="exceed configured limit"):
        await build_operand_relation(
            reservation,
            [WorkareaColumn("amount", "numeric")],
            ({"amount": Decimal(index)} for index in range(4)),
            session_factory=_Factory(session),
        )
    inserts = [entry for entry in session.executed if entry[0].startswith("INSERT")]
    assert len(inserts) == 1
    assert cleanup and cleanup[0][0][0] == generation_id


@pytest.mark.asyncio
async def test_date_and_timestamp_transfer_types_are_fail_closed():
    generation_id = uuid.uuid4()
    reservation = SimpleNamespace(
        relation_name=f"operand_{generation_id.hex}",
        row_limit=3,
        byte_limit=100,
        insert_batch_rows=2,
    )
    aware = datetime(2026, 9, 10, 12, 30, tzinfo=timezone.utc)
    naive = datetime(2026, 9, 10, 12, 30)
    for column, value in (
        (WorkareaColumn("day", "date"), aware),
        (WorkareaColumn("instant", "timestamp"), aware),
        (WorkareaColumn("instant", "timestamptz"), naive),
    ):
        with pytest.raises(TypeError):
            await insert_operand_rows(
                _Session(),
                reservation,
                [column],
                [{column.name: value}],
            )


@pytest.mark.asyncio
async def test_row_limit_refuses_without_truncating_or_executing():
    generation_id = uuid.uuid4()
    reservation = SimpleNamespace(
        relation_name=f"operand_{generation_id.hex}",
        row_limit=1,
        byte_limit=100,
        insert_batch_rows=1,
    )
    session = _Session(scalars=[10])
    with pytest.raises(WorkareaLimitExceeded, match="exceed configured limit"):
        await insert_operand_rows(
            session,
            reservation,
            [WorkareaColumn("amount", "numeric")],
            [{"amount": 1}, {"amount": 2}],
        )
    inserts = [entry for entry in session.executed if entry[0].startswith("INSERT")]
    assert len(inserts) == 1
    assert len(inserts[0][1]) == 1


@pytest.mark.asyncio
async def test_request_cumulative_bytes_refuse_does_not_increment_capacity():
    capacity = SimpleNamespace(
        reserved_bytes=80,
        reserved_entries=1,
        active_builds=1,
        updated_at=None,
    )
    existing = _building_generation(reserved_bytes=80)
    limits = _limits(
        request_max_bytes=100,
        max_bytes=200,
        max_live_entries=5,
        max_concurrent_builds=5,
    )
    with pytest.raises(WorkareaCapacityExceeded, match="request cumulative") as caught:
        await reserve_workarea_generation(
            tenant_id="acme",
            project_id=_PROJECT_ID,
            model_id=_MODEL_ID,
            request_id=_REQUEST_ID,
            reserved_bytes=40,
            limits=limits,
            session_factory=_Factory(_Session(capacity=capacity, rows=[existing])),
        )
    assert "byte" in str(caught.value).lower()
    assert capacity.reserved_bytes == 80
    assert capacity.reserved_entries == 1
    assert capacity.active_builds == 1


@pytest.mark.asyncio
async def test_request_cumulative_bytes_under_limit_succeeds():
    capacity = SimpleNamespace(
        reserved_bytes=40,
        reserved_entries=1,
        active_builds=1,
        updated_at=None,
    )
    existing = _building_generation(reserved_bytes=40)
    limits = _limits(
        request_max_bytes=100,
        max_bytes=200,
        max_live_entries=5,
        max_concurrent_builds=5,
    )
    session = _Session(capacity=capacity, rows=[existing])
    reservation = await reserve_workarea_generation(
        tenant_id="acme",
        project_id=_PROJECT_ID,
        model_id=_MODEL_ID,
        request_id=_REQUEST_ID,
        reserved_bytes=40,
        limits=limits,
        session_factory=_Factory(session),
    )
    assert reservation.reserved_bytes == 40
    # T20-R1-04: writes are held to the bytes reserved, not the full operand cap.
    assert reservation.byte_limit == 40
    assert capacity.reserved_bytes == 80
    assert capacity.reserved_entries == 2
    assert capacity.active_builds == 2
    assert len(session.added) == 1


@pytest.mark.asyncio
async def test_different_request_ids_do_not_share_request_budget():
    # Global ledger already holds capacity from another request; this request
    # has no holding generations, so only the global ledger applies.
    capacity = SimpleNamespace(
        reserved_bytes=80,
        reserved_entries=1,
        active_builds=1,
        updated_at=None,
    )
    limits = _limits(
        request_max_bytes=100,
        max_bytes=200,
        max_live_entries=5,
        max_concurrent_builds=5,
    )
    other_request = uuid.uuid4()
    session = _Session(capacity=capacity, rows=[])
    reservation = await reserve_workarea_generation(
        tenant_id="acme",
        project_id=_PROJECT_ID,
        model_id=_MODEL_ID,
        request_id=other_request,
        reserved_bytes=80,
        limits=limits,
        session_factory=_Factory(session),
    )
    assert reservation.request_id == other_request
    assert capacity.reserved_bytes == 160
    assert capacity.reserved_entries == 2
    assert capacity.active_builds == 2


@pytest.mark.asyncio
async def test_request_cumulative_rows_refuse_for_building_without_row_count():
    capacity = SimpleNamespace(
        reserved_bytes=10,
        reserved_entries=1,
        active_builds=1,
        updated_at=None,
    )
    # BUILDING without row_count counts as operand_max_rows (10) fail-closed.
    existing = _building_generation(reserved_bytes=10, row_count=None)
    limits = _limits(
        request_max_rows=15,
        request_max_bytes=200,
        max_bytes=200,
        max_live_entries=5,
        max_concurrent_builds=5,
    )
    with pytest.raises(WorkareaCapacityExceeded, match="request cumulative") as caught:
        await reserve_workarea_generation(
            tenant_id="acme",
            project_id=_PROJECT_ID,
            model_id=_MODEL_ID,
            request_id=_REQUEST_ID,
            reserved_bytes=10,
            row_limit=10,
            limits=limits,
            session_factory=_Factory(_Session(capacity=capacity, rows=[existing])),
        )
    assert "row" in str(caught.value).lower()
    assert capacity.reserved_bytes == 10
    assert capacity.reserved_entries == 1
    assert capacity.active_builds == 1


def test_request_limits_must_sit_between_operand_and_global():
    with pytest.raises(ValueError, match="per-request workarea byte"):
        _limits(request_max_bytes=200, max_bytes=150)
    with pytest.raises(ValueError, match="operand workarea byte limit cannot exceed per-request"):
        _limits(operand_max_bytes=120, request_max_bytes=110, max_bytes=200)
    with pytest.raises(ValueError, match="operand workarea row limit cannot exceed per-request"):
        _limits(operand_max_rows=20, request_max_rows=10)




@pytest.mark.asyncio
async def test_reservation_rejects_concurrent_over_admission():
    capacity = SimpleNamespace(
        reserved_bytes=90,
        reserved_entries=1,
        active_builds=1,
        updated_at=None,
    )
    limits = _limits(max_bytes=100, request_max_bytes=100, max_concurrent_builds=1)
    with pytest.raises(WorkareaCapacityExceeded) as caught:
        await reserve_workarea_generation(
            tenant_id="acme",
            project_id=_PROJECT_ID,
            model_id=_MODEL_ID,
            request_id=_REQUEST_ID,
            reserved_bytes=20,
            limits=limits,
            session_factory=_Factory(_Session(capacity=capacity)),
        )
    assert "capacity" in str(caught.value).lower()
    assert capacity.reserved_bytes == 90
    assert capacity.reserved_entries == 1
    assert capacity.active_builds == 1


@pytest.mark.asyncio
async def test_one_receipt_can_publish_multiple_generation_identities():
    first = WorkareaGeneration(
        generation_id=uuid.uuid4(),
        tenant_id="acme",
        project_id=_PROJECT_ID,
        model_id=_MODEL_ID,
        request_id=_REQUEST_ID,
        origin_step_id=uuid.uuid4(),
        relation_name=f"operand_{uuid.uuid4().hex}",
        relation_kind="operand",
        state=WorkareaGenerationState.BUILDING.value,
        reserved_bytes=40,
        row_count=None,
        byte_count=None,
        receipt_id=None,
        created_at=datetime.now(timezone.utc),
        finalized_at=None,
        database_started_at=None,
        orphan_purge_after=None,
        admit_until=None,
        purge_after=None,
        cleanup_claimed_at=None,
        cleanup_retry_after=None,
        semantic_fingerprint="b" * 64,  # reusable (keyed) tables keep the TTL window
    )
    second = WorkareaGeneration(
        generation_id=uuid.uuid4(),
        tenant_id="acme",
        project_id=_PROJECT_ID,
        model_id=_MODEL_ID,
        request_id=_REQUEST_ID,
        origin_step_id=uuid.uuid4(),
        relation_name=f"operand_{uuid.uuid4().hex}",
        relation_kind="operand",
        state=WorkareaGenerationState.BUILDING.value,
        reserved_bytes=40,
        row_count=None,
        byte_count=None,
        receipt_id=None,
        created_at=datetime.now(timezone.utc),
        finalized_at=None,
        database_started_at=None,
        orphan_purge_after=None,
        admit_until=None,
        purge_after=None,
        cleanup_claimed_at=None,
        cleanup_retry_after=None,
        semantic_fingerprint="b" * 64,  # reusable (keyed) tables keep the TTL window
    )
    payload = _draft().validate()
    existing_none = _Session(
        capacity=SimpleNamespace(
            reserved_bytes=80,
            reserved_entries=2,
            active_builds=2,
            updated_at=None,
        ),
        generations={first.generation_id: first, second.generation_id: second},
    )
    generations, receipt = await finalize_workarea_generations(
        {
            first.generation_id: WorkareaUsage(row_count=1, byte_count=10),
            second.generation_id: WorkareaUsage(row_count=2, byte_count=20),
        },
        _draft(),
        limits=_limits(),
        session_factory=_Factory(existing_none),
    )
    assert len(generations) == 2
    assert receipt.receipt_id == _RECEIPT_ID
    assert first.receipt_id == _RECEIPT_ID
    assert second.receipt_id == _RECEIPT_ID
    assert first.state == WorkareaGenerationState.PUBLISHED.value
    assert second.state == WorkareaGenerationState.PUBLISHED.value
    assert existing_none.capacity.reserved_bytes == 30
    assert existing_none.capacity.active_builds == 0
    assert first.database_started_at == _DATABASE_STARTED_AT
    assert second.database_started_at == _DATABASE_STARTED_AT
    assert first.purge_after is not None
    assert first.admit_until is not None
    assert first.purge_after - first.admit_until == timedelta(seconds=90)


@pytest.mark.asyncio
async def test_a_finished_build_releases_its_build_slot_exactly_once(monkeypatch):
    """Bug-13494, Bug-19462: a built, unpublished table holds its measured bytes and
    its entry but no build slot; nothing is released a second time."""
    built, building, evicted = (_building_generation() for _ in range(3))
    session = _Session(
        capacity=SimpleNamespace(
            reserved_bytes=120, reserved_entries=3, active_builds=3, updated_at=None,
        ),
        generations={g.generation_id: g for g in (built, building, evicted)},
    )
    factory = _Factory(session)
    for generation in (built, evicted):
        await release_workarea_build_slot(
            generation.generation_id, WorkareaUsage(row_count=1, byte_count=10),
            session_factory=factory,
        )
    await release_workarea_build_slot(
        built.generation_id, WorkareaUsage(row_count=1, byte_count=10),
        session_factory=factory,
    )
    assert session.capacity.active_builds == 1
    assert (session.capacity.reserved_bytes, session.capacity.reserved_entries) == (60, 3)
    assert built.state == WorkareaGenerationState.BUILDING.value and built.row_count == 1

    async def dropped(*_args, **_kwargs):
        return None

    monkeypatch.setattr("shared.db.runtime_workarea_lifecycle.drop_runtime_relation", dropped)
    await retire_workarea_generation(
        evicted.generation_id, limits=_limits(), session_factory=factory,
    )
    assert evicted.state == WorkareaGenerationState.RETIRED.value
    assert session.capacity.active_builds == 1
    assert session.capacity.reserved_bytes == 50

    await finalize_workarea_generations(
        {
            built.generation_id: WorkareaUsage(row_count=1, byte_count=10),
            building.generation_id: WorkareaUsage(row_count=2, byte_count=20),
        },
        None,
        limits=_limits(),
        session_factory=factory,
    )
    assert built.state == building.state == WorkareaGenerationState.PUBLISHED.value
    assert session.capacity.active_builds == 0
    assert session.capacity.reserved_bytes == 30


@pytest.mark.asyncio
@pytest.mark.parametrize("comparison_unavailable", [False, True])
async def test_a_receipt_that_cannot_be_written_does_not_stop_publication(comparison_unavailable):
    generation_id = uuid.uuid4()
    generation = WorkareaGeneration(
        generation_id=generation_id,
        tenant_id="acme",
        project_id=_PROJECT_ID,
        model_id=_MODEL_ID,
        request_id=_REQUEST_ID,
        origin_step_id=uuid.uuid4(),
        relation_name=f"operand_{uuid.uuid4().hex}",
        relation_kind="operand",
        state=WorkareaGenerationState.BUILDING.value,
        reserved_bytes=40,
        row_count=None,
        byte_count=None,
        comparison_unavailable=comparison_unavailable,
        receipt_id=None,
        created_at=datetime.now(timezone.utc),
        finalized_at=None,
        database_started_at=None,
        orphan_purge_after=None,
        admit_until=None,
        purge_after=None,
        cleanup_claimed_at=None,
        cleanup_retry_after=None,
    )
    draft = _draft()
    payload = draft.validate()
    existing = ExecutionReceipt(
        receipt_id=_RECEIPT_ID,
        tenant_id=draft.tenant_id,
        project_id=draft.project_id,
        model_id=draft.model_id,
        user_identity=draft.user_identity,
        protocol=draft.protocol,
        client_kind=draft.client_kind,
        canonical_hash=receipt_content_hash(draft.canonical_identity(payload)),
        payload=payload,
    )
    session = _Session(
        existing=existing,
        capacity=SimpleNamespace(
            reserved_bytes=40,
            reserved_entries=1,
            active_builds=1,
            updated_at=None,
        ),
        generations={generation_id: generation},
    )
    # Bug-11321: the receipt is an internal log. Here it cannot be written (a
    # receipt with this identifier already exists); the working table the
    # answer needs is published all the same, with no receipt link.
    generations, receipt = await finalize_workarea_generations(
        {generation_id: WorkareaUsage(row_count=1, byte_count=10)},
        draft,
        limits=_limits(),
        session_factory=_Factory(session),
    )
    assert receipt is None
    assert [row.generation_id for row in generations] == [generation_id]
    assert generation.state == WorkareaGenerationState.PUBLISHED.value
    assert generation.receipt_id is None
    assert generation.comparison_unavailable is comparison_unavailable
    assert (generation.row_count, generation.byte_count) == (1, 10)
    assert session.capacity.reserved_bytes == 10
    assert session.capacity.active_builds == 0

    # The same holds when no receipt could be built at all.
    generation.state = WorkareaGenerationState.BUILDING.value
    generation.reserved_bytes = 40
    session.capacity.reserved_bytes = 40
    session.capacity.active_builds = 1
    _, receipt = await finalize_workarea_generations(
        {generation_id: WorkareaUsage(row_count=1, byte_count=10)},
        None,
        limits=_limits(),
        session_factory=_Factory(session),
    )
    assert receipt is None
    assert generation.state == WorkareaGenerationState.PUBLISHED.value
    assert generation.comparison_unavailable is comparison_unavailable


@pytest.mark.asyncio
async def test_failed_drop_leaves_evicting_generation_and_capacity_charged(monkeypatch):
    generation_id = uuid.uuid4()
    generation = WorkareaGeneration(
        generation_id=generation_id,
        tenant_id="acme",
        project_id=_PROJECT_ID,
        model_id=_MODEL_ID,
        request_id=_REQUEST_ID,
        origin_step_id=uuid.uuid4(),
        relation_name=f"operand_{uuid.uuid4().hex}",
        relation_kind="operand",
        state=WorkareaGenerationState.BUILDING.value,
        reserved_bytes=40,
        row_count=None,
        byte_count=None,
        receipt_id=None,
        created_at=datetime.now(timezone.utc),
        finalized_at=None,
        database_started_at=None,
        orphan_purge_after=None,
        admit_until=None,
        purge_after=None,
        cleanup_claimed_at=None,
        cleanup_retry_after=None,
    )
    session = _Session(
        capacity=SimpleNamespace(
            reserved_bytes=40,
            reserved_entries=1,
            active_builds=1,
            updated_at=None,
        ),
        generations={generation_id: generation},
    )

    async def fail_drop(*_args, **_kwargs):
        raise RuntimeError("injected drop failure")

    monkeypatch.setattr(
        "shared.db.runtime_workarea_lifecycle.drop_runtime_relation",
        fail_drop,
    )
    with pytest.raises(RuntimeError, match="injected drop failure"):
        await retire_workarea_generation(
            generation_id,
            limits=_limits(),
            session_factory=_Factory(session),
        )
    assert generation.state == WorkareaGenerationState.EVICTING.value
    assert session.capacity.reserved_bytes == 40
    assert session.capacity.reserved_entries == 1
    assert session.capacity.active_builds == 1


@pytest.mark.asyncio
async def test_evicting_generation_cannot_be_published():
    generation_id = uuid.uuid4()
    generation = WorkareaGeneration(
        generation_id=generation_id,
        tenant_id="acme",
        project_id=_PROJECT_ID,
        model_id=_MODEL_ID,
        request_id=_REQUEST_ID,
        origin_step_id=uuid.uuid4(),
        relation_name=f"operand_{uuid.uuid4().hex}",
        relation_kind="operand",
        state=WorkareaGenerationState.EVICTING.value,
        reserved_bytes=40,
        row_count=None,
        byte_count=None,
        receipt_id=None,
        created_at=datetime.now(timezone.utc),
        finalized_at=datetime.now(timezone.utc),
        database_started_at=None,
        orphan_purge_after=None,
        admit_until=None,
        purge_after=None,
        cleanup_claimed_at=None,
        cleanup_retry_after=None,
    )
    session = _Session(
        capacity=SimpleNamespace(
            reserved_bytes=40,
            reserved_entries=1,
            active_builds=1,
            updated_at=None,
        ),
        generations={generation_id: generation},
    )
    with pytest.raises(WorkareaStateError, match="being evicted"):
        await finalize_workarea_generations(
            {generation_id: WorkareaUsage(row_count=1, byte_count=10)},
            _draft(),
            limits=_limits(),
            session_factory=_Factory(session),
        )
    assert generation.state == WorkareaGenerationState.EVICTING.value
    assert session.capacity.reserved_bytes == 40


def test_workarea_deadlines_are_finite_and_explicit():
    with pytest.raises(ValueError, match="finite positive"):
        _limits(completion_margin_seconds=0)
    with pytest.raises(ValueError, match="finite positive"):
        _limits(cleanup_batch_size=0)


def test_orphan_deadline_covers_completion_and_cleanup_margins():
    safe = _limits()
    assert safe.orphan_safety_seconds == (
        safe.completion_margin_seconds + safe.cleanup_interval_seconds
    )
    with pytest.raises(ValueError, match="orphan safety"):
        _limits(orphan_safety_seconds=89)


def _lifecycle_generation(
    *,
    generation_id: uuid.UUID | None = None,
    state: WorkareaGenerationState = WorkareaGenerationState.PUBLISHED,
    row_count: int | None = 1,
    database_started_at: datetime | None = _DATABASE_STARTED_AT,
    orphan_purge_after: datetime | None = None,
    purge_after: datetime | None = None,
    cleanup_retry_after: datetime | None = None,
    admit_until: datetime | None = datetime(2026, 9, 10, tzinfo=timezone.utc),
    semantic_fingerprint: str | None = None,
    relation_name: str | None = None,
) -> WorkareaGeneration:
    return WorkareaGeneration(
        generation_id=generation_id or uuid.uuid4(),
        tenant_id="acme",
        project_id=_PROJECT_ID,
        model_id=_MODEL_ID,
        request_id=uuid.uuid4(),
        origin_step_id=uuid.uuid4(),
        relation_name=relation_name or f"operand_{uuid.uuid4().hex}",
        relation_kind="operand",
        state=state.value,
        reserved_bytes=40,
        row_count=row_count,
        byte_count=10 if row_count is not None else None,
        receipt_id=None,
        created_at=datetime(2026, 9, 10, tzinfo=timezone.utc),
        finalized_at=datetime(2026, 9, 10, tzinfo=timezone.utc),
        database_started_at=database_started_at,
        orphan_purge_after=orphan_purge_after,
        admit_until=admit_until,
        purge_after=purge_after,
        cleanup_claimed_at=None,
        cleanup_retry_after=cleanup_retry_after,
        semantic_fingerprint=semantic_fingerprint,
    )


@pytest.mark.asyncio
async def test_cleanup_claims_expired_published_generation_with_skip_locked():
    generation = _lifecycle_generation(
        purge_after=datetime(2026, 1, 1, tzinfo=timezone.utc)
    )
    session = _Session(
        capacity=SimpleNamespace(
            reserved_bytes=40,
            reserved_entries=1,
            active_builds=0,
            updated_at=None,
        ),
        generations={generation.generation_id: generation},
        rows=[generation],
        scalar_results=[True],
    )
    summary = await cleanup_due_workarea_generations(
        limits=_limits(),
        session_factory=_Factory(session),
    )
    assert summary == summary.__class__(claimed=1, retired=1)
    assert generation.state == WorkareaGenerationState.RETIRED.value
    assert session.capacity.reserved_bytes == 0
    assert session.capacity.reserved_entries == 0
    claim_statement = next(
        statement
        for statement in session.statement_objects
        if "generations" in str(statement)
    )
    claim_sql = str(claim_statement.compile(dialect=postgresql.dialect()))
    assert "FOR UPDATE" in claim_sql
    assert "SKIP LOCKED" in claim_sql
    assert all("receipts" not in sql for sql, _params in session.executed)


@pytest.mark.asyncio
async def test_cleanup_reclaims_abandoned_build_and_database_restart_rows():
    abandoned = _lifecycle_generation(
        state=WorkareaGenerationState.BUILDING,
        row_count=None,
        orphan_purge_after=datetime(2026, 1, 1, tzinfo=timezone.utc),
    )
    restart_orphan = _lifecycle_generation(
        database_started_at=datetime(2026, 9, 1, tzinfo=timezone.utc),
        purge_after=datetime(2099, 1, 1, tzinfo=timezone.utc),
    )
    session = _Session(
        capacity=SimpleNamespace(
            reserved_bytes=80,
            reserved_entries=2,
            active_builds=1,
            updated_at=None,
        ),
        generations={
            abandoned.generation_id: abandoned,
            restart_orphan.generation_id: restart_orphan,
        },
        rows=[abandoned, restart_orphan],
        scalar_results=[True, True],
    )
    summary = await cleanup_due_workarea_generations(
        limits=_limits(cleanup_batch_size=2),
        session_factory=_Factory(session),
    )
    assert summary.claimed == 2
    assert summary.retired == 2
    assert summary.failed == 0
    assert abandoned.state == WorkareaGenerationState.RETIRED.value
    assert restart_orphan.state == WorkareaGenerationState.RETIRED.value
    assert session.capacity.reserved_bytes == 0
    assert session.capacity.reserved_entries == 0
    assert session.capacity.active_builds == 0


@pytest.mark.asyncio
async def test_cleanup_drop_failure_keeps_charge_and_returns_safe_error(monkeypatch):
    generation = _lifecycle_generation(
        purge_after=datetime(2026, 1, 1, tzinfo=timezone.utc)
    )
    session = _Session(
        capacity=SimpleNamespace(
            reserved_bytes=40,
            reserved_entries=1,
            active_builds=0,
            updated_at=None,
        ),
        generations={generation.generation_id: generation},
        rows=[generation],
    )

    async def fail_drop(*_args, **_kwargs):
        raise RuntimeError("secret relation and connection details")

    monkeypatch.setattr(
        "shared.db.runtime_workarea_lifecycle.drop_runtime_relation",
        fail_drop,
    )
    summary = await cleanup_due_workarea_generations(
        limits=_limits(),
        session_factory=_Factory(session),
    )
    assert summary.claimed == 1
    assert summary.retired == 0
    assert summary.failed == 1
    assert summary.errors == ("RuntimeError",)
    assert generation.state == WorkareaGenerationState.EVICTING.value
    assert generation.cleanup_claimed_at is None
    assert generation.cleanup_retry_after is not None
    assert session.capacity.reserved_bytes == 40
    assert session.capacity.reserved_entries == 1


@pytest.mark.asyncio
async def test_cleanup_drop_and_retry_failures_both_appear_in_summary(monkeypatch):
    """A failed DROP and a failed retry-state write retain both error types."""
    generation = _lifecycle_generation(
        purge_after=datetime(2026, 1, 1, tzinfo=timezone.utc)
    )
    session = _Session(
        capacity=SimpleNamespace(
            reserved_bytes=40,
            reserved_entries=1,
            active_builds=0,
            updated_at=None,
        ),
        generations={generation.generation_id: generation},
        rows=[generation],
    )

    async def fail_drop(*_args, **_kwargs):
        raise RuntimeError("injected drop failure")

    async def fail_retry(*_args, **_kwargs):
        raise OSError("injected retry-state failure")

    monkeypatch.setattr(
        "shared.db.runtime_workarea_lifecycle.drop_runtime_relation",
        fail_drop,
    )
    monkeypatch.setattr(
        "shared.db.runtime_workarea_lifecycle._schedule_claim_retry",
        fail_retry,
    )

    summary = await cleanup_due_workarea_generations(
        limits=_limits(),
        session_factory=_Factory(session),
    )

    assert summary.claimed == 1
    assert summary.retired == 0
    assert summary.failed == 1
    assert summary.errors == ("RuntimeError", "OSError")
    assert generation.state == WorkareaGenerationState.EVICTING.value
    assert generation.cleanup_claimed_at is not None
    assert session.capacity.reserved_entries == 1


@pytest.mark.asyncio
async def test_cleanup_retries_failed_drop_after_persisted_deadline(monkeypatch):
    generation = _lifecycle_generation(
        purge_after=datetime(2026, 1, 1, tzinfo=timezone.utc)
    )
    session = _Session(
        capacity=SimpleNamespace(
            reserved_bytes=40,
            reserved_entries=1,
            active_builds=0,
            updated_at=None,
        ),
        generations={generation.generation_id: generation},
        rows=[generation],
    )
    attempts = 0

    async def fail_once(*_args, **_kwargs):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise RuntimeError("injected drop failure")

    monkeypatch.setattr(
        "shared.db.runtime_workarea_lifecycle.drop_runtime_relation",
        fail_once,
    )
    first = await cleanup_due_workarea_generations(
        limits=_limits(),
        session_factory=_Factory(session),
    )
    assert first.failed == 1
    assert session.capacity.reserved_entries == 1
    generation.cleanup_retry_after = datetime(2026, 1, 1, tzinfo=timezone.utc)

    second = await cleanup_due_workarea_generations(
        limits=_limits(),
        session_factory=_Factory(session),
    )
    assert attempts == 2
    assert second.claimed == 1
    assert second.retired == 1
    assert generation.state == WorkareaGenerationState.RETIRED.value
    assert session.capacity.reserved_bytes == 0
    assert session.capacity.reserved_entries == 0


@pytest.mark.asyncio
async def test_cleanup_retry_deadline_prevents_duplicate_claim_until_due():
    future = datetime(2099, 1, 1, tzinfo=timezone.utc)
    generation = _lifecycle_generation(
        state=WorkareaGenerationState.EVICTING,
        cleanup_retry_after=future,
    )
    session = _Session(
        capacity=SimpleNamespace(
            reserved_bytes=40,
            reserved_entries=1,
            active_builds=0,
            updated_at=None,
        ),
        generations={generation.generation_id: generation},
        rows=[generation],
    )
    summary = await cleanup_due_workarea_generations(
        limits=_limits(),
        session_factory=_Factory(session),
    )
    assert summary.claimed == 0
    assert summary.retired == 0
    assert generation.state == WorkareaGenerationState.EVICTING.value


@pytest.mark.asyncio
async def test_build_failure_attempts_metadata_and_relation_cleanup(monkeypatch):
    generation_id = uuid.uuid4()
    reservation = SimpleNamespace(
        generation_id=generation_id,
        relation_name=f"operand_{generation_id.hex}",
        row_limit=1,
        byte_limit=100,
    )
    cleanup = []

    async def fail_create(*_args, **_kwargs):
        raise RuntimeError("injected DDL failure")

    async def record_cleanup(*args, **kwargs):
        cleanup.append((args, kwargs))

    monkeypatch.setattr(
        "shared.db.runtime_workarea_relations.create_unlogged_operand_relation",
        fail_create,
    )
    monkeypatch.setattr(
        "shared.db.runtime_workarea_lifecycle.retire_workarea_generation",
        record_cleanup,
    )
    with pytest.raises(RuntimeError, match="injected DDL failure"):
        await build_operand_relation(
            reservation,
            [WorkareaColumn("amount", "numeric")],
            [{"amount": Decimal("1")}],
            session_factory=_Factory(_Session()),
        )
    assert cleanup and cleanup[0][0][0] == generation_id


@pytest.mark.asyncio
async def test_preview_cannot_change_working_table_admission():
    session = _Session()
    factory = _Factory(session)
    with dry_run_write_fence():
        with pytest.raises(DryRunWriteRefused):
            await reserve_workarea_generation(
                tenant_id="acme", project_id=_PROJECT_ID, model_id=_MODEL_ID,
                limits=_limits(), session_factory=factory,
            )
        with pytest.raises(DryRunWriteRefused):
            await finalize_workarea_generations(
                {_REQUEST_ID: WorkareaUsage(row_count=1, byte_count=10)}, None,
                limits=_limits(), session_factory=factory,
            )
        with pytest.raises(DryRunWriteRefused):
            await close_workarea_admission_for_model(
                _MODEL_ID, limits=_limits(), session_factory=factory,
            )
        with pytest.raises(DryRunWriteRefused):
            await lookup_reusable_workarea_generation(
                tenant_id="acme", project_id=_PROJECT_ID, model_id=_MODEL_ID,
                semantic_fingerprint="published-key", limits=_limits(), session_factory=factory,
            )
        assert session.executed == session.added == []
        diagnostic = await stage_execution_receipt(session=session, draft=_draft())
    assert diagnostic.receipt_id == _RECEIPT_ID


@pytest.mark.asyncio
async def test_preview_can_retire_only_its_own_unpublished_work_on_postgres():
    (url,) = require_real_pg_urls("TESSALLITE_RUNTIME_RECEIPT_OWNER_TEST_DB_URL")
    engine = create_async_engine(url)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    limits = _limits(operand_max_bytes=128_000, max_bytes=2_000_000, max_live_entries=32)
    preview_id, foreign_id = uuid.uuid4(), uuid.uuid4()
    draft = execution_receipt_draft()
    definitions = [WorkareaColumn("amount", "numeric")]
    rows = [{"amount": Decimal("17")}]
    reservations = []

    async def reserve(request_id):
        reservation = await reserve_workarea_generation(
            tenant_id=draft.tenant_id, project_id=draft.project_id, model_id=draft.model_id,
            request_id=request_id, limits=limits, session_factory=factory,
        )
        reservations.append(reservation)
        return reservation

    async def capacity():
        async with factory() as session:
            row = await session.get(WorkareaCapacity, 1)
            return row.active_builds, row.reserved_entries, row.reserved_bytes

    async def stored_state(reservation):
        generation = await read_workarea_generation(
            reservation.generation_id, session_factory=factory,
        )
        async with factory() as session:
            data = (await session.execute(text(
                f'SELECT amount FROM workarea."{reservation.relation_name}"'
            ))).scalars().all()
        return generation.state, generation.row_count, generation.cleanup_claimed_at, data

    try:
        published = await reserve(preview_id)
        usage = await build_operand_relation(published, definitions, rows, session_factory=factory)
        await finalize_workarea_generations(
            {published.generation_id: usage}, None, limits=limits, session_factory=factory,
        )
        foreign = await reserve(foreign_id)
        own = await reserve(preview_id)
        async with factory.begin() as session:
            for reservation in (foreign, own):
                await create_unlogged_operand_relation(session, reservation, definitions)
                await insert_operand_rows(session, reservation, definitions, rows)
            foreign_row = await session.get(WorkareaGeneration, foreign.generation_id)
            foreign_row.orphan_purge_after = datetime.now(timezone.utc) - timedelta(seconds=1)

        before_capacity = await capacity()
        before = [await stored_state(item) for item in reservations]
        with dry_run_write_fence(request_id=preview_id):
            async with factory.begin() as session:
                with pytest.raises(DryRunWriteRefused):
                    await create_unlogged_operand_relation(session, own, definitions)
                with pytest.raises(DryRunWriteRefused):
                    await insert_operand_rows(session, published, definitions, rows)
                with pytest.raises(DryRunWriteRefused):
                    await analyze_operand_relation(session, published)
            with pytest.raises(DryRunWriteRefused):
                await release_workarea_build_slot(foreign.generation_id, usage, session_factory=factory)
            with pytest.raises(DryRunWriteRefused):
                await build_operand_relation(foreign, definitions, rows, session_factory=factory)
            with pytest.raises(DryRunWriteRefused):
                await cleanup_due_workarea_generations(limits=limits, session_factory=factory)
            with pytest.raises(DryRunWriteRefused):
                await drop_relation(published.relation_name, session_factory=factory)
            with pytest.raises(DryRunWriteRefused):
                await drop_relation(
                    own.relation_name, session_factory=factory,
                    preview_claimed_at=datetime.now(timezone.utc),
                )
            with pytest.raises(DryRunWriteRefused):
                await retire_workarea_generation(
                    published.generation_id, session_factory=factory, limits=limits,
                )
            with dry_run_write_fence(request_id=foreign_id), pytest.raises(DryRunWriteRefused):
                await retire_workarea_generation(
                    foreign.generation_id, session_factory=factory, limits=limits,
                )
            assert await capacity() == before_capacity
            assert [await stored_state(item) for item in reservations] == before

            retired = await retire_workarea_generation(
                own.generation_id, session_factory=factory, limits=limits,
            )
            await write_execution_receipt(draft=draft, session_factory=factory)

        assert retired.state == WorkareaGenerationState.RETIRED.value
        assert [await stored_state(item) for item in (published, foreign)] == before[:2]
        builds, entries, reserved_bytes = before_capacity
        assert await capacity() == (builds - 1, entries - 1, reserved_bytes - own.reserved_bytes)
        async with factory() as session:
            assert await session.scalar(
                text("SELECT to_regclass(:relation)"), {"relation": f"workarea.{own.relation_name}"},
            ) is None
        receipt = await read_execution_receipt(
            draft.receipt_id, tenant_id=draft.tenant_id, project_id=draft.project_id,
            model_id=draft.model_id, session_factory=factory,
        )
        assert receipt is not None and receipt.payload == draft.validate()
    finally:
        try:
            for reservation in reservations:
                await retire_workarea_generation(reservation.generation_id, session_factory=factory, limits=limits)
            async with factory.begin() as session:
                await session.execute(delete(WorkareaGeneration).where(
                    WorkareaGeneration.generation_id.in_([item.generation_id for item in reservations])
                ))
                await session.execute(delete(ExecutionReceipt).where(ExecutionReceipt.receipt_id == draft.receipt_id))
        finally:
            await engine.dispose()


@pytest.mark.asyncio
async def test_a_measured_table_returns_its_unused_promise_on_postgres():
    """Bug-19462: a second report is admitted once the first report's tables are measured."""
    (url,) = require_real_pg_urls("TESSALLITE_RUNTIME_RECEIPT_OWNER_TEST_DB_URL")
    engine = create_async_engine(url)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    definitions = [WorkareaColumn("amount", "numeric")]
    first, second = uuid.uuid4(), uuid.uuid4()
    reservations, usages = [], {}

    async def capacity():
        async with factory() as session:
            row = await session.get(WorkareaCapacity, 1)
            return row.active_builds, row.reserved_entries, row.reserved_bytes

    async def reserve(request_id, limits):
        reservation = await reserve_workarea_generation(
            tenant_id="acme", project_id=_PROJECT_ID, model_id=_MODEL_ID,
            request_id=request_id, limits=limits, session_factory=factory,
        )
        reservations.append(reservation)
        return reservation

    async def build(request_id, limits):
        reservation = await reserve(request_id, limits)
        usages[reservation.generation_id] = await build_operand_relation(
            reservation, definitions, [{"amount": Decimal("17")}], session_factory=factory,
        )
        return reservation

    try:
        builds, entries, held = start = await capacity()
        share = 128_000
        sizes = {"operand_max_bytes": share, "request_max_bytes": 2 * share, "max_live_entries": entries + 32}
        # Room for the promises of one report, or for one report and a half once measured.
        limits = _limits(max_bytes=held + 2 * share, **sizes)
        tables = [await build(first, limits) for _ in range(2)]
        other = await build(second, limits)
        measured = sum(usage.byte_count for usage in usages.values())
        assert measured < share
        assert await capacity() == (builds, entries + 3, held + measured)

        await release_workarea_build_slot(
            tables[0].generation_id, usages[tables[0].generation_id], session_factory=factory,
        )
        assert await capacity() == (builds, entries + 3, held + measured)

        # Measured tables still count toward the limit of their own request.
        roomy = _limits(max_bytes=held + 16 * share, max_concurrent_builds=builds + 4, **sizes)
        unfinished = await reserve(first, roomy)
        with pytest.raises(WorkareaCapacityExceeded, match="request cumulative workarea byte"):
            await reserve(first, roomy)
        await retire_workarea_generation(unfinished.generation_id, session_factory=factory, limits=limits)

        await finalize_workarea_generations(
            {table.generation_id: usages[table.generation_id] for table in tables},
            None, limits=limits, session_factory=factory,
        )
        assert await capacity() == (builds, entries + 3, held + measured)
        await retire_workarea_generation(other.generation_id, session_factory=factory, limits=limits)
        assert await capacity() == (
            builds, entries + 2, held + measured - usages[other.generation_id].byte_count,
        )
        for table in tables:
            await retire_workarea_generation(table.generation_id, session_factory=factory, limits=limits)
        assert await capacity() == start
    finally:
        try:
            for reservation in reservations:
                await retire_workarea_generation(reservation.generation_id, session_factory=factory, limits=_limits())
            async with factory.begin() as session:
                await session.execute(delete(WorkareaGeneration).where(
                    WorkareaGeneration.generation_id.in_([item.generation_id for item in reservations])
                ))
        finally:
            await engine.dispose()


_FP = "a" * 64
_FUTURE_ADMIT = datetime(2099, 1, 1, tzinfo=timezone.utc)


@pytest.mark.asyncio
async def test_lookup_rejects_stale_database_incarnation(monkeypatch):
    """Bug-10042 / P6.1-S3: published row with prior pg start must not reuse."""
    stale = _lifecycle_generation(
        database_started_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
        admit_until=_FUTURE_ADMIT,
        semantic_fingerprint=_FP,
    )
    session = _Session(
        rows=[stale],
        database_started_at=_DATABASE_STARTED_AT,
    )

    async def never_probe(*_args, **_kwargs):
        raise AssertionError("physical probe must not run for stale incarnation")

    monkeypatch.setattr(
        "shared.workarea_physical_selection.select_workarea_relation",
        never_probe,
    )
    hit = await lookup_reusable_workarea_generation(
        tenant_id="acme",
        project_id=_PROJECT_ID,
        model_id=_MODEL_ID,
        semantic_fingerprint=_FP,
        session_factory=_Factory(session),
        now=datetime(2026, 9, 21, tzinfo=timezone.utc),
    )
    assert hit is None


@pytest.mark.asyncio
async def test_lookup_rejects_missing_database_started_at(monkeypatch):
    """Bug-10042: missing incarnation stamp is not selectable."""
    missing = _lifecycle_generation(
        database_started_at=None,
        admit_until=_FUTURE_ADMIT,
        semantic_fingerprint=_FP,
    )
    session = _Session(rows=[missing], database_started_at=_DATABASE_STARTED_AT)

    async def never_probe(*_args, **_kwargs):
        raise AssertionError("physical probe must not run without incarnation")

    monkeypatch.setattr(
        "shared.workarea_physical_selection.select_workarea_relation",
        never_probe,
    )
    hit = await lookup_reusable_workarea_generation(
        tenant_id="acme",
        project_id=_PROJECT_ID,
        model_id=_MODEL_ID,
        semantic_fingerprint=_FP,
        session_factory=_Factory(session),
        now=datetime(2026, 9, 21, tzinfo=timezone.utc),
    )
    assert hit is None


@pytest.mark.asyncio
async def test_lookup_accepts_matching_database_incarnation(monkeypatch):
    """Matching pg_postmaster_start_time may reuse after physical OK."""
    live = _lifecycle_generation(
        database_started_at=_DATABASE_STARTED_AT,
        admit_until=_FUTURE_ADMIT,
        semantic_fingerprint=_FP,
        relation_name="operand_" + ("ab" * 16),
    )
    session = _Session(rows=[live], existing=live, database_started_at=_DATABASE_STARTED_AT)

    async def ok_probe(*_args, **_kwargs):
        return WorkareaSelectionVerdict(status=WorkareaSelectionStatus.OK)

    monkeypatch.setattr(
        "shared.workarea_physical_selection.select_workarea_relation",
        ok_probe,
    )
    hit = await lookup_reusable_workarea_generation(
        tenant_id="acme",
        project_id=_PROJECT_ID,
        model_id=_MODEL_ID,
        semantic_fingerprint=_FP,
        session_factory=_Factory(session),
        now=datetime(2026, 9, 12, tzinfo=timezone.utc),
    )
    assert hit is live
    assert session.commits == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("scenario", "status", "servable"),
    [
        ("published", WorkareaSelectionStatus.OK, True),
        ("physical_loss", WorkareaSelectionStatus.MISSING, False),
        ("schema_loss", WorkareaSelectionStatus.SCHEMA_MISMATCH, False),
        ("probe_failure", WorkareaSelectionStatus.UNAVAILABLE, False),
    ],
)
async def test_lane16_7_working_table_physical_conformance(
    monkeypatch, scenario, status, servable,
):
    """Published metadata is reusable only when its physical relation is selectable."""
    generation = _lifecycle_generation(
        admit_until=_FUTURE_ADMIT,
        semantic_fingerprint=_FP,
    )
    session = _Session(rows=[generation], existing=generation, database_started_at=_DATABASE_STARTED_AT)

    async def probe(*_args, **_kwargs):
        return WorkareaSelectionVerdict(status=status)

    monkeypatch.setattr(
        "shared.workarea_physical_selection.select_workarea_relation", probe,
    )
    found = await lookup_reusable_workarea_generation(
        tenant_id="acme", project_id=_PROJECT_ID, model_id=_MODEL_ID,
        semantic_fingerprint=_FP, session_factory=_Factory(session),
        now=datetime(2026, 9, 12, tzinfo=timezone.utc),
    )
    assert (found is generation) is servable, scenario
    assert (session.commits == 1) is servable
    statement = str(session.statement_objects[1])
    assert "workarea.generations.state =" in statement
    assert "workarea.generations.admit_until >" in statement


@pytest.mark.asyncio
async def test_table_without_a_reuse_key_expires_at_publication():
    """A disposable table cannot be reused and the publisher can still resolve its commit."""
    def _building(fingerprint):
        return WorkareaGeneration(
            generation_id=uuid.uuid4(), tenant_id="acme", project_id=_PROJECT_ID,
            model_id=_MODEL_ID, request_id=_REQUEST_ID, origin_step_id=uuid.uuid4(),
            relation_name=f"operand_{uuid.uuid4().hex}", relation_kind="operand",
            state=WorkareaGenerationState.BUILDING.value, reserved_bytes=40,
            row_count=None, byte_count=None, receipt_id=None,
            created_at=datetime.now(timezone.utc), finalized_at=None,
            database_started_at=None, orphan_purge_after=None, admit_until=None,
            purge_after=None, cleanup_claimed_at=None, cleanup_retry_after=None,
            semantic_fingerprint=fingerprint,
        )

    keyed, user_level = _building("a" * 64), _building(None)
    session = _Session(
        capacity=SimpleNamespace(reserved_bytes=80, reserved_entries=2, active_builds=2, updated_at=None),
        generations={keyed.generation_id: keyed, user_level.generation_id: user_level},
    )
    await finalize_workarea_generations(
        {
            keyed.generation_id: WorkareaUsage(row_count=1, byte_count=10),
            user_level.generation_id: WorkareaUsage(row_count=1, byte_count=10),
        },
        _draft(),
        limits=_limits(),
        session_factory=_Factory(session),
    )
    assert keyed.admit_until > keyed.finalized_at
    assert keyed.purge_after > keyed.admit_until
    assert user_level.admit_until == user_level.finalized_at
    assert user_level.purge_after - user_level.finalized_at == keyed.purge_after - keyed.admit_until


def test_bug_10575_pressure_marks_come_from_settings_and_are_validated():
    """The eviction marks are settings with the old 0.8 / 0.6 defaults, carried
    on WorkareaLimits, and a low mark at or above the high mark is refused."""
    from types import SimpleNamespace

    from shared.config.settings import get_settings
    from shared.db.runtime_workarea_contracts import workarea_limits

    defaults = workarea_limits()
    assert (defaults.pressure_high_water, defaults.pressure_low_water) == (0.8, 0.6)

    source = SimpleNamespace(**get_settings().model_dump())
    source.RUNTIME_WORKAREA_PRESSURE_HIGH_WATER = 0.9
    source.RUNTIME_WORKAREA_PRESSURE_LOW_WATER = 0.5
    tuned = workarea_limits(source)
    assert (tuned.pressure_high_water, tuned.pressure_low_water) == (0.9, 0.5)

    source.RUNTIME_WORKAREA_PRESSURE_LOW_WATER = 0.9
    with pytest.raises(ValueError, match="pressure marks"):
        workarea_limits(source)
