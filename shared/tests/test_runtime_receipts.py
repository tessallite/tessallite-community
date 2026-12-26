"""Behavior guards for the durable runtime answer-receipt boundary."""
from __future__ import annotations

from datetime import datetime, timezone
import uuid

import pytest
from sqlalchemy.exc import IntegrityError, InterfaceError, OperationalError

from shared.db.runtime import (
    ExecutionReceipt,
    ExecutionReceiptDraft,
    RuntimeDatabaseUnavailable,
    RuntimeReceiptCommitUnknown,
    RuntimeReceiptConflict,
    read_execution_receipt,
    read_execution_receipts,
    receipt_content_hash,
    write_execution_receipt,
)


_TENANT = "acme"
_PROJECT_ID = uuid.UUID("11111111-1111-4111-8111-111111111111")
_MODEL_ID = uuid.UUID("22222222-2222-4222-8222-222222222222")
_RECEIPT_ID = uuid.UUID("33333333-3333-4333-8333-333333333333")


def _payload(
    *,
    tenant_id: str = _TENANT,
    project_id: uuid.UUID = _PROJECT_ID,
    model_id: uuid.UUID = _MODEL_ID,
    protocol: str = "jdbc",
    persona_id: uuid.UUID | None = None,
) -> dict:
    return {
        "schema_version": 1,
        "scope": {
            "tenant_id": tenant_id,
            "project_id": str(project_id),
            "model_id": str(model_id),
        },
        "binding": {
            "deployed_version_id": None,
            "measures": [],
            "dimensions": [],
            "grain": [],
        },
        "security": {
            "persona_id": str(persona_id) if persona_id is not None else None,
            "rule_ids": [],
            "policy_hash": None,
            "default_filters": {},
        },
        "request": {"protocol": protocol, "filters": []},
        "route": {"type": "source", "cache_status": None},
        "observation": {
            "elapsed_ms": 3,
            "rows_returned": 0,
            "bytes_processed": 0,
        },
    }


def _draft(
    *,
    receipt_id: uuid.UUID | None = _RECEIPT_ID,
    user_identity: str = "analyst@acme.test",
    payload: dict | None = None,
) -> ExecutionReceiptDraft:
    return ExecutionReceiptDraft(
        tenant_id=_TENANT,
        project_id=_PROJECT_ID,
        model_id=_MODEL_ID,
        user_identity=user_identity,
        protocol="jdbc",
        client_kind="jdbc",
        payload=payload or _payload(),
        receipt_id=receipt_id,
    )


class _Result:
    def __init__(self, row: ExecutionReceipt | None):
        self.row = row

    def scalar_one_or_none(self):
        return self.row


class _Session:
    def __init__(self, *, commit_error=None, row=None, execute_error=None):
        self.commit_error = commit_error
        self.row = row
        self.execute_error = execute_error
        self.added = []
        self.statements = []

    def add(self, value):
        self.added.append(value)

    async def commit(self):
        if self.commit_error is not None:
            raise self.commit_error

    async def execute(self, statement):
        self.statements.append(statement)
        if self.execute_error is not None:
            raise self.execute_error
        return _Result(self.row)


class _SessionContext:
    def __init__(self, session):
        self.session = session

    async def __aenter__(self):
        return self.session

    async def __aexit__(self, _exc_type, _exc, _traceback):
        return False


class _Factory:
    def __init__(self, *sessions):
        self.sessions = list(sessions)
        self.calls = 0

    def __call__(self):
        self.calls += 1
        if not self.sessions:
            raise AssertionError("unexpected runtime session allocation")
        return _SessionContext(self.sessions.pop(0))


def _stored_row(draft: ExecutionReceiptDraft, *, user_identity: str | None = None):
    row_draft = _draft(user_identity=user_identity or draft.user_identity)
    payload = row_draft.validate()
    identity = row_draft.canonical_identity(payload)
    return ExecutionReceipt(
        receipt_id=draft.receipt_id or _RECEIPT_ID,
        tenant_id=row_draft.tenant_id,
        project_id=row_draft.project_id,
        model_id=row_draft.model_id,
        user_identity=row_draft.user_identity,
        persona_id=row_draft.persona_id,
        protocol=row_draft.protocol,
        client_kind=row_draft.client_kind,
        canonical_hash=receipt_content_hash(identity),
        payload=payload,
        created_at=datetime.now(timezone.utc),
    )


@pytest.mark.asyncio
async def test_successful_write_returns_inserted_receipt_without_readback():
    draft = _draft()
    session = _Session()

    result = await write_execution_receipt(
        draft=draft,
        session_factory=_Factory(session),
    )

    assert result.receipt_id == _RECEIPT_ID
    assert session.added[0].canonical_hash == receipt_content_hash(
        draft.canonical_identity(draft.validate())
    )
    assert not session.statements


@pytest.mark.asyncio
async def test_integrity_conflict_is_deterministic_and_never_read_back():
    draft = _draft()
    session = _Session(
        commit_error=IntegrityError("INSERT", {}, RuntimeError("duplicate"))
    )
    factory = _Factory(session)

    with pytest.raises(RuntimeReceiptConflict):
        await write_execution_receipt(draft=draft, session_factory=factory)

    assert factory.calls == 1
    assert not session.statements


@pytest.mark.asyncio
async def test_non_uncertain_dbapi_failure_is_not_treated_as_success():
    draft = _draft()
    session = _Session(
        commit_error=OperationalError("INSERT", {}, RuntimeError("deadlock"))
    )
    factory = _Factory(session)

    with pytest.raises(RuntimeDatabaseUnavailable):
        await write_execution_receipt(draft=draft, session_factory=factory)

    assert factory.calls == 1
    assert not session.statements


@pytest.mark.asyncio
async def test_read_translates_connected_sqlalchemy_failure_to_unavailable():
    session = _Session(
        execute_error=OperationalError(
            "SELECT", {}, RuntimeError("connection refused")
        )
    )

    with pytest.raises(RuntimeDatabaseUnavailable, match="could not be read"):
        await read_execution_receipt(
            _RECEIPT_ID,
            tenant_id=_TENANT,
            project_id=_PROJECT_ID,
            model_id=_MODEL_ID,
            session_factory=_Factory(session),
        )

    assert len(session.statements) == 1


@pytest.mark.asyncio
async def test_read_preserves_not_found_as_none():
    result = await read_execution_receipt(
        _RECEIPT_ID,
        tenant_id=_TENANT,
        session_factory=_Factory(_Session(row=None)),
    )

    assert result is None


@pytest.mark.asyncio
async def test_listing_batch_reads_only_scoped_receipt_rows():
    row = _stored_row(_draft())

    class _BatchSession(_Session):
        async def execute(self, statement):
            self.statements.append(statement)
            return type("Result", (), {"scalars": lambda self: iter([row])})()

    session = _BatchSession()
    found = await read_execution_receipts(
        [_RECEIPT_ID], tenant_id=_TENANT, project_id=_PROJECT_ID,
        model_id=_MODEL_ID, session_factory=_Factory(session),
    )
    assert found == {_RECEIPT_ID: row}
    params = session.statements[0].compile().params
    assert all(value in params.values() for value in (_TENANT, _PROJECT_ID, _MODEL_ID))
    assert params["receipt_id_1"] == [_RECEIPT_ID]


@pytest.mark.asyncio
async def test_uncertain_commit_accepts_only_scoped_full_canonical_readback():
    draft = _draft()
    first_session = _Session(
        commit_error=InterfaceError(
            "COMMIT", {}, RuntimeError("connection lost"), connection_invalidated=True
        )
    )
    read_session = _Session(row=_stored_row(draft))
    factory = _Factory(first_session, read_session)

    result = await write_execution_receipt(draft=draft, session_factory=factory)

    assert result.receipt_id == _RECEIPT_ID
    assert factory.calls == 2
    assert len(read_session.statements) == 1
    statement_text = str(read_session.statements[0])
    assert "execution_receipts.receipt_id" in statement_text
    assert "execution_receipts.tenant_id" in statement_text
    assert "execution_receipts.project_id" in statement_text
    assert "execution_receipts.model_id" in statement_text


@pytest.mark.asyncio
async def test_uncertain_commit_rejects_same_id_with_different_canonical_content():
    draft = _draft()
    first_session = _Session(
        commit_error=InterfaceError(
            "COMMIT", {}, RuntimeError("connection lost"), connection_invalidated=True
        )
    )
    read_session = _Session(row=_stored_row(draft, user_identity="other@acme.test"))
    factory = _Factory(first_session, read_session)

    with pytest.raises(RuntimeReceiptConflict):
        await write_execution_receipt(draft=draft, session_factory=factory)

    assert factory.calls == 2


@pytest.mark.asyncio
async def test_uncertain_commit_without_same_id_readback_is_not_success():
    draft = _draft()
    first_session = _Session(
        commit_error=InterfaceError(
            "COMMIT", {}, RuntimeError("connection lost"), connection_invalidated=True
        )
    )
    factory = _Factory(first_session, _Session(row=None))

    with pytest.raises(RuntimeReceiptCommitUnknown):
        await write_execution_receipt(draft=draft, session_factory=factory)

    assert factory.calls == 2


def test_draft_rejects_scope_mismatch_and_forbidden_result_data():
    mismatched = _draft(payload=_payload(project_id=uuid.uuid4()))
    with pytest.raises(ValueError, match="scope does not match"):
        mismatched.validate()

    forbidden = _payload()
    forbidden["request"]["raw_query"] = "SELECT secret"
    with pytest.raises(ValueError, match="forbidden field"):
        _draft(payload=forbidden).validate()


@pytest.mark.parametrize("fingerprint", [None, "a" * 64, "", 1, [], "g" * 64, "a" * 63])
def test_retained_scope_proof_is_optional_but_validated_when_present(fingerprint):
    """Bug-11211: opaque receipt JSON must not accept an invalid scope proof."""
    payload = _payload()
    payload["security"]["retained_result_scope"] = fingerprint
    if fingerprint is None or fingerprint == "a" * 64:
        assert _draft(payload=payload).validate()["security"]["retained_result_scope"] == fingerprint
    else:
        with pytest.raises(ValueError, match="retained-result scope"):
            _draft(payload=payload).validate()
