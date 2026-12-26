"""A source error shows the database's own message only to a caller with the
model's technical persona (used in the request or not); everyone else gets the
fixed message and the error code. Tier: T2 (disclosure)."""
from __future__ import annotations

import contextvars
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy.exc import OperationalError

from shared.auth.middleware import CurrentEmbedUser, CurrentUser
from src.security.persona_gate import resolve_execution_persona

from src.api._sql_disclosure import allow_source_error_text, source_error_message


class _PgError(Exception):
    def __init__(self, text, code):
        super().__init__(text)
        self.sqlstate = code


_EXC = _PgError('column "payment_transaction.fee" must appear in the GROUP BY clause', "42803")


def _in_fresh_context(fn):
    return contextvars.copy_context().run(fn)


def test_a_caller_without_the_technical_persona_gets_the_fixed_message():
    def run():
        allow_source_error_text("model-1", False)
        return source_error_message(_EXC, model_id="model-1")
    text = _in_fresh_context(run)
    assert text.endswith("(Source error code 42803.)")
    assert "payment_transaction" not in text


def test_a_technical_persona_holder_also_gets_the_source_message():
    def run():
        allow_source_error_text("model-1", True)
        return source_error_message(_EXC, model_id="model-1")
    text = _in_fresh_context(run)
    assert "(Source error code 42803.)" in text
    assert 'Source message: column "payment_transaction.fee" must appear' in text


def test_the_single_model_of_a_request_needs_no_explicit_key():
    def run():
        allow_source_error_text("model-1", True)
        return source_error_message(_EXC)
    text = _in_fresh_context(run)
    assert "payment_transaction" in text


@pytest.mark.parametrize("code", ["22P02", "22003", "22007"])
def test_native_data_exceptions_do_not_publish_values_even_with_diagnostics(code):
    """Bug-11265: data-error payloads may contain values read before an RLS join."""
    def run():
        allow_source_error_text("model-1", True)
        return source_error_message(_PgError("invalid value RLS_PRIVATE_TEST_MARKER", code), model_id="model-1")

    message = _in_fresh_context(run)
    assert code in message
    assert "RLS_PRIVATE_TEST_MARKER" not in message


def test_disclosure_is_scoped_to_the_executing_model():
    """Bug-11217 (GR2-03): a composed request prepares several models in one
    request context; a child failure is answered with its own model's
    entitlement, never a sibling's."""
    def run():
        allow_source_error_text("model-a", False)
        allow_source_error_text("model-b", True)
        return (
            source_error_message(_EXC, model_id="model-a"),
            source_error_message(_EXC, model_id="model-b"),
        )
    text_a, text_b = _in_fresh_context(run)
    assert "payment_transaction" not in text_a
    assert "payment_transaction" in text_b


def test_an_unattributable_model_is_closed():
    """Several models prepared and none named: no disclosure (fail closed)."""
    def run():
        allow_source_error_text("model-a", True)
        allow_source_error_text("model-b", True)
        return source_error_message(_EXC)
    text = _in_fresh_context(run)
    assert "payment_transaction" not in text


@pytest.mark.asyncio
@pytest.mark.parametrize("technical", [True, False])
async def test_locked_persona_grant_controls_native_errors(technical):
    """Bug-11264: a real model-scoped grant, never the embed RLS role, decides."""
    model_id, persona_id = uuid4(), uuid4()
    persona = SimpleNamespace(
        id=persona_id, model_id=model_id, is_builtin_technical=technical, includes_hidden_columns=technical,
    )
    db = AsyncMock()
    db.execute.return_value = SimpleNamespace(scalar_one_or_none=lambda: persona)
    user = CurrentEmbedUser(
        user_id="dashboard", tenant_id="tenant", email="dashboard@example.test",
        persona_id=str(persona_id), model_ids=[str(model_id)], capabilities=["query"],
        rls_role="tenant_admin",
    )
    assert await resolve_execution_persona(
        db, current_user=user, model_id=str(model_id), requested_persona_id=None,
    ) is persona
    assert ("payment_transaction" in source_error_message(_EXC, model_id=str(model_id))) is technical


@pytest.mark.asyncio
async def test_ungranted_embed_role_does_not_authorize_native_errors():
    """Bug-11264: free-text RLS roles are not technical persona grants."""
    from shared.security.persona_resolver import holds_technical_persona

    assert await holds_technical_persona(
        AsyncMock(), CurrentEmbedUser("dashboard", "tenant", "d@example.test", rls_role="tenant_admin"),
        uuid4(),
    ) is False


@pytest.mark.asyncio
async def test_wrong_model_or_missing_locked_grant_does_not_authorize_native_errors():
    """Bug-11264: the existing model-scoped persona owner must prove the grant."""
    from shared.security.persona_resolver import holds_technical_persona

    db = AsyncMock()
    db.execute.return_value = SimpleNamespace(scalar_one_or_none=lambda: None)
    user = CurrentEmbedUser("dashboard", "tenant", "d@example.test", persona_id=str(uuid4()))
    assert await holds_technical_persona(db, user, uuid4()) is False


@pytest.mark.asyncio
async def test_technical_lookup_failure_refuses_the_request_and_revokes_disclosure():
    model_id, persona_id = uuid4(), uuid4()
    persona = SimpleNamespace(id=persona_id, model_id=model_id)
    db = AsyncMock()
    db.scalar.return_value = False
    db.execute.side_effect = [
        SimpleNamespace(scalar_one_or_none=lambda: persona),
        OperationalError("persona lookup", {}, RuntimeError("connection lost")),
    ]
    user = CurrentUser("admin", "tenant", "admin@example.test", role="tenant_admin")
    allow_source_error_text(model_id, True)

    with pytest.raises(HTTPException) as denied:
        await resolve_execution_persona(
            db, current_user=user, model_id=str(model_id), requested_persona_id=str(persona_id),
        )

    assert denied.value.status_code == 503
    assert denied.value.detail["error_code"] == "PERSONA_ASSIGNMENT_UNAVAILABLE"
    assert "payment_transaction" not in source_error_message(_EXC, model_id=model_id)


def test_an_error_without_a_code_does_not_publish_its_text_even_with_diagnostics():
    """Bug-11303: a driver that states no error code (BigQuery, Spark, SQL
    Server) may be reporting a data error that quotes a value, so its text is
    withheld like a class 22 error."""
    def run():
        allow_source_error_text("model-1", True)
        return source_error_message(
            Exception("Bad int64 value: RLS_PRIVATE_TEST_MARKER"), model_id="model-1")

    message = _in_fresh_context(run)
    assert "RLS_PRIVATE_TEST_MARKER" not in message and "Source message" not in message
