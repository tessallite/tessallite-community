"""Constitution 4.17: a connection's behaviour is measured, stored, and never client-set.

The model service asks the query router to run the behaviour probes after a
connection is created, edited or re-checked, and stores the returned profile in
the connection's config. A profile sent by a client is discarded; a probe that
cannot run leaves no profile, so the connection counts as unknown.
"""
from __future__ import annotations

import uuid
from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from shared.connection_behaviour import (
    ARITHMETIC, ARITHMETIC_PROBE_VERSION, AVERAGE, AVERAGE_PROBE_VERSION, NOT_RUN,
    PROFILE_CONFIG_KEY, PROFILE_VERSION,
)
from shared.db.models import ProjectConnection
from shared.security.credential_crypto import encrypt_json
from shared.tests.scoped_records import scoped_scalar
from src.api.connections import _measure_behaviour, _to_response, _without_profile

_PROFILE = {
    "version": PROFILE_VERSION, "connection_type": "sqlserver",
    "measured_at": "2026-10-22T10:00:00+00:00",
    "results": {"case_eq": "1", "accent_eq": "0", "trailing_space_eq": "1", "empty_is_null": "0",
                "avg_decimal_third": "1.6666666666666667"},
    "result_types": {"avg_decimal_third": "decimal.Decimal"},
    "family_versions": {
        AVERAGE: AVERAGE_PROBE_VERSION, ARITHMETIC: ARITHMETIC_PROBE_VERSION,
    },
}


def _conn(config):
    c = ProjectConnection(
        id=uuid.uuid4(), project_id=uuid.uuid4(), display_name="Finance",
        connection_type="sqlserver", encrypted_credentials=encrypt_json({"host": "h"}),
        config=config,
    )
    c.created_at = c.updated_at = datetime.now(timezone.utc)
    return c


def _db():
    db = MagicMock()
    db.commit = AsyncMock()
    db.refresh = AsyncMock()
    db.rollback = AsyncMock()
    return db


def _request():
    return MagicMock(headers={"authorization": "Bearer t"})


@pytest.mark.asyncio
async def test_the_measured_profile_is_stored_and_a_stale_one_replaced():
    conn = _conn({"schema": "dbo", PROFILE_CONFIG_KEY: {"version": PROFILE_VERSION, "results": {"case_eq": "0"}}})
    with patch("src.api.connections._extract_bearer", return_value="t"), \
         patch("src.api.connections._connection_introspect_via_router",
               AsyncMock(return_value={"profile": _PROFILE, "warnings": []})) as routed:
        assert await _measure_behaviour(_db(), conn, _request()) == "measured"

    assert routed.await_args.args[0] == "behaviour"
    assert conn.config == {"schema": "dbo", PROFILE_CONFIG_KEY: _PROFILE}


@pytest.mark.asyncio
async def test_a_probe_that_cannot_run_leaves_the_stored_profile_as_it_is():
    conn = _conn({"schema": "dbo", PROFILE_CONFIG_KEY: _PROFILE})
    with patch("src.api.connections._extract_bearer", return_value="t"), \
         patch("src.api.connections._connection_introspect_via_router",
               AsyncMock(side_effect=RuntimeError("unreachable"))):
        assert await _measure_behaviour(_db(), conn, _request()) == "not_measured"

    assert conn.config == {"schema": "dbo", PROFILE_CONFIG_KEY: _PROFILE}


@pytest.mark.asyncio
async def test_an_unfinished_measurement_is_stored_and_reported_as_incomplete():
    conn = _conn({"schema": "dbo"})
    unfinished = {**_PROFILE, "results": {**_PROFILE["results"], "null_order_asc": NOT_RUN}}
    with patch("src.api.connections._extract_bearer", return_value="t"), \
         patch("src.api.connections._connection_introspect_via_router",
               AsyncMock(return_value={"profile": unfinished, "warnings": []})):
        assert await _measure_behaviour(_db(), conn, _request()) == "incomplete"

    assert conn.config[PROFILE_CONFIG_KEY] == unfinished
    assert "probe_failed" in _to_response(conn).behaviour_warnings


def test_a_client_never_sets_the_profile():
    assert _without_profile({"schema": "dbo", PROFILE_CONFIG_KEY: _PROFILE}) == {"schema": "dbo"}


def test_the_response_shows_when_and_what_was_measured_not_the_raw_profile():
    resp = _to_response(_conn({"schema": "dbo", PROFILE_CONFIG_KEY: _PROFILE}))

    assert PROFILE_CONFIG_KEY not in resp.config
    assert resp.behaviour_measured_at == "2026-10-22T10:00:00+00:00"
    assert resp.behaviour_warnings == ["text_ignores_case", "text_ignores_trailing_spaces"]


@pytest.mark.parametrize("versions, stale_warnings", [
    ({ARITHMETIC: ARITHMETIC_PROBE_VERSION}, ["average_needs_connection_test"]),
    ({AVERAGE: AVERAGE_PROBE_VERSION}, ["arithmetic_needs_connection_test"]),
    (None, ["average_needs_connection_test", "arithmetic_needs_connection_test"]),
])
def test_old_probe_warns_without_erasing_other_measured_behaviour(versions, stale_warnings):
    """Bug-13408: existing connections show the need for a new Test action."""
    old_profile = (
        {**_PROFILE, "family_versions": versions} if versions is not None
        else {key: value for key, value in _PROFILE.items() if key != "family_versions"}
    )
    resp = _to_response(_conn({PROFILE_CONFIG_KEY: old_profile}))
    assert resp.behaviour_measured_at == _PROFILE["measured_at"]
    assert resp.behaviour_warnings == [
        *stale_warnings, "text_ignores_case", "text_ignores_trailing_spaces",
    ]


def test_a_connection_never_measured_says_so():
    resp = _to_response(_conn({"schema": "dbo"}))

    assert resp.behaviour_measured_at is None
    assert resp.behaviour_warnings == []


@pytest.mark.asyncio
@pytest.mark.parametrize("ok, measured", [(True, True), (False, False)])
async def test_a_successful_test_measures_the_behaviour(ok, measured):
    from types import SimpleNamespace

    from src.api import connections as connections_mod

    conn = _conn({"schema": "dbo"})
    db = _db()
    db.get = AsyncMock(return_value=conn)
    db.scalar = scoped_scalar(db)

    async def _tenant_db(_tenant_id):
        yield db

    with patch.object(connections_mod, "get_tenant_db", _tenant_db),          patch.object(connections_mod, "enforce_demo_source_locked", AsyncMock()),          patch.object(connections_mod, "_extract_bearer", return_value="t"),          patch.object(connections_mod, "_connection_introspect_via_router", AsyncMock(return_value={"ok": ok})),          patch.object(connections_mod, "_measure_behaviour", AsyncMock(return_value="incomplete")) as measure:
        response = await connections_mod.test_connection(
            _request(), conn.project_id, conn.id,
            current_user=SimpleNamespace(tenant_id="acme", email="a@x"),
        )

    assert measure.await_count == (1 if measured else 0)
    assert response == ({"ok": True, "behaviour": "incomplete"} if measured else {"ok": False})


@pytest.mark.asyncio
@pytest.mark.parametrize("credentials, measured", [({"host": "h"}, True), (None, False)])
async def test_adding_a_source_to_a_model_measures_its_connection(credentials, measured):
    from src.api import sources as sources_mod

    conn = _conn({"schema": "dbo"})
    conn.encrypted_credentials = encrypt_json(credentials) if credentials else None
    db = _db()
    db.get = AsyncMock(return_value=conn)
    db.scalar = scoped_scalar(db)
    with patch("src.api.connections._measure_behaviour", AsyncMock()) as measure:
        await sources_mod._measure_source_connection(db, conn.project_id, conn.id, _request())

    assert measure.await_count == (1 if measured else 0)


@pytest.mark.asyncio
async def test_an_edit_made_while_probing_wins_over_the_measured_profile():
    """G22-R1-03: the profile measured on the old settings is not stored, and
    the edit committed meanwhile is not overwritten."""
    conn = _conn({"schema": "dbo"})
    db = _db()

    async def _refresh(obj, with_for_update=False):
        if with_for_update:  # another request committed a new time zone meanwhile
            obj.config = {"schema": "dbo", "time_zone": "Europe/London"}

    db.refresh = AsyncMock(side_effect=_refresh)
    with patch("src.api.connections._extract_bearer", return_value="t"),          patch("src.api.connections._connection_introspect_via_router",
               AsyncMock(return_value={"profile": _PROFILE, "warnings": []})):
        assert await _measure_behaviour(db, conn, _request()) == "not_measured"

    assert conn.config == {"schema": "dbo", "time_zone": "Europe/London"}
    db.commit.assert_not_awaited()
